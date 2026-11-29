"""Local no-VM demo: the REAL engine, API and dashboard against a SIMULATED workload node.

    python -m incident_engine.demo            # scripted scenarios, then keeps the dashboard up
    python -m incident_engine.demo --no-script  # just the dashboard; use its test panel

Everything here is simulated (and labelled so). It exists to let you see and try the
complete detect -> decide -> recover -> verify -> record loop without any servers.
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import threading
import time
import urllib.request

import uvicorn

from . import models as m
from .config import Settings
from .main import create_app
from .simulation import SimulatedNagios, post_event

HOST = "autoheal-workload"


def _say(msg: str) -> None:
    print(f"[demo {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _wait_status(engine, since_id: int, statuses: tuple, timeout: float = 90.0):
    """Wait until an incident newer than since_id reaches one of the statuses."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for inc in engine.store.list_incidents(limit=20):
            if inc["id"] > since_id and inc["status"] in statuses:
                return inc
        time.sleep(0.5)
    return None


def _latest_id(engine) -> int:
    rows = engine.store.list_incidents(limit=1)
    return rows[0]["id"] if rows else 0


def run_script(engine, url: str, token: str, stop: threading.Event) -> None:
    cluster = engine.cluster
    try:
        _say("Baseline: letting the health poller collect a few samples…")
        stop.wait(8)

        _say("1/6  nginx crashes -> Nagios (HARD after 3 checks) -> engine -> Ansible -> verified recovery")
        last = _latest_id(engine)
        engine.inject(HOST, "nginx_stop", actor="demo")
        inc = _wait_status(engine, last, (m.RECOVERED, m.ESCALATED))
        _say(f"     incident #{inc['id']}: {inc['status']}" if inc else "     (timed out)")

        _say("2/6  transient failure: the first recovery attempt fails, the engine waits, retries and succeeds")
        stop.wait(3)
        cluster.fail_next_recoveries = 1
        last = _latest_id(engine)
        engine.inject(HOST, "nginx_stop", actor="demo")
        inc = _wait_status(engine, last, (m.RECOVERED, m.ESCALATED), 120)
        _say(f"     incident #{inc['id']}: {inc['status']} after {inc['attempts']} attempts" if inc else "     (timed out)")

        _say("3/6  broken nginx config: the engine must NOT blindly restart; it escalates instead")
        stop.wait(3)
        last = _latest_id(engine)
        engine.inject(HOST, "nginx_break", actor="demo")
        inc = _wait_status(engine, last, (m.ESCALATED, m.RECOVERED))
        _say(f"     incident #{inc['id']}: {inc['status']} (cause: {inc['cause']})" if inc else "     (timed out)")
        _say("     ...a person fixes the config (restore) -> the escalated incident closes by itself")
        stop.wait(4)
        engine.inject(HOST, "restore", actor="demo")
        stop.wait(6)

        _say("4/6  disk pressure: read-only diagnostics, nothing is deleted")
        last = _latest_id(engine)
        engine.inject(HOST, "disk_fill", actor="demo")
        inc = _wait_status(engine, last, (m.DIAGNOSED, m.ESCALATED))
        _say(f"     incident #{inc['id']}: {inc['status']}" if inc else "     (timed out)")
        stop.wait(3)
        engine.inject(HOST, "restore", actor="demo")
        stop.wait(6)

        _say("5/6  alert while the service is actually healthy -> false alarm, no action")
        last = _latest_id(engine)
        post_event(url, token, {"host": HOST, "service": "AutoHeal HTTP Health", "state": "CRITICAL",
                                "state_type": "HARD", "attempt": 3, "output": "HTTP CRITICAL: timeout (blip)",
                                "source": "simulation"})
        inc = _wait_status(engine, last, (m.FALSE_ALARM, m.RECOVERED, m.ESCALATED), 20)
        _say(f"     incident #{inc['id']}: {inc['status']}" if inc else "     (timed out)")

        _say("6/6  alert storm: five duplicate alerts for one outage -> one recovery")
        cluster.stop_nginx()
        engine.record_injection(HOST, "nginx_stop", actor="demo")
        last = _latest_id(engine)
        for _ in range(5):
            post_event(url, token, {"host": HOST, "service": "AutoHeal Nginx Process", "state": "CRITICAL",
                                    "state_type": "HARD", "attempt": 3, "source": "simulation"})
        inc = _wait_status(engine, last, (m.RECOVERED, m.ESCALATED))
        _say(f"     incident #{inc['id']}: {inc['status']}, {inc['suppressed_count']} duplicates suppressed" if inc else "     (timed out)")

        _say("Scripted scenarios finished. The dashboard stays up: use 'Controlled failure testing' to try more. Ctrl-C to quit.")
    except Exception as exc:  # pragma: no cover - demo convenience
        _say(f"demo script stopped: {exc!r}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AutoHealOps local simulation demo")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data-dir", default="demo_data")
    ap.add_argument("--password", default="demo1234", help="dashboard password (user: admin)")
    ap.add_argument("--no-script", action="store_true", help="do not run the scripted scenarios")
    ap.add_argument("--keep-data", action="store_true", help="keep the previous demo database")
    args = ap.parse_args(argv)

    data = os.path.abspath(args.data_dir)
    os.makedirs(data, exist_ok=True)
    db = os.path.join(data, "incidents.db")
    if not args.keep_data:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(db + suffix)
            except FileNotFoundError:
                pass

    token = secrets.token_urlsafe(24)
    settings = Settings(
        db_path=db, state_dir=data, notify_log=os.path.join(data, "notifications.log"),
        hosts={HOST: "127.0.0.1"}, executor="simulated", cooldown_s=3.0, max_attempts=3,
        verify_retries=6, verify_delay_s=0.5, verify_successes=2, poll_interval_s=1.0,
        test_mode=True, event_token=token, dashboard_user="admin", dashboard_password=args.password,
        flap_max_recoveries=10,  # the scripted run triggers several recoveries
    )
    app = create_app(settings)
    engine = app.state.engine
    url = f"http://{args.host}:{args.port}"

    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True, name="uvicorn")
    t.start()
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.1)
    else:
        print("server did not start", file=sys.stderr)
        return 1

    nagios = SimulatedNagios(engine.cluster, lambda ev: post_event(url, token, ev), host=HOST, interval_s=1.0)
    nagios.start()

    print("\n" + "=" * 64)
    print("  AutoHealOps local demo (SIMULATED workload)")
    print(f"  Dashboard : {url}/")
    print(f"  Login     : admin / {args.password}")
    print("  Stop      : Ctrl-C")
    print("=" * 64 + "\n", flush=True)

    stop = threading.Event()
    if not args.no_script:
        threading.Thread(target=run_script, args=(engine, url, token, stop), daemon=True).start()
    try:
        while t.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nstopping…")
    finally:
        stop.set()
        nagios.stop()
        server.should_exit = True
        t.join(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""A self-contained simulated environment for tests and the local no-VM demo.

Everything produced through these classes is SIMULATED. The demo labels its
incidents (source="simulation") and the dashboard shows a banner, so simulated
numbers can never be mistaken for measurements of real infrastructure.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Callable, Dict, List, Optional

from .executor import ExecResult
from .health import HealthResult


class SimulatedCluster:
    """State of one pretend workload node."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.nginx_running = True
        self.config_valid = True
        self.disk_used_pct = 40
        self.fail_next_recoveries = 0   # make the next N recover attempts fail (to exercise retries)

    # fault injection ----------------------------------------------------
    def stop_nginx(self) -> None:
        with self.lock:
            self.nginx_running = False

    def break_config(self) -> None:
        with self.lock:
            self.config_valid = False
            self.nginx_running = False

    def fill_disk(self, pct: int = 92) -> None:
        with self.lock:
            self.disk_used_pct = pct

    def restore(self) -> None:
        with self.lock:
            self.config_valid = True
            self.nginx_running = True
            self.disk_used_pct = 40

    # observations -------------------------------------------------------
    def http_ok(self) -> bool:
        with self.lock:
            return self.nginx_running

    def disk_state(self) -> str:
        with self.lock:
            return "CRITICAL" if self.disk_used_pct >= 90 else "WARNING" if self.disk_used_pct >= 80 else "OK"


class SimulatedHealth:
    def __init__(self, cluster: SimulatedCluster):
        self.cluster = cluster

    def check(self, host: str) -> HealthResult:
        ok = self.cluster.http_ok()
        return HealthResult(ok, 4.0 if ok else None, "HTTP 200" if ok else "ConnectionRefused")


class SimulatedExecutor:
    """Behaves like the real playbooks (including refusing to restart on a bad config)."""

    def __init__(self, cluster: SimulatedCluster, playbook_seconds: float = 1.0):
        self.cluster = cluster
        self.playbook_seconds = playbook_seconds

    def run(self, playbook: str, host: str, extra: Optional[Dict[str, str]] = None) -> ExecResult:
        started = time.time()
        time.sleep(self.playbook_seconds)
        c = self.cluster
        rc, out = 0, ""
        with c.lock:
            if playbook == "recover_nginx.yml":
                if not c.config_valid:
                    rc, out = 2, "fatal: nginx configuration test failed; NOT restarting. [simulated]"
                elif c.fail_next_recoveries > 0:
                    c.fail_next_recoveries -= 1
                    rc, out = 2, "fatal: service did not become healthy [simulated transient failure]"
                else:
                    c.nginx_running = True
                    out = "RECOVERED: nginx restarted, /health=200 [simulated]"
            elif playbook == "diagnose_disk.yml":
                rc = 2 if c.disk_used_pct >= 80 else 0
                out = f"ROOT_USED_PERCENT={c.disk_used_pct}; no files were changed [simulated]"
            elif playbook == "verify_recovery.yml":
                rc = 0 if c.nginx_running else 2
            elif playbook == "inject_fault.yml":
                scenario = (extra or {}).get("scenario", "")
                if scenario == "nginx_stop":
                    c.nginx_running = False
                elif scenario == "nginx_break":
                    c.config_valid, c.nginx_running = False, False
                elif scenario == "disk_fill":
                    c.disk_used_pct = 92
                elif scenario == "restore":
                    c.config_valid, c.nginx_running, c.disk_used_pct = True, True, 40
                out = f"injected {scenario} [simulated]"
        return ExecResult(rc, out, time.time() - started)


def post_event(url: str, token: str, event: dict, timeout: float = 5.0) -> int:
    """POST an event to the engine's HTTP API (what the Nagios handler does with curl)."""
    req = urllib.request.Request(
        url.rstrip("/") + "/api/events",
        data=json.dumps(event).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.status


class SimulatedNagios(threading.Thread):
    """Mimics Nagios' SOFT/HARD state machine for the three monitored services and
    forwards state changes to the engine, like the event handler does."""

    SERVICES = ("AutoHeal HTTP Health", "AutoHeal Nginx Process", "AutoHeal Disk Root")

    def __init__(self, cluster: SimulatedCluster, post: Callable[[dict], object],
                 host: str = "autoheal-workload", interval_s: float = 1.0, max_attempts: int = 3):
        super().__init__(daemon=True, name="simulated-nagios")
        self.cluster, self.post, self.host = cluster, post, host
        self.interval_s, self.max_attempts = interval_s, max_attempts
        self._halt = threading.Event()
        self._state: Dict[str, dict] = {
            s: {"state": "OK", "attempt": 0, "hard": True, "since": time.time()} for s in self.SERVICES
        }

    def stop(self) -> None:
        self._halt.set()

    def _observe(self, service: str) -> str:
        if service == "AutoHeal HTTP Health":
            return "OK" if self.cluster.http_ok() else "CRITICAL"
        if service == "AutoHeal Nginx Process":
            return "OK" if self.cluster.nginx_running else "CRITICAL"
        return self.cluster.disk_state()

    def run(self) -> None:
        while not self._halt.is_set():
            for svc in self.SERVICES:
                self._tick(svc)
            self._halt.wait(self.interval_s)

    def _tick(self, svc: str) -> None:
        st = self._state[svc]
        new = self._observe(svc)
        events: List[dict] = []
        if new == "OK":
            if st["state"] != "OK":
                events.append(self._event(svc, "OK", "HARD", 1, st["since"]))
                st.update(state="OK", attempt=0, hard=True, since=time.time())
        else:
            if st["state"] != new:
                st.update(state=new, attempt=0, hard=False, since=time.time())
            st["attempt"] += 1
            if st["attempt"] >= self.max_attempts and not st["hard"]:
                st["hard"] = True
                events.append(self._event(svc, new, "HARD", st["attempt"], st["since"]))
            elif st["attempt"] == 1:
                events.append(self._event(svc, new, "SOFT", 1, st["since"]))
        for ev in events:
            try:
                self.post(ev)
            except Exception:  # engine briefly unavailable; the next state change retries
                pass

    def _event(self, svc: str, state: str, state_type: str, attempt: int, since: float) -> dict:
        return {
            "host": self.host, "service": svc, "state": state, "state_type": state_type,
            "attempt": attempt, "output": f"{svc} is {state} [simulated]",
            "last_state_change": int(since), "source": "simulation",
        }

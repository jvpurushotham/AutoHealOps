"""The incident engine: turns monitoring events into guarded, verified, audited recovery.

Lifecycle of a recover-type incident
    detected -> remediating -> verifying -> recovered
                     |             |
                     +--- retry (cooldown) ---+--> escalated   (limit reached / config error / flapping)

Guarantees
  * one open incident per (host, group): duplicate events are suppressed, not re-run
  * only allowlisted playbooks run (policies.py), one at a time per host
  * bounded attempts with a cooldown; a config error is not retried (a restart cannot fix it)
  * "recovered" requires the ENGINE's own HTTP checks to pass, not just Ansible's exit code
  * if the service is already healthy when we look, no action is taken (false alarm)
  * every decision is written to the audit trail
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
from typing import Any, Callable, Dict, List, Optional

from . import models as m
from .config import Settings
from .executor import ExecResult, Executor
from .health import HealthChecker
from .models import EventIn
from .notifier import Notifier
from .policies import POLICIES, SCENARIOS, Policy, policy_for
from .store import Store

log = logging.getLogger("autohealops.engine")


class Engine:
    def __init__(self, settings: Settings, store: Store, executor: Executor, health: HealthChecker,
                 notifier: Notifier, clock: Callable[[], float] = time.time):
        self.s, self.store, self.executor, self.health, self.notifier = settings, store, executor, health, notifier
        self.clock = clock
        self._lock = threading.RLock()            # serialises event decisions
        self._halt = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="remediate")
        self._futures: List[Future] = []
        self._host_locks: Dict[str, threading.Lock] = {}
        self._last_injection: Optional[Dict[str, Any]] = None
        self._poller: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._recover_orphans()
        if self.s.poll_interval_s > 0 and self._poller is None:
            self._poller = threading.Thread(target=self._poll_loop, daemon=True, name="health-poller")
            self._poller.start()

    def shutdown(self) -> None:
        self._halt.set()
        if self._poller:
            self._poller.join(timeout=5)
        self._pool.shutdown(wait=False, cancel_futures=True)

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Block until all remediation workers finish (used by tests and the demo)."""
        with self._lock:
            pending = [f for f in self._futures if not f.done()]
        done, not_done = wait_futures(pending, timeout=timeout)
        return not not_done

    def _recover_orphans(self) -> None:
        for inc in self.store.stuck_incidents():
            now = self.clock()
            self.store.update_incident(inc["id"], status=m.ESCALATED, cause="engine_restart", escalated_at=now,
                                       note="engine restarted while this incident was in progress; state unknown")
            self.store.audit("escalated", incident_id=inc["id"], host=inc["host"], service=inc["service"],
                             detail="engine restarted mid-incident; needs a human check")
            self.notifier.notify("ESCALATION", inc["host"], inc["service"],
                                 "Engine restarted while an incident was in progress; please verify the service.",
                                 inc["id"])

    def _poll_loop(self) -> None:
        last_prune = 0.0
        while not self._halt.is_set():
            for host in list(self.s.hosts):
                res = self.health.check(host)
                self.store.add_health_sample(self.clock(), host, res.ok, res.latency_ms)
            if self.clock() - last_prune > 86400:
                self.store.prune(self.clock() - self.s.retention_days * 86400)
                last_prune = self.clock()
            self._halt.wait(self.s.poll_interval_s)

    def _host_lock(self, host: str) -> threading.Lock:
        with self._lock:
            return self._host_locks.setdefault(host, threading.Lock())

    # ------------------------------------------------------------------ events
    def handle_event(self, ev: EventIn) -> Dict[str, Any]:
        now = self.clock()
        if ev.host not in self.s.hosts:
            self.store.audit("rejected", actor=ev.source, host=ev.host, service=ev.service,
                             detail="host is not in the allowlist")
            return {"decision": "ignored", "reason": "host_not_allowed"}
        policy = policy_for(ev.service)
        with self._lock:
            if policy is None:
                return {"decision": "ignored", "reason": "no_policy"}
            self.store.upsert_service_state(ev.host, ev.service, ev.state, ev.state_type, ev.output, now)
            if ev.state == "OK":
                return self._on_ok(ev, policy, now)
            if ev.state_type != "HARD" or ev.state not in policy.trigger_states:
                return {"decision": "ignored", "reason": "not_actionable"}
            inc = self.store.open_incident(ev.host, policy.group)
            if inc:
                self.store.bump_incident(inc["id"], "events_count")
                self.store.bump_incident(inc["id"], "suppressed_count")
                self.store.audit("duplicate_suppressed", incident_id=inc["id"], host=ev.host, service=ev.service,
                                 detail=f"{ev.service} {ev.state}: incident #{inc['id']} already open ({inc['status']})")
                return {"decision": "duplicate_suppressed", "incident_id": inc["id"]}
            return self._open_incident(ev, policy, now)

    def _on_ok(self, ev: EventIn, policy: Policy, now: float) -> Dict[str, Any]:
        inc = self.store.open_incident(ev.host, policy.group)
        if inc and ev.state_type == "HARD":
            if inc["status"] == m.ESCALATED:
                if policy.kind == "recover" and not self.health.check(ev.host).ok:
                    self.store.audit("nagios_ok_unconfirmed", incident_id=inc["id"], host=ev.host, service=ev.service,
                                     detail="Nagios reports OK but the engine's HTTP check still fails")
                else:
                    self.store.update_incident(inc["id"], status=m.RESOLVED_MANUALLY, closed_at=now)
                    self.store.audit("resolved_manually", incident_id=inc["id"], host=ev.host, service=ev.service,
                                     detail="service healthy again after escalation (fixed by a human)")
            elif inc["status"] == m.DIAGNOSED and policy.kind == "diagnose":
                self.store.update_incident(inc["id"], status=m.RESOLVED, closed_at=now)
                self.store.audit("resolved", incident_id=inc["id"], host=ev.host, service=ev.service,
                                 detail="Nagios reports the condition cleared")
            else:
                self.store.audit("nagios_ok", incident_id=inc["id"], host=ev.host, service=ev.service,
                                 detail="Nagios sees recovery; engine verifies independently")
        return {"decision": "recovery_seen", "incident_id": inc["id"] if inc else None}

    def _open_incident(self, ev: EventIn, policy: Policy, now: float) -> Dict[str, Any]:
        inj = self._take_injection(ev.host, now)
        fault_at = float(ev.last_state_change) if ev.last_state_change else now
        incident_id = self.store.create_incident(
            host=ev.host, service=ev.service, grp=policy.group, kind=policy.kind, status=m.DETECTED,
            detected_at=now, severity=policy.severity, source=ev.source,
            is_test=bool(inj) or ev.source == "simulation",
            injected_at=inj["at"] if inj else None, fault_at=fault_at, state_output=ev.output,
        )
        self.store.audit("detected", incident_id=incident_id, host=ev.host, service=ev.service,
                         detail=f"{ev.service} {ev.state} (HARD): {ev.output}"[:400])

        if policy.kind == "recover":
            recent = self.store.count_recovered_since(ev.host, policy.group, now - self.s.flap_window_s)
            if recent >= self.s.flap_max_recoveries:
                self._escalate(incident_id, ev.host, ev.service, "flapping",
                               f"{recent} automatic recoveries in the last {int(self.s.flap_window_s)}s; "
                               "stopping automation so a person can find the root cause")
                return {"decision": "escalated", "incident_id": incident_id, "reason": "flapping"}

        if policy.approval == "manual" or policy.group in self.s.manual_approval_groups:
            self.store.update_incident(incident_id, status=m.AWAITING_APPROVAL)
            self.store.audit("approval_required", incident_id=incident_id, host=ev.host, service=ev.service,
                             detail=f"policy requires manual approval before running {policy.playbook}")
            self.notifier.notify("APPROVAL_NEEDED", ev.host, ev.service,
                                 f"Approve or reject incident #{incident_id} in the dashboard.", incident_id)
            return {"decision": "awaiting_approval", "incident_id": incident_id}

        self._submit(incident_id)
        return {"decision": "remediating", "incident_id": incident_id}

    # ------------------------------------------------------------------ operator actions
    def approve(self, incident_id: int, actor: str) -> Dict[str, Any]:
        with self._lock:
            inc = self.store.get_incident(incident_id)
            if not inc or inc["status"] != m.AWAITING_APPROVAL:
                raise ValueError("incident is not awaiting approval")
            self.store.audit("approved", actor=actor, incident_id=incident_id, host=inc["host"], service=inc["service"])
            self._submit(incident_id)
        return {"decision": "remediating", "incident_id": incident_id}

    def reject(self, incident_id: int, actor: str) -> Dict[str, Any]:
        with self._lock:
            inc = self.store.get_incident(incident_id)
            if not inc or inc["status"] != m.AWAITING_APPROVAL:
                raise ValueError("incident is not awaiting approval")
            self.store.update_incident(incident_id, status=m.REJECTED, closed_at=self.clock())
            self.store.audit("rejected_by_operator", actor=actor, incident_id=incident_id,
                             host=inc["host"], service=inc["service"])
        return {"decision": "rejected", "incident_id": incident_id}

    # ------------------------------------------------------------------ test mode (controlled failure testing)
    def record_injection(self, host: str, scenario: str, actor: str = "test") -> None:
        """Remember that a fault was injected on purpose, so the next incident is labelled as a test."""
        self._require_test_mode()
        if host not in self.s.hosts or scenario not in SCENARIOS:
            raise ValueError("unknown host or scenario")
        with self._lock:
            self._last_injection = None if scenario == "restore" else {
                "host": host, "scenario": scenario, "at": self.clock(), "consumed": False}
        self.store.audit("fault_injected", actor=actor, host=host, detail=f"scenario={scenario}")

    def inject(self, host: str, scenario: str, actor: str = "operator") -> Dict[str, Any]:
        """Apply a safe, predefined fault through the allowlisted inject_fault.yml playbook."""
        self.record_injection(host, scenario, actor)
        extra = {"scenario": scenario}
        if scenario == "disk_fill":
            extra["fill_mb"] = "1024"

        def _work() -> None:
            res: ExecResult = self.executor.run("inject_fault.yml", host, extra)
            self.store.audit("fault_applied" if res.rc == 0 else "fault_failed", actor=actor, host=host,
                             detail=f"scenario={scenario} rc={res.rc}")
        self._submit_callable(_work)
        return {"accepted": True, "scenario": scenario}

    def _require_test_mode(self) -> None:
        if not self.s.test_mode:
            raise PermissionError("test mode is disabled (set ENGINE_TEST_MODE=1)")

    def _take_injection(self, host: str, now: float) -> Optional[Dict[str, Any]]:
        inj = self._last_injection
        if inj and not inj["consumed"] and inj["host"] == host and now - inj["at"] <= self.s.injection_ttl_s:
            inj["consumed"] = True
            return inj
        return None

    # ------------------------------------------------------------------ workers
    def _submit(self, incident_id: int) -> None:
        self._submit_callable(lambda: self._run_incident(incident_id))

    def _submit_callable(self, fn: Callable[[], None]) -> None:
        fut = self._pool.submit(fn)
        with self._lock:
            self._futures = [f for f in self._futures if not f.done()] + [fut]

    def _run_incident(self, incident_id: int) -> None:
        try:
            inc = self.store.get_incident(incident_id)
            if not inc:
                return
            policy = POLICIES[inc["service"]]
            if policy.kind == "diagnose":
                self._run_diagnose(inc, policy)
            else:
                self._run_recovery(inc, policy)
        except Exception as exc:  # never let a worker die silently
            log.exception("incident %s failed", incident_id)
            inc = self.store.get_incident(incident_id) or {}
            self._escalate(incident_id, inc.get("host", ""), inc.get("service", ""), "engine_error", f"internal error: {exc}")

    def _run_recovery(self, inc: Dict[str, Any], policy: Policy) -> None:
        iid, host, service = inc["id"], inc["host"], inc["service"]
        max_attempts = policy.max_attempts or self.s.max_attempts
        self.store.update_incident(iid, status=m.REMEDIATING, remediation_started_at=self.clock())
        self.store.audit("remediation_started", incident_id=iid, host=host, service=service,
                         detail=f"playbook={policy.playbook} max_attempts={max_attempts}")

        if self.health.check(host).ok:
            self.store.update_incident(iid, status=m.FALSE_ALARM, closed_at=self.clock(),
                                       note="service was healthy when the engine checked; no action taken")
            self.store.audit("false_alarm", incident_id=iid, host=host, service=service,
                             detail="HTTP health check passes; no action taken")
            return

        cause = "service_failure"
        for n in range(1, max_attempts + 1):
            if n > 1:
                if self._wait_or_recovered(host, self.s.cooldown_s):
                    self._mark_recovered(iid, host, service, "recovered by itself during the cooldown")
                    return
                if self._halt.is_set():
                    return
            attempt_id = self.store.add_attempt(iid, n, policy.playbook, self.clock())
            self.store.update_incident(iid, status=m.REMEDIATING, attempts=n)
            with self._host_lock(host):
                res = self.executor.run(policy.playbook, host)
            self.store.update_incident(iid, status=m.VERIFYING)
            verified = res.rc == 0 and self._verify(host)
            outcome = "success" if verified else ("playbook_failed" if res.rc != 0 else "verification_failed")
            self.store.update_attempt(attempt_id, finished_at=self.clock(), rc=res.rc, outcome=outcome,
                                      verified=int(verified), duration_s=res.duration_s,
                                      output_tail=res.output[-1500:], report_path=res.report_path)
            self.store.update_incident(iid, last_output=res.output[-2000:])
            self.store.audit("attempt_succeeded" if verified else "attempt_failed", incident_id=iid, host=host,
                             service=service, detail=f"attempt {n}/{max_attempts}: rc={res.rc}, {outcome}")
            if verified:
                self._mark_recovered(iid, host, service, "verified by independent HTTP checks")
                return
            cause = self._classify(res)
            self.store.update_incident(iid, cause=cause)
            if cause == "config_error":
                self.store.audit("retry_skipped", incident_id=iid, host=host, service=service,
                                 detail="nginx configuration is invalid; restarting cannot fix it")
                break
        self._escalate(iid, host, service, cause,
                       f"automatic recovery stopped (cause: {cause}); human intervention required")

    def _run_diagnose(self, inc: Dict[str, Any], policy: Policy) -> None:
        iid, host, service = inc["id"], inc["host"], inc["service"]
        self.store.update_incident(iid, status=m.REMEDIATING, remediation_started_at=self.clock())
        attempt_id = self.store.add_attempt(iid, 1, policy.playbook, self.clock())
        with self._host_lock(host):
            res = self.executor.run(policy.playbook, host)
        # diagnose_disk.yml exits 2 BY DESIGN when pressure is found: that is a finding, not a failure.
        ok = res.rc in (0, 2) and not res.timed_out
        self.store.update_attempt(attempt_id, finished_at=self.clock(), rc=res.rc,
                                  outcome="diagnosed" if ok else "diagnostic_failed", verified=None,
                                  duration_s=res.duration_s, output_tail=res.output[-1500:], report_path=res.report_path)
        if not ok:
            self._escalate(iid, host, service, "diagnostic_failed", "could not collect disk diagnostics")
            return
        self.store.update_incident(iid, status=m.DIAGNOSED, cause="disk_pressure", attempts=1,
                                   last_output=res.output[-2000:])
        self.store.audit("diagnosed", incident_id=iid, host=host, service=service,
                         detail=f"read-only diagnostics stored ({res.report_path or 'no report file'}); nothing deleted")
        self.notifier.notify("DIAGNOSTIC", host, service,
                             "Disk pressure detected. Diagnostics collected; no files were changed.", iid)

    # ------------------------------------------------------------------ helpers
    def _classify(self, res: ExecResult) -> str:
        """Rule-based cause classification (an LLM could be added here for *classification only*)."""
        text = res.output.lower()
        if "configuration test failed" in text:
            return "config_error"
        if res.timed_out:
            return "timeout"
        return "service_failure"

    def _verify(self, host: str) -> bool:
        streak = 0
        for i in range(self.s.verify_retries):
            if self.health.check(host).ok:
                streak += 1
                if streak >= self.s.verify_successes:
                    return True
            else:
                streak = 0
            if i < self.s.verify_retries - 1 and self._halt.wait(self.s.verify_delay_s):
                return False
        return False

    def _wait_or_recovered(self, host: str, seconds: float) -> bool:
        deadline = self.clock() + seconds
        step = max(0.02, min(2.0, seconds / 5))
        while self.clock() < deadline:
            if self._halt.wait(step):
                return False
            if self.health.check(host).ok:
                return True
        return False

    def _mark_recovered(self, iid: int, host: str, service: str, note: str) -> None:
        now = self.clock()
        self.store.update_incident(iid, status=m.RECOVERED, recovered_at=now, closed_at=now, note=note)
        self.store.audit("recovered", incident_id=iid, host=host, service=service, detail=note)
        self.notifier.notify("RECOVERED", host, service, f"Incident #{iid} recovered: {note}", iid, email=False)

    def _escalate(self, iid: int, host: str, service: str, cause: str, message: str) -> None:
        now = self.clock()
        self.store.update_incident(iid, status=m.ESCALATED, cause=cause, escalated_at=now, note=message)
        self.store.audit("escalated", incident_id=iid, host=host, service=service, detail=f"{cause}: {message}")
        self.notifier.notify("ESCALATION", host, service, f"Incident #{iid}: {message}", iid)

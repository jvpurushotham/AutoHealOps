"""Reliability metrics computed ONLY from recorded incidents, attempts and health samples.

Nothing here is estimated or defaulted: with no data a metric is None (null), never a
made-up number. Every metric carries the sample size it was computed from.
"""
from __future__ import annotations

import time
from statistics import mean, median
from typing import Any, Dict, List, Optional

from . import models as m
from .store import Store

_FAILED_OUTCOMES = {"playbook_failed", "verification_failed", "diagnostic_failed"}


def _stat(values: List[float]) -> Dict[str, Any]:
    if not values:
        return {"mean_s": None, "median_s": None, "max_s": None, "n": 0}
    return {"mean_s": round(mean(values), 2), "median_s": round(median(values), 2),
            "max_s": round(max(values), 2), "n": len(values)}


def compute(store: Store, include_test: Optional[bool] = None, window_s: Optional[float] = None,
            host: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """include_test: None/True = all incidents, False = exclude test/simulated incidents."""
    now = time.time() if now is None else now
    since = None if window_s is None else now - window_s
    incidents = store.list_incidents(limit=1_000_000, include_test=include_test, since=since)
    if host:
        incidents = [i for i in incidents if i["host"] == host]
    ids = {i["id"] for i in incidents}
    recover = [i for i in incidents if i["kind"] == "recover"]

    recovered = [i for i in recover if i["status"] == m.RECOVERED]
    failed_auto = [i for i in recover if i["status"] in (m.ESCALATED, m.RESOLVED_MANUALLY)]
    decided = len(recovered) + len(failed_auto)

    def span(rows: List[Dict[str, Any]], end: str, start_cols: tuple) -> List[float]:
        out = []
        for r in rows:
            start = next((r[c] for c in start_cols if r.get(c) is not None), None)
            if r.get(end) is not None and start is not None:
                out.append(max(0.0, r[end] - start))
        return out

    attempts = [a for a in store.list_attempts(since=since) if a["incident_id"] in ids]
    failed_attempts = [a for a in attempts if a["outcome"] in _FAILED_OUTCOMES]

    by_status: Dict[str, int] = {}
    by_cause: Dict[str, int] = {}
    for i in incidents:
        by_status[i["status"]] = by_status.get(i["status"], 0) + 1
        if i["cause"]:
            by_cause[i["cause"]] = by_cause.get(i["cause"], 0) + 1

    avail = store.health_summary(since if since is not None else 0, host)
    total = int(avail["total"] or 0)
    availability = {
        "percent": round(100.0 * int(avail["ok_n"]) / total, 3) if total else None,
        "samples": total,
        "failed_samples": total - int(avail["ok_n"] or 0),
        "first_sample": avail["first_ts"], "last_sample": avail["last_ts"],
    }

    return {
        "generated_at": now,
        "scope": {"include_test": include_test is not False, "window_s": window_s, "host": host},
        "incidents": {
            "total": len(incidents),
            "active": sum(1 for i in incidents if i["status"] in m.ACTIVE_STATUSES),
            "escalated_open": by_status.get(m.ESCALATED, 0),
            "by_status": by_status,
            "by_cause": by_cause,
        },
        "recovery": {
            "success_rate_percent": round(100.0 * len(recovered) / decided, 1) if decided else None,
            "recovered": len(recovered),
            "failed_or_escalated": len(failed_auto),
            "decided": decided,
        },
        "mttr_from_detection": _stat(span(recovered, "recovered_at", ("detected_at",))),
        "mttr_from_fault": _stat(span(recovered, "recovered_at", ("injected_at", "fault_at", "detected_at"))),
        "detection_delay": _stat(span(recover, "detected_at", ("injected_at", "fault_at"))),
        "attempts": {"total": len(attempts), "failed": len(failed_attempts)},
        "suppressed_duplicates": sum(int(i["suppressed_count"] or 0) for i in incidents),
        "false_alarms": by_status.get(m.FALSE_ALARM, 0),
        "escalations": sum(1 for i in incidents if i["escalated_at"] is not None),
        "availability": availability,
        "definitions": {
            "success_rate": "recovered / (recovered + escalated or later fixed by a human), recover-type incidents only",
            "mttr_from_detection": "Nagios HARD event -> engine-verified recovery",
            "mttr_from_fault": "fault start -> verified recovery; fault start is the injection time for test incidents, "
                               "otherwise the first failed Nagios check (so it under-counts true outage time)",
            "detection_delay": "fault start -> HARD event (Nagios retries before declaring a failure)",
            "false_alarm": "incident opened but the HTTP check passed when the engine looked; no action taken",
            "availability": "share of periodic engine HTTP health samples that passed",
        },
    }

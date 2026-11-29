"""Print a Markdown results report from the incident database (for the README / docs).

    python -m incident_engine.report --db /var/lib/autohealops/incidents.db --real-only

Everything printed comes from recorded data; nothing is estimated.
"""
from __future__ import annotations

import argparse
import time

from . import metrics
from .store import Store


def _d(v):
    return "–" if v is None else (f"{v:.1f} s" if isinstance(v, (int, float)) else str(v))


def render(store: Store, include_test: bool | None, window_hours: float | None) -> str:
    m = metrics.compute(store, include_test=include_test, window_s=window_hours * 3600 if window_hours else None)
    r, av = m["recovery"], m["availability"]
    lines = [
        "## Measured results", "",
        f"_Generated {time.strftime('%Y-%m-%d %H:%M:%S')} from the incident database. "
        f"Scope: {'all incidents (including test and simulated)' if m['scope']['include_test'] else 'real incidents only'}._", "",
        "| Metric | Value | Sample |", "|---|---|---|",
        f"| Incidents | {m['incidents']['total']} | by status: {m['incidents']['by_status']} |",
        f"| Recovery success rate | {'–' if r['success_rate_percent'] is None else str(r['success_rate_percent']) + '%'} | "
        f"{r['recovered']} recovered / {r['decided']} decided |",
        f"| MTTR, detected → verified | {_d(m['mttr_from_detection']['mean_s'])} (median {_d(m['mttr_from_detection']['median_s'])}) | n={m['mttr_from_detection']['n']} |",
        f"| MTTR, fault → verified | {_d(m['mttr_from_fault']['mean_s'])} | n={m['mttr_from_fault']['n']} |",
        f"| Detection delay | {_d(m['detection_delay']['mean_s'])} | n={m['detection_delay']['n']} |",
        f"| Failed recovery attempts | {m['attempts']['failed']} | of {m['attempts']['total']} attempts |",
        f"| Escalations | {m['escalations']} | |",
        f"| Duplicate alerts suppressed | {m['suppressed_duplicates']} | |",
        f"| False alarms | {m['false_alarms']} | |",
        f"| HTTP availability | {'–' if av['percent'] is None else str(av['percent']) + '%'} | {av['samples']} samples |",
        "", "### Definitions", "",
    ]
    lines += [f"- **{k}**: {v}" for k, v in m["definitions"].items()]
    inc = store.list_incidents(limit=50, include_test=include_test)
    lines += ["", "### Recent incidents", "", "| # | Service | Status | Cause | Attempts | Test |", "|---|---|---|---|---|---|"]
    lines += [f"| {i['id']} | {i['service']} | {i['status']} | {i['cause'] or '–'} | {i['attempts']} | {'yes' if i['is_test'] else ''} |" for i in inc]
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--real-only", action="store_true", help="exclude test and simulated incidents")
    ap.add_argument("--window-hours", type=float)
    a = ap.parse_args()
    print(render(Store(a.db), False if a.real_only else None, a.window_hours))


if __name__ == "__main__":
    main()

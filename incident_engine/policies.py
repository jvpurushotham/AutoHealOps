"""Safe remediation policies.

This module is the ONLY place that decides which monitoring events may cause an
action, and which action. Incoming events are never executed or interpolated:
their service name is only a lookup key into POLICIES.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple

# Playbooks the engine may ever run (basenames under ansible/playbooks/).
# inject_fault.yml is only reachable through the test-mode API.
ALLOWED_PLAYBOOKS = frozenset(
    {"recover_nginx.yml", "diagnose_disk.yml", "verify_recovery.yml", "inject_fault.yml"}
)

# Test-mode fault scenarios (enum, never free text).
SCENARIOS = ("nginx_stop", "nginx_break", "disk_fill", "restore")


@dataclass(frozen=True)
class Policy:
    service: str                      # Nagios service description (lookup key)
    group: str                        # incidents of one group share one open incident per host
    kind: str                         # "recover" (changes state) | "diagnose" (read-only)
    playbook: str
    trigger_states: Tuple[str, ...]   # Nagios states that open an incident (HARD only)
    severity: str = "critical"
    approval: str = "auto"            # "auto" | "manual"
    max_attempts: Optional[int] = None  # None -> Settings.max_attempts
    verify_http: bool = True          # verify recovery with an HTTP check

    def __post_init__(self) -> None:
        if self.playbook not in ALLOWED_PLAYBOOKS:
            raise ValueError(f"playbook {self.playbook!r} is not allowlisted")
        if self.kind not in {"recover", "diagnose"}:
            raise ValueError("kind must be recover or diagnose")


POLICIES: Dict[str, Policy] = {
    p.service: p
    for p in (
        # Both checks describe the same outage; sharing a group means ONE incident, ONE recovery run.
        Policy("AutoHeal Nginx Process", "nginx", "recover", "recover_nginx.yml", ("CRITICAL",)),
        Policy("AutoHeal HTTP Health", "nginx", "recover", "recover_nginx.yml", ("CRITICAL",)),
        # Disk pressure: diagnostics only. Nothing is ever deleted automatically.
        Policy("AutoHeal Disk Root", "disk", "diagnose", "diagnose_disk.yml",
               ("WARNING", "CRITICAL"), severity="warning", verify_http=False),
    )
}


def policy_for(service: str) -> Optional[Policy]:
    return POLICIES.get(service)


def describe() -> list[dict]:
    """Public, read-only summary for the dashboard."""
    return [
        {
            "service": p.service, "group": p.group, "kind": p.kind, "playbook": p.playbook,
            "trigger_states": list(p.trigger_states), "approval": p.approval,
        }
        for p in POLICIES.values()
    ]

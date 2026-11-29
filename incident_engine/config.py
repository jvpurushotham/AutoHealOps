"""Runtime settings, read from environment variables (see scripts/install_engine.sh)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, FrozenSet


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _hosts(value: str) -> Dict[str, str]:
    """'name=address,name2=address2' -> {name: address}"""
    out: Dict[str, str] = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, addr = part.partition("=")
        out[name.strip()] = (addr or name).strip()
    return out


@dataclass(frozen=True)
class Settings:
    # storage / paths
    db_path: str = "/var/lib/autohealops/incidents.db"
    state_dir: str = "/var/lib/autohealops"
    notify_log: str = "/var/log/autohealops/notifications.log"
    ansible_dir: str = "/opt/autohealops/ansible"
    ssh_key: str = "/etc/autohealops/ansible_key"
    dashboard_dir: str = ""  # empty -> <repo>/dashboard

    # security
    event_token: str = ""
    dashboard_user: str = "admin"
    dashboard_password: str = ""
    insecure_dev: bool = False

    # what we manage: host name -> address used for health checks
    hosts: Dict[str, str] = field(default_factory=lambda: {"autoheal-workload": "127.0.0.1"})
    health_url_template: str = "http://{address}/health"

    # remediation policy defaults (individual policies may override attempts)
    executor: str = "ansible"  # "ansible" | "simulated"
    cooldown_s: float = 300.0          # wait between attempts inside one incident
    max_attempts: int = 3              # attempts per incident, then escalate
    flap_window_s: float = 3600.0      # flapping guard window
    flap_max_recoveries: int = 3       # this many auto-recoveries in the window -> escalate instead
    playbook_timeout_s: float = 300.0
    verify_retries: int = 6            # post-recovery HTTP checks
    verify_delay_s: float = 5.0
    verify_successes: int = 2          # consecutive passes needed to call it recovered
    injection_ttl_s: float = 900.0

    # background health sampling (for availability); 0 disables
    poll_interval_s: float = 15.0
    retention_days: int = 30

    # features
    test_mode: bool = False
    manual_approval_groups: FrozenSet[str] = frozenset()
    admin_email: str = ""

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        e = os.environ if env is None else env
        d = cls()
        return cls(
            db_path=e.get("ENGINE_DB_PATH", d.db_path),
            state_dir=e.get("ENGINE_STATE_DIR", d.state_dir),
            notify_log=e.get("ENGINE_NOTIFY_LOG", d.notify_log),
            ansible_dir=e.get("ENGINE_ANSIBLE_DIR", d.ansible_dir),
            ssh_key=e.get("ENGINE_SSH_KEY", d.ssh_key),
            dashboard_dir=e.get("ENGINE_DASHBOARD_DIR", d.dashboard_dir),
            event_token=e.get("ENGINE_EVENT_TOKEN", ""),
            dashboard_user=e.get("ENGINE_DASHBOARD_USER", d.dashboard_user),
            dashboard_password=e.get("ENGINE_DASHBOARD_PASSWORD", ""),
            insecure_dev=_bool(e.get("ENGINE_INSECURE_DEV")),
            hosts=_hosts(e.get("ENGINE_HOSTS", "")) or dict(d.hosts),
            health_url_template=e.get("ENGINE_HEALTH_URL", d.health_url_template),
            executor=e.get("ENGINE_EXECUTOR", d.executor),
            cooldown_s=float(e.get("ENGINE_COOLDOWN_SECONDS", d.cooldown_s)),
            max_attempts=int(e.get("ENGINE_MAX_ATTEMPTS", d.max_attempts)),
            flap_window_s=float(e.get("ENGINE_FLAP_WINDOW_SECONDS", d.flap_window_s)),
            flap_max_recoveries=int(e.get("ENGINE_FLAP_MAX_RECOVERIES", d.flap_max_recoveries)),
            playbook_timeout_s=float(e.get("ENGINE_PLAYBOOK_TIMEOUT", d.playbook_timeout_s)),
            verify_retries=int(e.get("ENGINE_VERIFY_RETRIES", d.verify_retries)),
            verify_delay_s=float(e.get("ENGINE_VERIFY_DELAY", d.verify_delay_s)),
            verify_successes=int(e.get("ENGINE_VERIFY_SUCCESSES", d.verify_successes)),
            injection_ttl_s=float(e.get("ENGINE_INJECTION_TTL", d.injection_ttl_s)),
            poll_interval_s=float(e.get("ENGINE_POLL_INTERVAL", d.poll_interval_s)),
            retention_days=int(e.get("ENGINE_RETENTION_DAYS", d.retention_days)),
            test_mode=_bool(e.get("ENGINE_TEST_MODE")),
            manual_approval_groups=frozenset(
                x.strip() for x in e.get("ENGINE_MANUAL_APPROVAL_GROUPS", "").split(",") if x.strip()
            ),
            admin_email=e.get("ENGINE_ADMIN_EMAIL", ""),
        )

    def validate(self) -> None:
        """Refuse to start with missing secrets unless explicitly in insecure dev mode."""
        if self.insecure_dev:
            return
        problems = []
        if len(self.event_token) < 16:
            problems.append("ENGINE_EVENT_TOKEN must be set (16+ characters)")
        if len(self.dashboard_password) < 8:
            problems.append("ENGINE_DASHBOARD_PASSWORD must be set (8+ characters)")
        if self.executor not in {"ansible", "simulated"}:
            problems.append("ENGINE_EXECUTOR must be 'ansible' or 'simulated'")
        if problems:
            raise RuntimeError("; ".join(problems))

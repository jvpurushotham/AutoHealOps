"""Independent HTTP health checks (used for false-alarm detection, recovery
verification and availability sampling). Separate from Nagios and Ansible on
purpose: recovery is only declared after the engine itself sees the app respond."""
from __future__ import annotations

import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Protocol

from .config import Settings


@dataclass
class HealthResult:
    ok: bool
    latency_ms: float | None
    detail: str = ""


class HealthChecker(Protocol):
    def check(self, host: str) -> HealthResult: ...


class HttpHealth:
    def __init__(self, settings: Settings, timeout_s: float = 4.0):
        self.settings = settings
        self.timeout_s = timeout_s

    def check(self, host: str) -> HealthResult:
        address = self.settings.hosts.get(host)
        if not address:
            return HealthResult(False, None, "unknown host")
        url = self.settings.health_url_template.format(address=address)
        started = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "autohealops-health/1"})
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:  # noqa: S310 (fixed http URL from config)
                ok = resp.status == 200
                return HealthResult(ok, (time.monotonic() - started) * 1000, f"HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            return HealthResult(False, (time.monotonic() - started) * 1000, f"HTTP {exc.code}")
        except Exception as exc:  # connection refused, timeout, DNS ...
            return HealthResult(False, None, type(exc).__name__)

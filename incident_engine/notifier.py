"""Notifications: always a local log line; email only if a working `mail` exists."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from typing import Optional

from .config import Settings

log = logging.getLogger("autohealops.notify")
_PRINTABLE = re.compile(r"[^\x20-\x7e]")


def _clean(text: str, limit: int = 500) -> str:
    return _PRINTABLE.sub(" ", text)[:limit]


class Notifier:
    def __init__(self, settings: Settings):
        self.s = settings
        self.sent: list[dict] = []  # in-memory copy, handy for tests

    def notify(self, kind: str, host: str, service: str, message: str,
               incident_id: Optional[int] = None, email: bool = True) -> None:
        kind, host, service, message = _clean(kind, 40), _clean(host, 80), _clean(service, 80), _clean(message)
        self.sent.append({"kind": kind, "host": host, "service": service, "message": message, "incident_id": incident_id})
        line = "%s [%s] incident=%s host=%s service=\"%s\" %s\n" % (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), kind, incident_id or "-", host, service, message)
        try:
            os.makedirs(os.path.dirname(self.s.notify_log), exist_ok=True)
            with open(self.s.notify_log, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError as exc:
            log.warning("cannot write notification log: %s", exc)
        log.warning("NOTIFY %s", line.strip())

        mail = shutil.which("mail")
        if email and self.s.admin_email and mail and re.fullmatch(r"[A-Za-z0-9._%+@-]+", self.s.admin_email):
            try:
                subprocess.run(  # noqa: S603
                    [mail, "-s", f"[AutoHealOps][{kind}] {host} / {service}", self.s.admin_email],
                    input=message, text=True, timeout=15, check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("mail failed: %s", exc)

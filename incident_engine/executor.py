"""Runs approved Ansible playbooks. Never a shell, never caller-supplied commands."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Dict, Optional, Protocol

from .config import Settings
from .policies import ALLOWED_PLAYBOOKS, SCENARIOS

_TAIL_CHARS = 6000
_EXTRA_VARS = {
    "scenario": re.compile(r"^(" + "|".join(SCENARIOS) + r")$"),
    "fill_mb": re.compile(r"^[0-9]{1,4}$"),
}


@dataclass
class ExecResult:
    rc: int
    output: str
    duration_s: float
    timed_out: bool = False
    report_path: Optional[str] = None


class Executor(Protocol):
    def run(self, playbook: str, host: str, extra: Optional[Dict[str, str]] = None) -> ExecResult: ...


class AnsibleExecutor:
    def __init__(self, settings: Settings):
        self.s = settings

    def build_command(self, playbook: str, host: str, extra: Optional[Dict[str, str]] = None) -> list[str]:
        """Pure function (unit-tested): validates every input and returns an argv list."""
        if playbook not in ALLOWED_PLAYBOOKS:
            raise ValueError(f"playbook not allowlisted: {playbook!r}")
        if host not in self.s.hosts:
            raise ValueError(f"host not allowlisted: {host!r}")
        cmd = [
            "ansible-playbook",
            "-i", os.path.join(self.s.ansible_dir, "inventory", "hosts.ini"),
            os.path.join(self.s.ansible_dir, "playbooks", playbook),
            "--limit", host,
        ]
        for key, value in (extra or {}).items():
            pattern = _EXTRA_VARS.get(key)
            if pattern is None or not pattern.match(str(value)):
                raise ValueError(f"extra var not allowed: {key}={value!r}")
            cmd += ["-e", f"{key}={value}"]
        return cmd

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        state = self.s.state_dir
        env.update(
            HOME=state,
            ANSIBLE_CONFIG=os.path.join(self.s.ansible_dir, "ansible.cfg"),
            ANSIBLE_HOST_KEY_CHECKING="False",
            ANSIBLE_PRIVATE_KEY_FILE=self.s.ssh_key,
            ANSIBLE_LOCAL_TEMP=os.path.join(state, "ansible-tmp"),
            ANSIBLE_SSH_CONTROL_PATH_DIR=os.path.join(state, "ansible-cp"),
            ANSIBLE_SSH_ARGS="-o ControlMaster=auto -o ControlPersist=30s -o UserKnownHostsFile=/dev/null",
            ANSIBLE_NOCOLOR="1",
        )
        return env

    def run(self, playbook: str, host: str, extra: Optional[Dict[str, str]] = None) -> ExecResult:
        cmd = self.build_command(playbook, host, extra)
        os.makedirs(os.path.join(self.s.state_dir, "ansible-tmp"), exist_ok=True)
        os.makedirs(os.path.join(self.s.state_dir, "ansible-cp"), exist_ok=True)
        runs = os.path.join(self.s.state_dir, "runs")
        os.makedirs(runs, exist_ok=True)
        started = time.time()
        report = os.path.join(runs, f"{host}_{playbook[:-4]}_{int(started)}.log")

        proc = subprocess.Popen(  # noqa: S603 (argv list, validated above, no shell)
            cmd, cwd=self.s.ansible_dir, env=self._env(), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=self.s.playbook_timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(proc.pid, signal.SIGKILL)  # kill ansible and its ssh children
            out, _ = proc.communicate()
        rc = proc.returncode if not timed_out else 124
        try:
            with open(report, "w", encoding="utf-8") as fh:
                fh.write(out or "")
        except OSError:
            report = None  # type: ignore[assignment]
        return ExecResult(rc, (out or "")[-_TAIL_CHARS:], time.time() - started, timed_out, report)

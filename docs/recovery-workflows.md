# Recovery workflows

## Nginx stopped / site unhealthy — `recover_nginx.yml` (kind: recover)
1. Inspect systemd state.
2. `nginx -t`. **Invalid config → stop, do not restart** (restart can't fix it; Puppet/human restores config).
3. Restart if not active.
4. Wait for port 80, verify `/health` returns 200 (bounded `until/retries/delay`).
5. Confirm unit is `active`. Non-zero exit if any step fails.

If nginx is active but `/health` still fails, no restart is attempted: verification fails, the playbook exits non-zero, and repeated failures escalate. (A policy allowing a restart in this case is a Phase 4 decision.)

Triggered by `AutoHeal Nginx Process` or `AutoHeal HTTP Health` at CRITICAL HARD. Both map to the same playbook key, so one outage = one run.

## Disk pressure — `diagnose_disk.yml` (kind: diagnose)
Read-only: filesystem usage, largest dirs under `/var`, files over 50 MB in `/var/log` and `/tmp`, journal size. Exits non-zero when `/` ≥ 80% used so the report is flagged. The handler stores the report and notifies; **no files are deleted or rotated automatically**. Approved log rotation is a later, explicit playbook.

## Escalation
After `AUTOHEAL_MAX_ATTEMPTS` (3) attempts within an hour the handler stops, logs `escalated`, and writes one `ESCALATION` notification (plus email if `mail` is configured). Logs are preserved.

## Not automated (by design)
Reboots, deleting arbitrary files, infrastructure changes, CPU-load remediation.

## Who runs these workflows
With the incident engine installed (`scripts/install_engine.sh`), the Nagios handler only forwards events; the engine applies the policy above (and also: duplicate suppression per host+group, a flapping guard, optional manual approval, and its own independent HTTP verification before declaring recovery). If the engine is unreachable the handler's local policy (same allowlist, lock, cooldown, retry limit, escalation) takes over, so failures are never left unattended. See `docs/architecture.md`.

# Demo scenarios and what to record

Run each scenario several times on the VM lab (Option B/C in the README) and report **measured** values from the dashboard or the report tool. Option A (simulation) numbers are never performance results.

| # | Trigger (on the monitor, or the dashboard test panel) | Expected | Where to see it |
|---|---|---|---|
| 1 | `simulate_failure.sh nginx_stop` | Nagios CRITICAL → HARD → incident → `recovered`; `/health` = 200 | incident timeline; MTTR tiles |
| 2 | make recovery fail: `nginx_break` | engine refuses to restart (`config_error`), escalates, notification written | status `escalated`, cause `config_error` |
| 3 | stop nginx so that both Nagios checks fire | one incident, other alert counted as a suppressed duplicate | "Duplicates suppressed" tile |
| 4 | `simulate_failure.sh disk_fill 6000` | `diagnosed`, report stored, nothing deleted | incident cause `disk_pressure` |
| 5 | edit `/etc/nginx/nginx.conf` on the workload, then `sudo /opt/puppetlabs/bin/puppet agent -t` | Puppet restores the approved config | `diff` against `puppet/modules/nginx/templates/nginx.conf.epp` |
| 6 | stop nginx 4 times within an hour | 4th incident escalates as `flapping` (no 4th automatic run) | incident cause `flapping` |
| 7 | stop `autohealops-engine`, then `nginx_stop` | handler logs `engine_unreachable` + `fallback_local`; local policy recovers nginx | `/var/log/autohealops/handler.log` |
| 8 | `ENGINE_MANUAL_APPROVAL_GROUPS=nginx`, restart engine, `nginx_stop` | `awaiting_approval`; recovery runs only after you click Approve | dashboard "Needs attention" |

Always finish with `./scripts/simulate_failure.sh restore`.

## Producing the results table
```bash
cd /opt/autohealops && sudo -u nagios venv/bin/python -m incident_engine.report --db /var/lib/autohealops/incidents.db | tee ~/report.md
```
Copy the output into `docs/results/<date>.md`, and note how many repetitions of each scenario it covers. Report detection delay and recovery time as measured, together with their sample sizes.

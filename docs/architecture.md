# Architecture

## Nodes
| Node | Hostname | Runs |
|---|---|---|
| Monitor | `autoheal-monitor` | Nagios 4 + Apache UI, Puppet Server, Ansible controller, event handler, **incident engine + dashboard (127.0.0.1:8000)** |
| Workload | `autoheal-workload` | nginx demo app, Puppet agent, NRPE agent |

Local lab: 192.168.56.10 / .11. AWS: one VPC, one public subnet.

## Network rules (AWS)
| Port | Monitor SG | Workload SG |
|---|---|---|
| 22 SSH | `admin_cidr` | monitor SG only |
| 80 HTTP | `admin_cidr` (Nagios UI) | `http_cidr` (app); monitor SG (health checks) |
| 8140 Puppet | workload SG | – |
| 5666 NRPE | – | monitor SG |
| ICMP | – | monitor SG |
| 8000 engine/dashboard | **not opened**: binds 127.0.0.1, reached by SSH tunnel | – |

## Event flow
1. Nagios checks every minute; a failure becomes HARD after 3 failures.
2. `autoheal_handler.sh` validates the five/seven arguments, applies the host and service allowlists, and POSTs a JSON event to the engine (bearer token read from a root:nagios 0640 file, passed to curl via a file descriptor so it is not visible in `ps`). If the engine is unreachable and `AUTOHEAL_FALLBACK=1`, the handler applies its own local policy so a dead engine never leaves a failure unattended.
3. The engine (`incident_engine/engine.py`) decides under a lock:
   * not an allowlisted host/service, or not HARD/actionable → ignored
   * incident already open for host+group → **duplicate suppressed**
   * 3 automatic recoveries within the flap window → **escalate as flapping**
   * policy needs approval → **awaiting approval**
   * otherwise a worker starts.
4. The worker checks the service first (**false alarm** if it is healthy), then loops up to `max_attempts`: run the allowlisted playbook (one at a time per host), verify with the engine's own HTTP checks (2 consecutive passes), and either mark **recovered** or classify the cause. A `config_error` stops immediately (a restart cannot fix it); other failures wait out the cooldown and retry. Exhausted → **escalated** + notification.
5. Everything is stored in SQLite: incidents, attempts, audit trail, service states and periodic health samples.
6. The dashboard polls the read API every 4 s.

## Incident states
`detected → remediating ⇄ verifying → recovered` · `→ escalated → resolved_manually` (a person fixes it; closes only when HTTP is really healthy) · `diagnosed → resolved` (disk) · `false_alarm` · `awaiting_approval → rejected`.

## Ownership of resources (no tool fights)
| Resource | Owner |
|---|---|
| nginx package, `nginx.conf` (validated with `nginx -t` before install), docroot, NRPE config | Puppet |
| nginx boot-time enablement | Puppet |
| Restarting a *crashed* nginx | Ansible `recover_nginx.yml`, triggered by the engine |
| Detecting failure | Nagios |
| Deciding whether to act, verifying, recording | incident engine |

## API (all on 127.0.0.1:8000)
| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /api/events` | bearer token | monitoring events from the handler |
| `GET /api/incidents`, `/api/incidents/{id}`, `/api/metrics`, `/api/services`, `/api/availability`, `/api/audit`, `/api/config`, `GET /` | Basic | dashboard data |
| `POST /api/incidents/{id}/approve\|reject` | Basic + `X-Requested-With` header, or bearer | operator actions |
| `POST /api/test/inject`, `/api/test/injections` | same; only when `ENGINE_TEST_MODE=1` | controlled failure testing |
| `GET /healthz` | none | liveness |

## Metrics (all computed from recorded data; null when there is none)
Recovery success rate · MTTR from detection and from fault · detection delay · failed attempts · escalations · duplicates suppressed · false alarms · HTTP availability (periodic engine health samples). Definitions are returned by `/api/metrics` and printed by `incident_engine/report.py`. `MTTR from fault` uses the injection time for test incidents and otherwise the first failed Nagios check, so it under-counts true outage time; this is stated in the definitions.

## Extension points
* PostgreSQL: `store.py` is plain SQL behind one class.
* AI-assisted classification: `Engine._classify` returns a cause label from output text. A model may be added there to *classify only*; remediation always stays governed by `policies.py`.

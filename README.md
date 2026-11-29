# AutoHealOps — Self-Healing Cloud Infrastructure

**Detect a failure → identify the problem → execute a safe recovery action → verify recovery → record the incident.**

AutoHealOps watches a web workload, and when nginx fails it runs an approved Ansible recovery, checks for itself that the site really responds again, and records the whole incident. If recovery keeps failing, or can't help (for example a broken config), it stops and escalates to a human instead of retrying forever.

All six phases are implemented:

| Phase | What you get |
|---|---|
| 1 Infrastructure | Terraform (VPC, 2 EC2 nodes, locked-down security groups) and a Vagrant local lab |
| 2 Configuration | Puppet modules (nginx, NRPE agent); Ansible playbooks `recover_nginx`, `diagnose_disk`, `verify_recovery`, `inject_fault` |
| 3 Monitoring | Nagios hosts/services/commands, NRPE checks, a narrowly-scoped event handler with a local fallback policy |
| 4 Self-healing engine | Python/FastAPI incident engine: state machine, policy allowlist, dedupe, cooldown, retry limits, flapping guard, independent verification, escalation, SQLite store |
| 5 Dashboard | Live web UI: health, active incidents, timelines, audit trail, reliability metrics, approvals, test panel. Basic auth + CSRF guard |
| 6 Testing & delivery | 65 pytest tests, 34 handler tests, CI workflow, results report tool, local simulation demo |

## Who does what

| Tool | Responsibility |
|---|---|
| Terraform / Vagrant | Create the environment |
| Puppet | Desired state: packages, nginx config, NRPE config, service *enablement* |
| Nagios | Detect failures (HTTP health, nginx process, disk, load) |
| Event handler | Forward validated events to the engine (falls back to a local policy if the engine is down) |
| **Python incident engine** | Decide, coordinate, verify, record, escalate |
| Ansible | Perform the approved recovery (restart nginx) or read-only diagnostics |
| Dashboard | Show health, incidents, audit trail and measured metrics |

Puppet deliberately does **not** force nginx to be running, so it never fights Ansible over a crashed service.

```
 workload node (nginx, NRPE, puppet agent)
        ▲  HTTP /health, NRPE         ▲ SSH (ansible-playbook, allowlisted only)
        │                             │
 monitor node:
   Nagios ──event──▶ handler ──POST──▶ incident engine ──▶ SQLite (incidents, attempts, audit, samples)
                                          │      ▲                     │
                                          │      └── HTTP verification  └──▶ dashboard (localhost :8000)
                                          └──▶ ansible-playbook recover_nginx.yml
```

---

# Run it on your own computer

There are two ways. **Start with Option A** — it needs only Python and shows the whole system working in about a minute. Option B builds the real two-VM lab.

## Option A — Local simulation demo (no VMs, no cloud, recommended first)

The real engine, API and dashboard run against a **simulated** workload node. The dashboard shows a "SIMULATION MODE" banner so simulated numbers are never mistaken for real measurements.

**You need:** Python 3.10 or newer, and a browser.

**macOS / Linux / WSL / Git Bash**
```bash
unzip autohealops.zip
cd autohealops
./scripts/run_local_demo.sh
```

**Windows (PowerShell)**
```powershell
Expand-Archive autohealops.zip .
cd autohealops
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m incident_engine.demo
```

Then open **http://127.0.0.1:8000** and log in with **admin / demo1234**.

The demo runs six scenarios automatically (about 2 minutes) and narrates them in the terminal:

1. nginx crashes → detected → recovered and verified
2. first recovery attempt fails → cooldown → retry succeeds
3. broken nginx config → the engine refuses to blindly restart → escalates → closes when "a person" fixes it
4. disk pressure → read-only diagnostics, nothing deleted
5. an alert while the site is healthy → false alarm, no action
6. five duplicate alerts → one recovery

Afterwards the dashboard stays up. Use the **Controlled failure testing** panel to inject more faults (stop nginx, break config, fill disk, restore) and watch each one flow through the system. Stop with Ctrl-C.

Options: `--no-script` (dashboard only), `--port 9000`, `--password something`.

### Run the tests
```bash
pip install -r requirements-dev.txt
python -m pytest tests -q          # 65 engine/API/security tests
bash tests/test_event_handler.sh   # 34 Nagios event-handler tests (needs bash)
```

## Option B — Full local lab with VirtualBox (real Puppet, Nagios, Ansible, nginx)

**You need:** VirtualBox, Vagrant, `ssh` and `rsync`, ~4.5 GB free RAM, ~6 GB disk, and an SSH key (`ssh-keygen -t ed25519`). Run it from Linux, macOS (Intel) or Windows with WSL2/Git Bash. Apple-silicon Macs can't run the VirtualBox x86 box; use AWS instead.

```bash
cd autohealops
vagrant up                                                 # monitor 192.168.56.10, workload 192.168.56.11
MODE=local SSH_KEY=~/.ssh/id_ed25519 ./scripts/deploy.sh   # first run ≈ 10–15 min
```
(Different key name: `SSH_PUBKEY_FILE=~/.ssh/mykey.pub vagrant up`, then `SSH_KEY=~/.ssh/mykey`.)

When it finishes:

| What | Where |
|---|---|
| Demo web app | http://192.168.56.11/ |
| Nagios | http://192.168.56.10/nagios4/ — user `nagiosadmin`; password: `ssh ubuntu@192.168.56.10 sudo cat /root/.autohealops_nagios_password` |
| **AutoHealOps dashboard** | The engine listens on the monitor's localhost only. Open a tunnel: `ssh -i ~/.ssh/id_ed25519 -L 8000:127.0.0.1:8000 ubuntu@192.168.56.10`, then browse **http://localhost:8000**. Login `admin`; password: `ssh ubuntu@192.168.56.10 sudo cat /root/.autohealops_dashboard_password` |

### Real failure demos (run on the monitor VM)
```bash
ssh ubuntu@192.168.56.10
cd autohealops
tail -f /var/log/autohealops/handler.log     # second terminal, optional

./scripts/simulate_failure.sh nginx_stop     # expect auto-recovery in ~3–4 min
./scripts/simulate_failure.sh nginx_break    # expect NO restart, then escalation
./scripts/simulate_failure.sh disk_fill 6000 # diagnostics only (size relative to your free space)
./scripts/simulate_failure.sh restore        # undo everything
```
Detection takes ~3 minutes because Nagios requires 3 consecutive failed checks before a state is HARD — that filters out transient blips. Lower `check_interval`/`retry_interval` in `nagios/services.cfg` for faster demos. You can also trigger the same faults from the dashboard's test panel (enabled by default; disable with `TEST_MODE=0` when deploying).

Tear down: `vagrant destroy -f`.

## Option C — AWS
Needs an AWS account with CLI credentials, Terraform ≥ 1.5, an SSH key, `rsync`.
```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars   # set admin_cidr (your IP/32) and public_key
terraform init && terraform apply
cd ..
SSH_KEY=~/.ssh/id_ed25519 ADMIN_EMAIL=you@example.com ./scripts/deploy.sh
```
Then use the tunnel and demos exactly as in Option B (use the monitor's public IP). A `t3.medium` + `t3.micro` cost a few US cents per hour — **run `terraform destroy` when finished.** SSH and the Nagios UI are limited to `admin_cidr`; workload SSH, NRPE and Puppet are only reachable from the monitor; the dashboard/API never leaves localhost.

---

# Measure and report real results

Everything on the dashboard's reliability panel is computed from recorded data (and shows "–" when there is none): recovery success rate, MTTR (detected → verified, and fault → verified), detection delay, failed attempts, escalations, suppressed duplicates, false alarms and HTTP availability, each with its sample size. Test and simulated incidents are labelled and can be excluded with the toggle.

To put real numbers in your write-up, run each scenario several times on the VM lab, then on the monitor:
```bash
cd /opt/autohealops && sudo -u nagios venv/bin/python -m incident_engine.report --db /var/lib/autohealops/incidents.db --real-only
```
(use no `--real-only` to include incidents you caused with the test tools, which is what a controlled test run produces.) Paste the Markdown into `docs/results/`. Do **not** report the Option A demo numbers as performance: they are simulated.

# Safety model

* Events are only **lookup keys**: service name → one fixed playbook (`incident_engine/policies.py`). Nothing from an event is executed or interpolated.
* Inputs are validated (`^[A-Za-z0-9 ._-]{1,80}$`); the executor builds an argv list (no shell), allows only allowlisted playbooks/hosts/extra-vars, and kills runs that exceed the timeout.
* One open incident per host+group: duplicate alerts are suppressed. Cooldown between attempts; max 3 attempts; flapping guard (3 automatic recoveries/hour → escalate).
* An invalid nginx config is never "fixed" by restarting; the incident escalates immediately.
* "Recovered" requires the engine's own HTTP checks to pass (2 consecutive), not just Ansible's exit code.
* Disk pressure is diagnostics only. Nothing is deleted automatically and nothing reboots.
* The event endpoint needs a bearer token; the dashboard needs Basic auth; operator actions also need a CSRF header. API docs endpoints are disabled. The service binds to 127.0.0.1.
* The dashboard renders all text with `textContent`, because monitoring output is untrusted.

# Repository layout
```
terraform/            network module, security groups, EC2, generated Ansible inventory
puppet/               site.pp, hiera, modules: nginx, monitoring_agent
ansible/              playbooks: recover_nginx, diagnose_disk, verify_recovery, inject_fault
nagios/               hosts, services, commands, contacts, event_handlers/{autoheal_handler,notify}.sh
incident_engine/      config, policies, models, store, engine, executor, health, metrics, main (API), simulation, demo, report
dashboard/            index.html, app.js, style.css (no external requests)
scripts/              deploy.sh, setup_*.sh, install_nagios_config.sh, install_engine.sh, simulate_failure.sh, run_local_demo.sh
tests/                pytest suite + test_event_handler.sh
docs/                 architecture.md, recovery-workflows.md, demo-scenarios.md, results/
Vagrantfile           local two-VM lab
.github/workflows/    CI (lint, ansible syntax, tests, terraform fmt/validate)
```

# Tuning
Monitor VM: `/etc/autohealops/engine.env` (cooldown, attempts, flapping, test mode) → `sudo systemctl restart autohealops-engine`. Check thresholds: `nagios/services.cfg` and the `monitoring_agent` Puppet parameters. Approval gates: set `ENGINE_MANUAL_APPROVAL_GROUPS=nginx` to require a click on "Approve recovery" before any playbook runs.

# Troubleshooting
| Symptom | Check |
|---|---|
| Option A: `python3` not found / too old | Install Python 3.10+; on Windows use `py` |
| Option A: port in use | `./scripts/run_local_demo.sh --port 9000` |
| `deploy.sh` stalls at bootstrap | `ssh ubuntu@<monitor> cat /var/log/cloud-init-output.log` (AWS) |
| Puppet agent can't get a cert | On monitor: `sudo /opt/puppetlabs/bin/puppetserver ca list --all`; Puppet Server needs ~2 GB RAM |
| Nagios config invalid | `sudo nagios4 -v /etc/nagios4/nagios.cfg` (installer rolls back automatically) |
| `UNKNOWN: NRPE … socket timeout` | On workload: `systemctl status nagios-nrpe-server`; `allowed_hosts` in `/etc/nagios/nrpe.d/autohealops.cfg` |
| Dashboard won't load through the tunnel | `systemctl status autohealops-engine`; `journalctl -u autohealops-engine -n 50` |
| Handler log shows `engine_unreachable` / `fallback_local` | Engine is down: events are handled by the local policy until it's back |
| Reset handler retry counters (local-policy mode) | `sudo sh -c 'rm -f /var/lib/autohealops/*.last /var/lib/autohealops/*.attempts /var/lib/autohealops/*.escalated'` |
| Ansible can't SSH to workload | `ssh -i ~/.ssh/autohealops_ansible ubuntu@<workload>` from the monitor |

# What was and wasn't verified
**Verified in development:** 65 pytest tests (engine logic, API security, executor allowlisting, metrics) and 34 event-handler tests all pass; `shellcheck`, `yamllint` and `ansible-playbook --syntax-check` pass on everything; the Option A demo was run end to end through the real HTTP path and the dashboard was loaded in a real browser with no console errors.
**Not run end to end** against real VirtualBox/AWS, Puppet Server or Nagios 4, and `terraform validate` could not be run (provider registry unreachable from the build environment; formatting and HCL parsing pass). Expect small environment-specific fixes on first deploy (package names, Nagios paths); the troubleshooting table lists where to look. No performance figures are claimed anywhere: measure your own.

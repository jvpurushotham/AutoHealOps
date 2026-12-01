#!/usr/bin/env bash
# Run on YOUR machine after `terraform apply`.
# Syncs this repo to the monitor node, then configures monitor -> workload -> Nagios.
#
#   SSH_KEY=~/.ssh/id_ed25519 ./scripts/deploy.sh
#
# Safe to re-run: every step is idempotent.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
REMOTE_DIR="/home/ubuntu/autohealops"

[[ -f "$SSH_KEY" ]] || { echo "SSH key not found: $SSH_KEY (set SSH_KEY=...)" >&2; exit 1; }

tf_out() { terraform -chdir="$ROOT/terraform" output -raw "$1"; }

if [[ "${MODE:-aws}" == "local" ]]; then
  # Vagrant lab (see Vagrantfile): fixed host-only addresses.
  MON_PUB="192.168.56.10"; MON_PRIV="192.168.56.10"; WL_PRIV="192.168.56.11"
  NAGIOS_URL="http://${MON_PUB}/nagios4/"; APP_URL="http://${WL_PRIV}/"
  ADMIN_CIDR="192.168.56.0/24"
  # Terraform normally generates the inventory; write the equivalent here.
  cat > "$ROOT/ansible/inventory/hosts.ini" <<EOF
[monitor]
autoheal-monitor ansible_host=${MON_PRIV} ansible_connection=local

[workload]
autoheal-workload ansible_host=${WL_PRIV}

[all:vars]
ansible_user=ubuntu
ansible_python_interpreter=/usr/bin/python3
EOF
else
  MON_PUB="$(tf_out monitor_public_ip)"
  MON_PRIV="$(tf_out monitor_private_ip)"
  WL_PRIV="$(tf_out workload_private_ip)"
  NAGIOS_URL="$(tf_out nagios_url)"; APP_URL="$(tf_out workload_url)"
  ADMIN_CIDR="$(tf_out admin_cidr)"
fi

SSH_OPTS=(-i "$SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)
mon()  { ssh "${SSH_OPTS[@]}" "ubuntu@${MON_PUB}" "$@"; }
# Workload SSH is only open from the monitor, so hop through it.
wl()   { ssh "${SSH_OPTS[@]}" -o "ProxyCommand=ssh ${SSH_OPTS[*]} -W %h:%p ubuntu@${MON_PUB}" "ubuntu@${WL_PRIV}" "$@"; }

step() { printf '\n==> %s\n' "$*"; }

step "Waiting for cloud-init bootstrap on both nodes"
for _ in $(seq 1 40); do
  # The bootstrap directory is root-owned on some images, so check the marker
  # through sudo rather than relying on the SSH user's directory permissions.
  if mon 'sudo test -f /var/lib/autohealops/bootstrap.done' 2>/dev/null \
     && wl 'sudo test -f /var/lib/autohealops/bootstrap.done' 2>/dev/null; then
    break
  fi
  sleep 10
done
mon 'sudo test -f /var/lib/autohealops/bootstrap.done'
wl  'sudo test -f /var/lib/autohealops/bootstrap.done'

step "Syncing repository to the monitor node"
rsync -az --delete \
  --exclude '.git' --exclude '.terraform' --exclude '*.tfstate*' --exclude 'terraform.tfvars' \
  -e "ssh ${SSH_OPTS[*]}" "$ROOT/" "ubuntu@${MON_PUB}:${REMOTE_DIR}/"

step "Configuring the monitor node (Puppet Server, Ansible, Nagios packages)"
mon "sudo MONITOR_IP='${MON_PRIV}' REPO_DIR='${REMOTE_DIR}' bash ${REMOTE_DIR}/scripts/setup_monitor.sh"

step "Authorising the monitor's Ansible key on the workload node"
ANSIBLE_PUBKEY="$(mon 'cat ~/.ssh/autohealops_ansible.pub')"

step "Configuring the workload node (Puppet agent -> nginx + NRPE)"
wl "sudo bash -s -- '${ANSIBLE_PUBKEY}'" < "$ROOT/scripts/setup_workload.sh"

step "Installing Nagios configuration and the event handler"
mon "sudo WORKLOAD_IP='${WL_PRIV}' MONITOR_IP='${MON_PRIV}' ADMIN_CIDR='${ADMIN_CIDR}' REPO_DIR='${REMOTE_DIR}' \
     ADMIN_EMAIL='${ADMIN_EMAIL:-root@localhost}' bash ${REMOTE_DIR}/scripts/install_nagios_config.sh"

step "Installing the incident engine and dashboard (Python service on the monitor, localhost only)"
mon "sudo WORKLOAD_IP='${WL_PRIV}' REPO_DIR='${REMOTE_DIR}' TEST_MODE='${TEST_MODE:-1}' ADMIN_EMAIL='${ADMIN_EMAIL:-}' \
     bash ${REMOTE_DIR}/scripts/install_engine.sh"

step "Smoke test: Ansible reachability and HTTP health from the monitor"
mon "cd ${REMOTE_DIR}/ansible && ansible workload -m ansible.builtin.ping && \
     ansible-playbook playbooks/verify_recovery.yml"

cat <<EOF

Done.
  Nagios UI  : ${NAGIOS_URL}   (user: nagiosadmin)
               password: ssh ubuntu@${MON_PUB} sudo cat /root/.autohealops_nagios_password
  Demo app   : ${APP_URL}
  Dashboard  : the engine listens on the monitor's localhost only. Open a tunnel, then browse http://localhost:8000
                 ssh -i ${SSH_KEY} -L 8000:127.0.0.1:8000 ubuntu@${MON_PUB}
               login: admin
               password: ssh ubuntu@${MON_PUB} sudo cat /root/.autohealops_dashboard_password
  Try it     : ssh ubuntu@${MON_PUB} 'cd autohealops && ./scripts/simulate_failure.sh nginx_stop'
               (or use the "Controlled failure testing" panel in the dashboard)
EOF

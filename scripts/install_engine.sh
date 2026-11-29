#!/usr/bin/env bash
# Run as root ON THE MONITOR NODE, AFTER install_nagios_config.sh (deploy.sh does this for you).
# Installs the Python incident engine + dashboard as a systemd service on 127.0.0.1:8000.
set -euo pipefail

REPO_DIR="${REPO_DIR:-/home/ubuntu/autohealops}"
WORKLOAD_IP="${WORKLOAD_IP:?WORKLOAD_IP is required}"
TEST_MODE="${TEST_MODE:-1}"                 # 1 = enable the controlled-failure-testing API/panel
ADMIN_EMAIL="${ADMIN_EMAIL:-}"
RUNTIME_DIR=/opt/autohealops
ENV_FILE=/etc/autohealops/engine.env
TOKEN_FILE=/etc/autohealops/event_token
PASS_FILE=/root/.autohealops_dashboard_password

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ "$WORKLOAD_IP" =~ ^[0-9.]+$ ]] || { echo "invalid WORKLOAD_IP" >&2; exit 1; }
[[ "$TEST_MODE" =~ ^[01]$ ]] || { echo "TEST_MODE must be 0 or 1" >&2; exit 1; }
[[ -f /etc/autohealops/ansible_key ]] || { echo "run install_nagios_config.sh first" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
echo "--> Python runtime"
apt-get install -y python3-venv python3-pip rsync >/dev/null

echo "--> Engine code and dashboard"
install -d -m 0755 "$RUNTIME_DIR"
rsync -a --delete "$REPO_DIR/incident_engine/" "$RUNTIME_DIR/incident_engine/"
rsync -a --delete "$REPO_DIR/dashboard/"       "$RUNTIME_DIR/dashboard/"
install -m 0644 "$REPO_DIR/requirements.txt" "$RUNTIME_DIR/requirements.txt"
rsync -a --delete "$REPO_DIR/ansible/" "$RUNTIME_DIR/ansible/"      # picks up inject_fault.yml etc.
chown -R root:root "$RUNTIME_DIR"

echo "--> Virtualenv and dependencies"
[[ -d "$RUNTIME_DIR/venv" ]] || python3 -m venv "$RUNTIME_DIR/venv"
"$RUNTIME_DIR/venv/bin/pip" install --quiet --upgrade pip
"$RUNTIME_DIR/venv/bin/pip" install --quiet -r "$RUNTIME_DIR/requirements.txt"

echo "--> Secrets (kept across re-runs)"
if [[ ! -s $TOKEN_FILE ]]; then
  ( umask 077; head -c 32 /dev/urandom | base64 | tr -d '/+=\n' | cut -c1-40 > "$TOKEN_FILE" )
fi
chown root:nagios "$TOKEN_FILE"; chmod 0640 "$TOKEN_FILE"     # the Nagios handler (user nagios) reads it
if [[ ! -s $PASS_FILE ]]; then
  ( umask 077; head -c 18 /dev/urandom | base64 | tr -d '/+=\n' | cut -c1-16 > "$PASS_FILE" )
fi

cat > "$ENV_FILE" <<EOT
ENGINE_EXECUTOR=ansible
ENGINE_DB_PATH=/var/lib/autohealops/incidents.db
ENGINE_STATE_DIR=/var/lib/autohealops
ENGINE_NOTIFY_LOG=/var/log/autohealops/notifications.log
ENGINE_ANSIBLE_DIR=${RUNTIME_DIR}/ansible
ENGINE_SSH_KEY=/etc/autohealops/ansible_key
ENGINE_DASHBOARD_DIR=${RUNTIME_DIR}/dashboard
ENGINE_HOSTS=autoheal-workload=${WORKLOAD_IP}
ENGINE_EVENT_TOKEN=$(cat "$TOKEN_FILE")
ENGINE_DASHBOARD_USER=admin
ENGINE_DASHBOARD_PASSWORD=$(cat "$PASS_FILE")
ENGINE_TEST_MODE=${TEST_MODE}
ENGINE_ADMIN_EMAIL=${ADMIN_EMAIL}
# Policy knobs (defaults shown): cooldown between attempts, attempts per incident, flapping guard
ENGINE_COOLDOWN_SECONDS=300
ENGINE_MAX_ATTEMPTS=3
ENGINE_FLAP_MAX_RECOVERIES=3
ENGINE_FLAP_WINDOW_SECONDS=3600
EOT
chown root:nagios "$ENV_FILE"; chmod 0640 "$ENV_FILE"

echo "--> systemd service"
install -m 0644 "$REPO_DIR/incident_engine/autohealops-engine.service" /etc/systemd/system/autohealops-engine.service
systemctl daemon-reload
systemctl enable autohealops-engine >/dev/null
systemctl restart autohealops-engine

for _ in $(seq 1 30); do
  curl -fsS -m 2 http://127.0.0.1:8000/healthz >/dev/null 2>&1 && { echo "Engine is up (127.0.0.1:8000)."; exit 0; }
  sleep 1
done
echo "Engine did not become healthy; see: journalctl -u autohealops-engine -n 50" >&2
exit 1

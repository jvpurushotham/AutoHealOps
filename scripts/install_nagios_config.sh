#!/usr/bin/env bash
# Run as root ON THE MONITOR NODE (deploy.sh does this for you).
# Installs the AutoHealOps Nagios objects, the event handler and its runtime
# dependencies (Ansible tree + SSH key readable only by the nagios user).
# The Nagios config is verified BEFORE reloading; on error the change is rolled back.
set -euo pipefail

REPO_DIR="${REPO_DIR:-/home/ubuntu/autohealops}"
WORKLOAD_IP="${WORKLOAD_IP:?WORKLOAD_IP is required}"
ADMIN_EMAIL="${ADMIN_EMAIL:-root@localhost}"
ADMIN_CIDR="${ADMIN_CIDR:-192.168.56.0/24}"

NAGIOS_CFG=/etc/nagios4/nagios.cfg
CONF_DST=/etc/nagios4/conf.d/autohealops
HANDLER_DST=/usr/lib/nagios/eventhandlers/autoheal
RUNTIME_DIR=/opt/autohealops
KEY_SRC=/home/ubuntu/.ssh/autohealops_ansible

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -f "$KEY_SRC" ]] || { echo "Ansible key $KEY_SRC missing - run setup_monitor.sh first" >&2; exit 1; }
# Reject anything that could break out of the sed replacement or a config line.
[[ "$WORKLOAD_IP" =~ ^[0-9.]+$ ]] || { echo "invalid WORKLOAD_IP" >&2; exit 1; }
[[ "$ADMIN_EMAIL" =~ ^[A-Za-z0-9._%+@-]+$ ]] || { echo "invalid ADMIN_EMAIL" >&2; exit 1; }
[[ "$ADMIN_CIDR" =~ ^[0-9./]+$ ]] || { echo "invalid ADMIN_CIDR" >&2; exit 1; }

echo "--> Event handler scripts"
install -d -m 0755 "$HANDLER_DST"
install -m 0755 -o root -g root "$REPO_DIR/nagios/event_handlers/autoheal_handler.sh" "$HANDLER_DST/"
install -m 0755 -o root -g root "$REPO_DIR/nagios/event_handlers/notify.sh"          "$HANDLER_DST/"

echo "--> Runtime directories, Ansible tree and key (nagios user only)"
install -d -m 0750 -o nagios -g nagios /var/lib/autohealops
install -d -m 0755 -o nagios -g nagios /var/log/autohealops   # logs are world-readable so admins can tail them
install -d -m 0755 /etc/autohealops "$RUNTIME_DIR"
rsync -a --delete "$REPO_DIR/ansible/" "$RUNTIME_DIR/ansible/"
chown -R root:root "$RUNTIME_DIR"
install -m 0400 -o nagios -g nagios "$KEY_SRC" /etc/autohealops/ansible_key

cat > /etc/autohealops/handler.env <<EOF
# Read by autoheal_handler.sh and notify.sh. Edit to tune policy.
AUTOHEAL_ALLOWED_HOSTS="autoheal-workload"
# Forward events to the Python incident engine (scripts/install_engine.sh). If it is down the
# handler falls back to its own local policy, so failures are never left unattended.
AUTOHEAL_MODE=engine
AUTOHEAL_ENGINE_URL=http://127.0.0.1:8000
AUTOHEAL_FALLBACK=1
AUTOHEAL_COOLDOWN_SECONDS=300
AUTOHEAL_MAX_ATTEMPTS=3
AUTOHEAL_ATTEMPT_WINDOW_SECONDS=3600
AUTOHEAL_PLAYBOOK_TIMEOUT=300
AUTOHEAL_ADMIN_EMAIL="${ADMIN_EMAIL}"
EOF
chmod 0644 /etc/autohealops/handler.env

echo "--> Nagios objects"
BACKUP=""
if [[ -d "$CONF_DST" ]]; then
  BACKUP="$(mktemp -d)"; cp -a "$CONF_DST/." "$BACKUP/"
fi
install -d -m 0755 "$CONF_DST"
for f in commands contacts hosts services; do
  sed -e "s/__WORKLOAD_IP__/${WORKLOAD_IP}/g" \
      -e "s/__ADMIN_EMAIL__/${ADMIN_EMAIL}/g" \
      "$REPO_DIR/nagios/$f.cfg" > "$CONF_DST/$f.cfg"
  chmod 0644 "$CONF_DST/$f.cfg"
done

# Event handlers are enabled by default in nagios4, but make it explicit.
grep -q '^enable_event_handlers=1' "$NAGIOS_CFG" || sed -i 's/^enable_event_handlers=.*/enable_event_handlers=1/' "$NAGIOS_CFG"

echo "--> Verifying Nagios configuration"
if ! nagios4 -v "$NAGIOS_CFG"; then
  echo "Nagios configuration is INVALID - rolling back" >&2
  rm -rf "$CONF_DST"
  if [[ -n "$BACKUP" ]]; then install -d "$CONF_DST"; cp -a "$BACKUP/." "$CONF_DST/"; fi
  exit 1
fi
[[ -n "$BACKUP" ]] && rm -rf "$BACKUP"

echo "--> Web UI login (user: nagiosadmin)"
PASS_FILE=/root/.autohealops_nagios_password
if [[ ! -f $PASS_FILE ]]; then
  ( umask 077; head -c 18 /dev/urandom | base64 | tr -d '/+=' | cut -c1-16 > "$PASS_FILE" )
fi
PASS="$(cat "$PASS_FILE")"
# Debian's nagios4 uses Apache *digest* auth, realm "Nagios4": HA1 = md5(user:realm:password)
HA1="$(printf 'nagiosadmin:Nagios4:%s' "$PASS" | md5sum | cut -d' ' -f1)"
printf 'nagiosadmin:Nagios4:%s\n' "$HA1" > /etc/nagios4/htdigest.users
chown root:www-data /etc/nagios4/htdigest.users
chmod 0640 /etc/nagios4/htdigest.users

echo "--> Starting services"
a2enmod auth_digest authz_core >/dev/null 2>&1 || true
# Nagios Hosts/Services pages are CGI executables; without this module Apache
# serves the ELF files as downloads instead of running them.
a2enmod cgi >/dev/null
# Debian restricts the Nagios UI to private networks by default. Add the
# same administrator CIDR used by the AWS security group, preserving local access.
APACHE_NAGIOS_CFG=/etc/apache2/conf-available/nagios4-cgi.conf
if [[ -f "$APACHE_NAGIOS_CFG" ]]; then
  sed -i -E "s|^[[:space:]]*Require ip.*$|    Require ip ::1/128 fc00::/7 fe80::/10 10.0.0.0/8 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 ${ADMIN_CIDR}|" "$APACHE_NAGIOS_CFG"
  apache2ctl configtest
fi
systemctl enable --now apache2 nagios4
systemctl restart apache2
systemctl reload nagios4 || systemctl restart nagios4

echo "Nagios configured. Checks and the event handler are active."

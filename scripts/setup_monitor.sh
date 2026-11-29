#!/usr/bin/env bash
# Run as root ON THE MONITOR NODE (deploy.sh does this for you).
# Installs Puppet Server, Ansible and the Nagios/NRPE packages, publishes the
# Puppet code, and creates the SSH key Ansible uses to reach the workload.
set -euo pipefail

REPO_DIR="${REPO_DIR:-/home/ubuntu/autohealops}"
MONITOR_IP="${MONITOR_IP:-$(hostname -I | awk '{print $1}')}"
PUPPET_RELEASE_URL="${PUPPET_RELEASE_URL:-https://apt.puppet.com/puppet8-release-jammy.deb}"
WORKLOAD_HOSTNAME="${WORKLOAD_HOSTNAME:-autoheal-workload}"
PUPPET_BIN=/opt/puppetlabs/bin/puppet
ENV_DIR=/etc/puppetlabs/code/environments/production

export DEBIAN_FRONTEND=noninteractive

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -d "$REPO_DIR/puppet" ]] || { echo "repo not found at $REPO_DIR" >&2; exit 1; }

echo "--> Installing Ansible, Nagios and NRPE plugin packages"
apt-get update -y
apt-get install -y ansible nagios4 nagios-nrpe-plugin monitoring-plugins-basic
# Notifications are always logged locally by notify.sh and only emailed if a
# working `mail` command exists (install mailutils + an MTA yourself if wanted).

if ! dpkg -s puppetserver >/dev/null 2>&1; then
  echo "--> Installing Puppet Server"
  wget -qO /tmp/puppet-release.deb "$PUPPET_RELEASE_URL"
  dpkg -i /tmp/puppet-release.deb
  apt-get update -y
  apt-get install -y puppetserver
  rm -f /tmp/puppet-release.deb

  # Size the JVM for a 4 GB instance; adjust for smaller types.
  sed -i 's/^JAVA_ARGS=.*/JAVA_ARGS="-Xms512m -Xmx1024m -Djruby.logger.class=com.puppetlabs.jruby_utils.jruby.Slf4jLogger"/' \
    /etc/default/puppetserver

  # Must be set BEFORE the CA is generated on first start.
  "$PUPPET_BIN" config set certname autoheal-monitor --section main
  "$PUPPET_BIN" config set dns_alt_names "puppet,autoheal-monitor" --section server
fi

echo "--> Autosign policy: only the known workload hostname (private network, SG-restricted)"
echo "$WORKLOAD_HOSTNAME" > /etc/puppetlabs/puppet/autosign.conf

echo "--> Publishing Puppet code to the production environment"
install -d "$ENV_DIR" "$ENV_DIR/manifests" "$ENV_DIR/modules" "$ENV_DIR/data"
rsync -a --delete "$REPO_DIR/puppet/modules/"   "$ENV_DIR/modules/"
rsync -a --delete "$REPO_DIR/puppet/manifests/" "$ENV_DIR/manifests/"
install -m 0644 "$REPO_DIR/puppet/hiera.yaml" "$ENV_DIR/hiera.yaml"
sed "s/__MONITOR_IP__/${MONITOR_IP}/g" "$REPO_DIR/puppet/data/common.yaml" > "$ENV_DIR/data/common.yaml"

systemctl enable --now puppetserver
systemctl restart puppetserver

echo "--> Waiting for Puppet Server on port 8140 (first start can take a few minutes)"
for _ in $(seq 1 60); do
  if (exec 3<>/dev/tcp/127.0.0.1/8140) 2>/dev/null; then break; fi
  sleep 5
done
(exec 3<>/dev/tcp/127.0.0.1/8140) 2>/dev/null || { echo "Puppet Server did not start; see journalctl -u puppetserver" >&2; exit 1; }

echo "--> Ansible SSH key for the 'ubuntu' user (used to reach the workload)"
if [[ ! -f /home/ubuntu/.ssh/autohealops_ansible ]]; then
  sudo -u ubuntu install -d -m 0700 /home/ubuntu/.ssh
  sudo -u ubuntu ssh-keygen -q -t ed25519 -N "" -C autohealops-ansible -f /home/ubuntu/.ssh/autohealops_ansible
fi

chown -R ubuntu:ubuntu "$REPO_DIR"
echo "Monitor node ready."

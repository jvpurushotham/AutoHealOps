#!/usr/bin/env bash
# Run as root ON THE WORKLOAD NODE. deploy.sh streams it over SSH:
#   ssh ... "sudo bash -s -- '<ansible public key>'" < scripts/setup_workload.sh
set -euo pipefail

ANSIBLE_PUBKEY="${1:-}"
PUPPET_RELEASE_URL="${PUPPET_RELEASE_URL:-https://apt.puppet.com/puppet8-release-jammy.deb}"
PUPPET_BIN=/opt/puppetlabs/bin/puppet
export DEBIAN_FRONTEND=noninteractive

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }

if [[ -n "$ANSIBLE_PUBKEY" ]]; then
  echo "--> Authorising the monitor's Ansible key for user ubuntu"
  install -d -m 0700 -o ubuntu -g ubuntu /home/ubuntu/.ssh
  touch /home/ubuntu/.ssh/authorized_keys
  grep -qxF "$ANSIBLE_PUBKEY" /home/ubuntu/.ssh/authorized_keys \
    || echo "$ANSIBLE_PUBKEY" >> /home/ubuntu/.ssh/authorized_keys
  chown ubuntu:ubuntu /home/ubuntu/.ssh/authorized_keys
  chmod 0600 /home/ubuntu/.ssh/authorized_keys
fi

if ! dpkg -s puppet-agent >/dev/null 2>&1; then
  echo "--> Installing Puppet agent"
  wget -qO /tmp/puppet-release.deb "$PUPPET_RELEASE_URL"
  dpkg -i /tmp/puppet-release.deb
  apt-get update -y
  apt-get install -y puppet-agent
  rm -f /tmp/puppet-release.deb
fi

"$PUPPET_BIN" config set server puppet --section main
"$PUPPET_BIN" config set certname autoheal-workload --section main

# Run the agent once now. Exit codes with --detailed-exitcodes:
#   0 = no changes, 2 = changes applied (both are success), 4/6 = failures.
echo "--> First Puppet run (requests a certificate, which the server autosigns)"
set +e
"$PUPPET_BIN" agent --test --detailed-exitcodes --waitforcert 30
rc=$?
set -e
if [[ $rc -ne 0 && $rc -ne 2 ]]; then
  echo "Puppet run failed with exit code $rc" >&2
  exit "$rc"
fi

systemctl enable --now puppet
echo "Workload node ready."

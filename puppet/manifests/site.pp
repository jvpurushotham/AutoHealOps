# Node classification for AutoHealOps.
#
# Ownership rule (see docs/architecture.md):
#   Puppet  owns: packages, config files, service ENABLEMENT.
#   Ansible owns: restarting a service that has failed at run time.
# Puppet therefore does not force `ensure => running` on nginx, so the two tools
# never fight over the same resource.

node 'autoheal-workload' {
  include nginx
  include monitoring_agent
}

node default {
  # The monitor node runs Puppet Server but is not itself managed in v1.
}

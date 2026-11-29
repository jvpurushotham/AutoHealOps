# @summary Installs and configures nginx for the AutoHealOps demo application.
#
# Puppet owns the package, the configuration and the service's boot-time
# enablement. It deliberately does NOT set `ensure => running`: restarting a
# crashed service is the job of the Ansible recovery playbook, and having two
# tools react to the same failure would make recovery metrics meaningless.
#
# Config changes still notify the service. Puppet only refreshes a service that
# is currently running, so a stopped nginx stays stopped until Ansible acts.
#
# @param docroot Directory served by nginx.
# @param worker_connections Value for nginx `worker_connections`.
# @param app_name Name shown on the demo page.
class nginx (
  String  $docroot            = '/var/www/autohealops',
  Integer $worker_connections = 1024,
  String  $app_name           = 'AutoHealOps Demo Shop',
) {
  package { 'nginx':
    ensure => installed,
  }

  file { $docroot:
    ensure  => directory,
    owner   => 'root',
    group   => 'root',
    mode    => '0755',
    require => Package['nginx'],
  }

  file { "${docroot}/index.html":
    ensure  => file,
    owner   => 'root',
    group   => 'root',
    mode    => '0644',
    content => epp('nginx/index.html.epp', {
      'app_name' => $app_name,
      'hostname' => $facts['networking']['hostname'],
    }),
  }

  # The whole config is managed and validated with `nginx -t` BEFORE it is
  # installed, so Puppet can never push a config that stops nginx from starting.
  file { '/etc/nginx/nginx.conf':
    ensure       => file,
    owner        => 'root',
    group        => 'root',
    mode         => '0644',
    content      => epp('nginx/nginx.conf.epp', {
      'docroot'            => $docroot,
      'worker_connections' => $worker_connections,
    }),
    validate_cmd => '/usr/sbin/nginx -t -c %',
    require      => [Package['nginx'], File[$docroot]],
    notify       => Service['nginx'],
  }

  service { 'nginx':
    enable  => true,
    require => Package['nginx'],
  }
}

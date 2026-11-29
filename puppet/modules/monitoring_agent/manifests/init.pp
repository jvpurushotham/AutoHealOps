# @summary Installs the NRPE agent and the fixed set of checks Nagios may run.
#
# NRPE is configured WITHOUT command arguments (no dont_blame_nrpe), so the
# monitoring server can only run the commands defined here, with the thresholds
# defined here. That keeps the monitoring channel from becoming a remote shell.
#
# @param allowed_hosts IPs allowed to query NRPE (provided via Hiera).
# @param disk_warn_pct Free-space percentage below which disk_root is WARNING.
# @param disk_crit_pct Free-space percentage below which disk_root is CRITICAL.
# @param load_warn Load average thresholds (1,5,15 min) for WARNING.
# @param load_crit Load average thresholds (1,5,15 min) for CRITICAL.
class monitoring_agent (
  Array[String] $allowed_hosts,
  Integer       $disk_warn_pct = 20,
  Integer       $disk_crit_pct = 10,
  String        $load_warn     = '1.5,1.2,1.0',
  String        $load_crit     = '3.0,2.5,2.0',
) {
  package { ['nagios-nrpe-server', 'monitoring-plugins-basic']:
    ensure => installed,
  }

  file { '/etc/nagios/nrpe.d/autohealops.cfg':
    ensure  => file,
    owner   => 'root',
    group   => 'root',
    mode    => '0644',
    content => epp('monitoring_agent/autohealops.cfg.epp', {
      'allowed_hosts' => join($allowed_hosts, ','),
      'disk_warn_pct' => $disk_warn_pct,
      'disk_crit_pct' => $disk_crit_pct,
      'load_warn'     => $load_warn,
      'load_crit'     => $load_crit,
    }),
    require => Package['nagios-nrpe-server'],
    notify  => Service['nagios-nrpe-server'],
  }

  service { 'nagios-nrpe-server':
    ensure  => running,
    enable  => true,
    require => Package['nagios-nrpe-server'],
  }
}

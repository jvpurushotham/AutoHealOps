#!/usr/bin/env bash
# Controlled failure injection. Run ON THE MONITOR NODE as the ubuntu user.
#
#   ./scripts/simulate_failure.sh nginx_stop      stop nginx            -> expect auto-recovery
#   ./scripts/simulate_failure.sh nginx_break     corrupt nginx config  -> expect NO restart + escalation
#   ./scripts/simulate_failure.sh disk_fill [MB]  create a temp file    -> expect diagnostics only
#   ./scripts/simulate_failure.sh restore         undo everything this script did
#   ./scripts/simulate_failure.sh status          show service and handler state
#
# Only touches files this script created itself, and `restore` removes exactly those.
set -euo pipefail

SCENARIO="${1:-}"
KEY="${SSH_KEY:-$HOME/.ssh/autohealops_ansible}"
INVENTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/ansible/inventory/hosts.ini"
WL_IP="$(awk '/^autoheal-workload/ {for(i=1;i<=NF;i++) if($i ~ /^ansible_host=/){sub("ansible_host=","",$i); print $i}}' "$INVENTORY")"
[[ -n "$WL_IP" ]] || { echo "could not read workload IP from $INVENTORY" >&2; exit 1; }

wl() { ssh -i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "ubuntu@${WL_IP}" "$@"; }
stamp() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# Best effort: tell the incident engine this fault is deliberate, so the resulting incident is labelled
# "test" and its timings start at the injection. Silently skipped if the engine/test mode is unavailable.
record_injection() {
  local tok
  tok="$(sudo -n cat /etc/autohealops/event_token 2>/dev/null)" || return 0
  [[ -n "$tok" ]] || return 0
  printf '{"host":"autoheal-workload","scenario":"%s"}' "$1" \
    | curl -fsS -m 5 -X POST -H 'Content-Type: application/json' -H @<(printf 'Authorization: Bearer %s\n' "$tok") \
        --data-binary @- http://127.0.0.1:8000/api/test/injections >/dev/null 2>&1 || true
}

CONF=/etc/nginx/nginx.conf
BAK=/var/lib/autohealops-sim/nginx.conf.orig
FILL=/var/tmp/autoheal_sim_fill.bin

case "$SCENARIO" in
  nginx_stop)
    echo "[$(stamp)] Stopping nginx on $WL_IP (this is the injected fault)"
    record_injection nginx_stop
    wl 'sudo systemctl stop nginx'
    echo "Expect: Nagios CRITICAL (~3 min to HARD) -> handler -> recover_nginx.yml -> HTTP OK."
    echo "Watch : tail -f /var/log/autohealops/handler.log"
    ;;
  nginx_break)
    echo "[$(stamp)] Backing up nginx.conf, appending an invalid directive, stopping nginx"
    wl "sudo install -d /var/lib/autohealops-sim && sudo test -f $BAK || sudo cp $CONF $BAK"
    record_injection nginx_break
    wl "echo 'this_is_not_a_directive on;' | sudo tee -a $CONF >/dev/null && sudo systemctl stop nginx"
    echo "Expect: recover_nginx.yml REFUSES to restart (nginx -t fails) -> repeated failures -> ESCALATION."
    echo "Undo  : ./scripts/simulate_failure.sh restore   (Puppet would also restore it on its next run)"
    ;;
  disk_fill)
    MB="${2:-1024}"
    [[ "$MB" =~ ^[0-9]+$ ]] && (( MB >= 1 && MB <= 8192 )) || { echo "MB must be 1-8192" >&2; exit 1; }
    AVAIL_MB="$(wl "df --output=avail -BM /var/tmp | tail -1 | tr -dc '0-9'")"
    if (( MB + 500 > AVAIL_MB )); then
      echo "Refusing: only ${AVAIL_MB}MB free; would leave < 500MB headroom." >&2; exit 1
    fi
    echo "[$(stamp)] Creating ${MB}MB file at $FILL"
    record_injection disk_fill
    wl "sudo fallocate -l ${MB}M $FILL"
    echo "Expect: 'AutoHeal Disk Root' WARNING/CRITICAL once usage crosses the thresholds (80/90% used)."
    echo "        The handler runs diagnose_disk.yml and stores a report; it deletes nothing."
    ;;
  restore)
    echo "[$(stamp)] Restoring workload"
    record_injection restore
    wl "sudo rm -f $FILL"
    wl "if sudo test -f $BAK; then sudo cp $BAK $CONF && sudo rm -f $BAK; fi"
    wl 'sudo nginx -t && sudo systemctl start nginx'
    # Clear handler state so the next test starts clean.
    sudo -n sh -c 'rm -f /var/lib/autohealops/*.last /var/lib/autohealops/*.attempts /var/lib/autohealops/*.escalated' 2>/dev/null \
      || echo "(tip: run: sudo sh -c 'rm -f /var/lib/autohealops/*.last /var/lib/autohealops/*.attempts /var/lib/autohealops/*.escalated')"
    echo "Restored."
    ;;
  status)
    wl 'systemctl is-active nginx; curl -s -o /dev/null -w "HTTP /health -> %{http_code}\n" http://127.0.0.1/health; df -h / | tail -1' || true
    echo "--- last handler events ---"
    tail -n 8 /var/log/autohealops/handler.log 2>/dev/null || echo "(no handler log yet)"
    ;;
  *)
    sed -n '2,10p' "${BASH_SOURCE[0]}"; exit 1 ;;
esac

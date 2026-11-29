#!/usr/bin/env bash
# AutoHealOps Nagios event handler (Phase 3).
#
# Called by Nagios on service state changes:
#   autoheal_handler.sh $SERVICESTATE$ $SERVICESTATETYPE$ $SERVICEATTEMPT$ $HOSTNAME$ $SERVICEDESC$
#
# This handler is deliberately narrow. It never accepts a command from the event.
# The incoming values are only used as LOOKUP KEYS into a fixed allowlist:
#
#   service description  ->  one predefined playbook
#
# Safety controls:
#   * input validation        every argument must match a strict character set
#   * host allowlist          only approved hostnames can be remediated
#   * HARD state only         transient SOFT failures are ignored (disk: WARNING allowed)
#   * per-target lock         concurrent triggers for the same host+playbook are suppressed
#   * cooldown                no new attempt within COOLDOWN_SECONDS of the last one
#   * retry limit             at most MAX_ATTEMPTS per ATTEMPT_WINDOW_SECONDS, then ESCALATE
#   * timeout                 each playbook run is bounded
#   * audit log               every decision is appended as a JSON line
#
# Modes (AUTOHEAL_MODE in /etc/autohealops/handler.env):
#   engine  forward every allowlisted event to the Python incident engine, which owns the
#           policy (dedupe, cooldown, retries, verification, escalation, audit database).
#           If the engine cannot be reached and AUTOHEAL_FALLBACK=1, the local policy below
#           takes over so a dead engine never leaves a failure unattended.
#   local   (default) the self-contained policy implemented in this script (Phase 3).

set -u

# --- configuration (override via /etc/autohealops/handler.env or the environment) ---
CONF_FILE="${AUTOHEAL_CONF:-/etc/autohealops/handler.env}"
# shellcheck disable=SC1090
[[ -r "$CONF_FILE" ]] && . "$CONF_FILE"

STATE_DIR="${AUTOHEAL_STATE_DIR:-/var/lib/autohealops}"
LOG_FILE="${AUTOHEAL_LOG_FILE:-/var/log/autohealops/handler.log}"
ANSIBLE_DIR="${AUTOHEAL_ANSIBLE_DIR:-/opt/autohealops/ansible}"
NOTIFY_SCRIPT="${AUTOHEAL_NOTIFY_SCRIPT:-/usr/lib/nagios/eventhandlers/autoheal/notify.sh}"
ALLOWED_HOSTS="${AUTOHEAL_ALLOWED_HOSTS:-autoheal-workload}"
COOLDOWN_SECONDS="${AUTOHEAL_COOLDOWN_SECONDS:-300}"
MAX_ATTEMPTS="${AUTOHEAL_MAX_ATTEMPTS:-3}"
ATTEMPT_WINDOW_SECONDS="${AUTOHEAL_ATTEMPT_WINDOW_SECONDS:-3600}"
PLAYBOOK_TIMEOUT="${AUTOHEAL_PLAYBOOK_TIMEOUT:-300}"
MODE="${AUTOHEAL_MODE:-local}"
ENGINE_URL="${AUTOHEAL_ENGINE_URL:-http://127.0.0.1:8000}"
TOKEN_FILE="${AUTOHEAL_TOKEN_FILE:-/etc/autohealops/event_token}"
CURL_BIN="${AUTOHEAL_CURL:-curl}"
FALLBACK="${AUTOHEAL_FALLBACK:-1}"
DRY_RUN="${AUTOHEAL_DRY_RUN:-0}"          # 1 = decide and log, but do not run Ansible
DRY_RUN_RC="${AUTOHEAL_DRY_RUN_RC:-0}"    # simulated playbook exit code in dry-run

# --- allowlist: service description -> "<kind>:<playbook file>" ---
# kind=recover  : a corrective playbook; counts toward the retry limit
# kind=diagnose : read-only; its report is stored, nothing is changed
declare -A ACTIONS=(
  ["AutoHeal Nginx Process"]="recover:recover_nginx.yml"
  ["AutoHeal HTTP Health"]="recover:recover_nginx.yml"
  ["AutoHeal Disk Root"]="diagnose:diagnose_disk.yml"
)

# --------------------------------------------------------------------------
now_epoch() { date +%s; }
now_iso()   { date -u +%Y-%m-%dT%H:%M:%SZ; }

json_escape() {
  # Escape backslash and double quote; flatten control characters.
  local s="${1//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '%s' "$s" | tr '\n\r\t' '   '
}

log_event() {
  # log_event <event> <message> [key=value ...]
  local event="$1" msg="$2"; shift 2
  local extra="" kv
  for kv in "$@"; do
    extra+=",\"$(json_escape "${kv%%=*}")\":\"$(json_escape "${kv#*=}")\""
  done
  mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null
  printf '{"ts":"%s","event":"%s","host":"%s","service":"%s","state":"%s","state_type":"%s","attempt":"%s","message":"%s"%s}\n' \
    "$(now_iso)" "$(json_escape "$event")" "$(json_escape "${HOST:-}")" \
    "$(json_escape "${SERVICE:-}")" "$(json_escape "${STATE:-}")" \
    "$(json_escape "${STATE_TYPE:-}")" "$(json_escape "${ATTEMPT:-}")" \
    "$(json_escape "$msg")" "$extra" >> "$LOG_FILE" 2>/dev/null || true
}

die_quiet() { log_event "$1" "$2"; exit 0; }   # a handler must never fail Nagios

# --------------------------------------------------------------------------
# 1. Arguments and validation
# --------------------------------------------------------------------------
if [[ $# -lt 5 || $# -gt 7 ]]; then
  STATE="" STATE_TYPE="" ATTEMPT="" HOST="" SERVICE=""
  die_quiet "rejected" "expected 5 to 7 arguments, got $#"
fi
STATE="$1" STATE_TYPE="$2" ATTEMPT="$3" HOST="$4" SERVICE="$5"
LAST_CHANGE="${6:-}" OUTPUT="${7:-}"

safe='^[A-Za-z0-9 ._-]{1,80}$'
for v in "$STATE" "$STATE_TYPE" "$ATTEMPT" "$HOST" "$SERVICE"; do
  if ! [[ "$v" =~ $safe ]]; then
    HOST="" SERVICE="" STATE="" STATE_TYPE="" ATTEMPT=""
    die_quiet "rejected" "argument failed validation"
  fi
done

if ! [[ -z "$LAST_CHANGE" || "$LAST_CHANGE" =~ ^[0-9]{1,12}$ ]]; then
  HOST="" SERVICE="" STATE="" STATE_TYPE="" ATTEMPT=""
  die_quiet "rejected" "last-state-change argument failed validation"
fi
# Plugin output is free text: keep only harmless characters rather than rejecting the event.
OUTPUT="$(printf '%s' "$OUTPUT" | tr -cd 'A-Za-z0-9 .,:_/%()=-' | cut -c1-200)"

# --------------------------------------------------------------------------
# 2. Host and service allowlists
# --------------------------------------------------------------------------
host_ok=0
for h in $ALLOWED_HOSTS; do [[ "$HOST" == "$h" ]] && host_ok=1; done
[[ $host_ok -eq 1 ]] || die_quiet "ignored" "host not in allowlist"

entry="${ACTIONS[$SERVICE]:-}"
[[ -n "$entry" ]] || die_quiet "ignored" "service has no approved action"
KIND="${entry%%:*}"
PLAYBOOK="${entry#*:}"

# --------------------------------------------------------------------------
# 2b. Engine mode: hand the event to the incident engine
# --------------------------------------------------------------------------
forward_to_engine() {
  local token body attempt="$ATTEMPT" lsc=""
  token="$(cat "$TOKEN_FILE" 2>/dev/null)" || return 1
  [[ -n "$token" ]] || return 1
  [[ "$attempt" =~ ^[0-9]{1,3}$ ]] || attempt=1
  [[ -n "$LAST_CHANGE" ]] && lsc=",\"last_state_change\":${LAST_CHANGE}"
  # Every interpolated value was validated against a safe character set above (no quotes or backslashes).
  body="$(printf '{"host":"%s","service":"%s","state":"%s","state_type":"%s","attempt":%s,"output":"%s"%s}' \
    "$HOST" "$SERVICE" "$STATE" "$STATE_TYPE" "$attempt" "$OUTPUT" "$lsc")"
  # The bearer token goes in via a header file descriptor so it never appears in `ps`.
  printf '%s' "$body" | "$CURL_BIN" -fsS -m 5 -X POST -H 'Content-Type: application/json' \
    -H @<(printf 'Authorization: Bearer %s\n' "$token") --data-binary @- "${ENGINE_URL%/}/api/events" >/dev/null 2>&1
}

if [[ "$MODE" == "engine" ]]; then
  if forward_to_engine; then
    log_event "forwarded" "event sent to the incident engine"
    exit 0
  fi
  log_event "engine_unreachable" "could not deliver the event to the incident engine"
  [[ "$FALLBACK" == "1" ]] || exit 0
  log_event "fallback_local" "engine unavailable; applying the local handler policy"
fi

# --------------------------------------------------------------------------
# 3. Which states trigger action?
# --------------------------------------------------------------------------
if [[ "$STATE" == "OK" ]]; then
  # Recovery observed by Nagios (independent of Ansible's own verification).
  [[ "$STATE_TYPE" == "HARD" ]] && log_event "nagios_recovered" "Nagios reports service OK"
  exit 0
fi

trigger=0
case "$KIND" in
  recover)  [[ "$STATE" == "CRITICAL" && "$STATE_TYPE" == "HARD" ]] && trigger=1 ;;
  diagnose) [[ ( "$STATE" == "WARNING" || "$STATE" == "CRITICAL" ) && "$STATE_TYPE" == "HARD" ]] && trigger=1 ;;
esac
if [[ $trigger -eq 0 ]]; then
  log_event "ignored" "state not actionable (needs HARD $KIND trigger)"
  exit 0
fi

log_event "detected" "failure confirmed by Nagios" "kind=$KIND" "playbook=$PLAYBOOK"

# --------------------------------------------------------------------------
# 4. Lock, cooldown, retry limit
# --------------------------------------------------------------------------
mkdir -p "$STATE_DIR" 2>/dev/null
key="${HOST}_${PLAYBOOK%.yml}"
LOCK_FILE="$STATE_DIR/${key}.lock"
ATTEMPTS_FILE="$STATE_DIR/${key}.attempts"
LAST_FILE="$STATE_DIR/${key}.last"
ESCALATED_FILE="$STATE_DIR/${key}.escalated"

exec 9>"$LOCK_FILE" || die_quiet "error" "cannot open lock file"
if ! flock -n 9; then
  die_quiet "duplicate_suppressed" "another remediation for $HOST/$PLAYBOOK is already running"
fi

now="$(now_epoch)"

last=0
[[ -r "$LAST_FILE" ]] && last="$(cat "$LAST_FILE" 2>/dev/null || echo 0)"
[[ "$last" =~ ^[0-9]+$ ]] || last=0
if (( now - last < COOLDOWN_SECONDS )); then
  die_quiet "cooldown_suppressed" "last attempt $((now - last))s ago; cooldown is ${COOLDOWN_SECONDS}s"
fi

if [[ "$KIND" == "recover" ]]; then
  # Keep only attempts inside the window, then enforce the limit.
  recent=0
  if [[ -r "$ATTEMPTS_FILE" ]]; then
    tmp="$(mktemp "$STATE_DIR/.att.XXXXXX")"
    while read -r t; do
      [[ "$t" =~ ^[0-9]+$ ]] && (( now - t < ATTEMPT_WINDOW_SECONDS )) && echo "$t"
    done < "$ATTEMPTS_FILE" > "$tmp"
    mv "$tmp" "$ATTEMPTS_FILE"
    recent="$(wc -l < "$ATTEMPTS_FILE")"
  fi

  if (( recent >= MAX_ATTEMPTS )); then
    log_event "escalated" "retry limit reached ($recent/$MAX_ATTEMPTS in ${ATTEMPT_WINDOW_SECONDS}s); automatic recovery stopped" \
      "attempts=$recent"
    esc=0
    [[ -r "$ESCALATED_FILE" ]] && esc="$(cat "$ESCALATED_FILE" 2>/dev/null || echo 0)"
    [[ "$esc" =~ ^[0-9]+$ ]] || esc=0
    if (( now - esc >= ATTEMPT_WINDOW_SECONDS )); then
      echo "$now" > "$ESCALATED_FILE"
      [[ -x "$NOTIFY_SCRIPT" ]] && "$NOTIFY_SCRIPT" "ESCALATION" "$HOST" "$SERVICE" "CRITICAL" \
        "AutoHealOps stopped automatic recovery after $recent attempts. Human intervention required. Logs preserved in $LOG_FILE" || true
    fi
    exit 0
  fi
  echo "$now" >> "$ATTEMPTS_FILE"
fi
echo "$now" > "$LAST_FILE"

# --------------------------------------------------------------------------
# 5. Run the approved playbook (only ever a fixed, allowlisted file)
# --------------------------------------------------------------------------
run_playbook() {
  if [[ "$DRY_RUN" == "1" ]]; then
    echo "DRY RUN: would run $PLAYBOOK against $HOST"
    return "$DRY_RUN_RC"
  fi
  export ANSIBLE_CONFIG="$ANSIBLE_DIR/ansible.cfg"
  export ANSIBLE_HOST_KEY_CHECKING=False
  export ANSIBLE_LOCAL_TEMP="$STATE_DIR/ansible-tmp"
  export ANSIBLE_SSH_CONTROL_PATH_DIR="$STATE_DIR/ansible-cp"
  export ANSIBLE_PRIVATE_KEY_FILE="${AUTOHEAL_SSH_KEY:-/etc/autohealops/ansible_key}"
  mkdir -p "$ANSIBLE_LOCAL_TEMP" "$ANSIBLE_SSH_CONTROL_PATH_DIR"
  ( cd "$ANSIBLE_DIR" && timeout "$PLAYBOOK_TIMEOUT" \
      ansible-playbook -i inventory/hosts.ini "playbooks/$PLAYBOOK" --limit "$HOST" )
}

start="$(now_epoch)"
log_event "action_started" "running $PLAYBOOK" "kind=$KIND" "playbook=$PLAYBOOK"

out_dir="$STATE_DIR/runs"; mkdir -p "$out_dir"
out_file="$out_dir/${key}_${start}.log"
run_playbook > "$out_file" 2>&1
rc=$?
dur=$(( $(now_epoch) - start ))

if [[ "$KIND" == "diagnose" ]]; then
  # The disk playbook exits non-zero BY DESIGN when pressure is found; that is a
  # finding, not a failure. Only a missing report would be an error.
  log_event "diagnosed" "diagnostic report stored (playbook rc=$rc)" "rc=$rc" "duration_s=$dur" "report=$out_file"
  [[ -x "$NOTIFY_SCRIPT" ]] && "$NOTIFY_SCRIPT" "DIAGNOSTIC" "$HOST" "$SERVICE" "$STATE" \
    "Disk diagnostics stored at $out_file. No files were changed." || true
  exit 0
fi

if [[ $rc -eq 0 ]]; then
  log_event "recovered" "playbook succeeded and verified HTTP health" "rc=0" "duration_s=$dur" "report=$out_file"
else
  log_event "recovery_failed" "playbook failed or timed out" "rc=$rc" "duration_s=$dur" "report=$out_file"
fi
exit 0

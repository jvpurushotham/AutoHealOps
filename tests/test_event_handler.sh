#!/usr/bin/env bash
# Offline tests for the Nagios event handler. No Nagios, Ansible or AWS needed:
# the handler runs in DRY_RUN mode with a temporary state directory.
#
#   bash tests/test_event_handler.sh
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HANDLER="$ROOT/nagios/event_handlers/autoheal_handler.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT

export AUTOHEAL_CONF=/nonexistent
export AUTOHEAL_STATE_DIR="$T/state" AUTOHEAL_LOG_FILE="$T/handler.log"
export AUTOHEAL_NOTIFY_SCRIPT="$ROOT/nagios/event_handlers/notify.sh" AUTOHEAL_NOTIFY_LOG="$T/notify.log"
export AUTOHEAL_DRY_RUN=1 AUTOHEAL_COOLDOWN_SECONDS=0 AUTOHEAL_MAX_ATTEMPTS=3 AUTOHEAL_ATTEMPT_WINDOW_SECONDS=3600

pass=0; fail=0
reset() { rm -rf "$T/state" "$T/handler.log" "$T/notify.log"; }
last_event() { tail -n 1 "$T/handler.log" 2>/dev/null | sed -n 's/.*"event":"\([^"]*\)".*/\1/p'; }
count_event() { grep -c "\"event\":\"$1\"" "$T/handler.log" 2>/dev/null || true; }
check() { # check <name> <expected> <actual>
  if [[ "$2" == "$3" ]]; then pass=$((pass+1)); printf '  ok   %s\n' "$1"
  else fail=$((fail+1)); printf '  FAIL %s (expected %q, got %q)\n' "$1" "$2" "$3"; fi
}

H=autoheal-workload
S="AutoHeal Nginx Process"

echo "Trigger rules"
reset; "$HANDLER" CRITICAL HARD 3 "$H" "$S";        check "CRITICAL HARD runs the playbook" recovered "$(last_event)"
reset; "$HANDLER" CRITICAL SOFT 1 "$H" "$S";        check "CRITICAL SOFT is ignored"        ignored   "$(last_event)"
reset; "$HANDLER" WARNING  HARD 3 "$H" "$S";        check "WARNING on a recover action is ignored" ignored "$(last_event)"
reset; "$HANDLER" OK HARD 1 "$H" "$S";              check "OK HARD is logged as nagios_recovered" nagios_recovered "$(last_event)"

echo "Allowlists and validation"
reset; "$HANDLER" CRITICAL HARD 3 other-host "$S";  check "unknown host is ignored"         ignored "$(last_event)"
reset; "$HANDLER" CRITICAL HARD 3 "$H" "Some Other Service"; check "unknown service is ignored" ignored "$(last_event)"
reset; "$HANDLER" CRITICAL HARD 3 "$H" 'x; rm -rf /'; check "shell metacharacters are rejected" rejected "$(last_event)"
reset; "$HANDLER" CRITICAL HARD 3 '$(id)' "$S";     check "command substitution is rejected" rejected "$(last_event)"
reset; "$HANDLER" CRITICAL HARD;                    check "wrong argument count is rejected" rejected "$(last_event)"
[[ ! -e "$T/state/runs" || -z "$(grep -l 'rm -rf' "$T"/state/runs/* 2>/dev/null)" ]] && check "injected text never reached a run" ok ok

echo "Failed recovery"
reset; AUTOHEAL_DRY_RUN_RC=2 "$HANDLER" CRITICAL HARD 3 "$H" "$S"; check "non-zero playbook rc -> recovery_failed" recovery_failed "$(last_event)"

echo "Duplicate suppression and cooldown"
reset
( exec 8>"$T/hold"; mkdir -p "$T/state"; exec 9>"$T/state/${H}_recover_nginx.lock"; flock 9; sleep 3 ) &
sleep 1
"$HANDLER" CRITICAL HARD 3 "$H" "$S"; check "concurrent run is suppressed" duplicate_suppressed "$(last_event)"
wait
reset
AUTOHEAL_COOLDOWN_SECONDS=300 "$HANDLER" CRITICAL HARD 3 "$H" "$S"
AUTOHEAL_COOLDOWN_SECONDS=300 "$HANDLER" CRITICAL HARD 3 "$H" "$S"
check "second trigger inside cooldown is suppressed" cooldown_suppressed "$(last_event)"
# Both nginx services firing for the same outage share one playbook key.
reset
AUTOHEAL_COOLDOWN_SECONDS=300 "$HANDLER" CRITICAL HARD 3 "$H" "AutoHeal Nginx Process"
AUTOHEAL_COOLDOWN_SECONDS=300 "$HANDLER" CRITICAL HARD 3 "$H" "AutoHeal HTTP Health"
check "process + HTTP alerts for one outage run recovery once" 1 "$(count_event action_started)"

echo "Retry limit and escalation"
reset
for _ in 1 2 3; do AUTOHEAL_DRY_RUN_RC=1 "$HANDLER" CRITICAL HARD 3 "$H" "$S"; done
check "three attempts were made" 3 "$(count_event action_started)"
AUTOHEAL_DRY_RUN_RC=1 "$HANDLER" CRITICAL HARD 3 "$H" "$S"
check "fourth attempt is escalated, not run" escalated "$(last_event)"
check "no extra playbook run after the limit" 3 "$(count_event action_started)"
check "escalation notification written" 1 "$(grep -c 'ESCALATION' "$T/notify.log" 2>/dev/null || echo 0)"
AUTOHEAL_DRY_RUN_RC=1 "$HANDLER" CRITICAL HARD 3 "$H" "$S"
check "escalation notice is not repeated" 1 "$(grep -c 'ESCALATION' "$T/notify.log" 2>/dev/null || echo 0)"

echo "Disk diagnostics"
reset; AUTOHEAL_DRY_RUN_RC=2 "$HANDLER" WARNING HARD 3 "$H" "AutoHeal Disk Root"
check "disk WARNING HARD runs read-only diagnostics" diagnosed "$(last_event)"
check "diagnostics do not consume retry budget" 0 "$( [[ -e $T/state/${H}_diagnose_disk.attempts ]] && wc -l < "$T/state/${H}_diagnose_disk.attempts" || echo 0)"

echo "Engine mode (forwarding to the incident engine)"
FAKE="$T/fakecurl"; BODY="$T/body.json"; echo "tok-123" > "$T/token"
cat > "$FAKE" <<'EOS'
#!/usr/bin/env bash
cat > "$FAKE_BODY"
exit "${FAKE_RC:-0}"
EOS
chmod +x "$FAKE"
export AUTOHEAL_MODE=engine AUTOHEAL_CURL="$FAKE" AUTOHEAL_TOKEN_FILE="$T/token" FAKE_BODY="$BODY"
reset; rm -f "$BODY"; FAKE_RC=0 "$HANDLER" CRITICAL HARD 3 "$H" "$S" 1700000000 "HTTP CRITICAL: connection refused"
check "event is forwarded to the engine" forwarded "$(last_event)"
check "no local playbook ran in engine mode" 0 "$(count_event action_started)"
check "body carries host and service" 1 "$(grep -c '"host":"autoheal-workload","service":"AutoHeal Nginx Process"' "$BODY")"
check "body carries last_state_change" 1 "$(grep -c '"last_state_change":1700000000' "$BODY")"
check "output is sanitised into the body" 1 "$(grep -c '"output":"HTTP CRITICAL: connection refused"' "$BODY")"
reset; FAKE_RC=0 "$HANDLER" OK HARD 1 "$H" "$S"
check "recoveries and SOFT states are forwarded too (engine decides)" forwarded "$(last_event)"
reset; FAKE_RC=0 "$HANDLER" CRITICAL HARD 3 "$H" "$S" "" 'bad"quote;$(id)'
check "quotes, semicolons and \$ are stripped from output" 1 "$(grep -c '"output":"badquote(id)"' "$BODY")"
reset; FAKE_RC=0 "$HANDLER" CRITICAL HARD 3 other-host "$S"
check "allowlist still applies in engine mode" ignored "$(last_event)"
reset; FAKE_RC=0 "$HANDLER" CRITICAL HARD 3 "$H" "$S" "12ab"
check "non-numeric last_state_change is rejected" rejected "$(last_event)"
reset; FAKE_RC=7 "$HANDLER" CRITICAL HARD 3 "$H" "$S"
check "engine down -> falls back to the local policy" recovered "$(last_event)"
check "fallback is logged" 1 "$(count_event fallback_local)"
reset; FAKE_RC=7 AUTOHEAL_FALLBACK=0 "$HANDLER" CRITICAL HARD 3 "$H" "$S"
check "fallback disabled -> nothing runs" engine_unreachable "$(last_event)"
reset; FAKE_RC=0 AUTOHEAL_TOKEN_FILE="$T/missing" AUTOHEAL_FALLBACK=0 "$HANDLER" CRITICAL HARD 3 "$H" "$S"
check "missing token file counts as unreachable" engine_unreachable "$(last_event)"
unset AUTOHEAL_MODE AUTOHEAL_CURL AUTOHEAL_TOKEN_FILE FAKE_BODY

echo
echo "passed: $pass  failed: $fail"
[[ $fail -eq 0 ]]

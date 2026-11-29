#!/usr/bin/env bash
# AutoHealOps notification helper.
#   notify.sh <TYPE> <HOST> <SERVICE> <STATE> <MESSAGE>
#
# Always appends to a local notification log (works with no mail server).
# Additionally emails ADMIN_EMAIL if a working `mail` command is installed.
set -u

CONF_FILE="${AUTOHEAL_CONF:-/etc/autohealops/handler.env}"
# shellcheck disable=SC1090
[[ -r "$CONF_FILE" ]] && . "$CONF_FILE"

NOTIFY_LOG="${AUTOHEAL_NOTIFY_LOG:-/var/log/autohealops/notifications.log}"
ADMIN_EMAIL="${AUTOHEAL_ADMIN_EMAIL:-}"

type="${1:-NOTICE}" host="${2:-unknown}" service="${3:-unknown}" state="${4:-unknown}" message="${5:-}"

# Single-line, printable only.
clean() { printf '%s' "$1" | tr -d '\000-\010\013-\037' | tr '\n\r' '  ' | cut -c1-500; }
type="$(clean "$type")" host="$(clean "$host")" service="$(clean "$service")" state="$(clean "$state")" message="$(clean "$message")"

mkdir -p "$(dirname "$NOTIFY_LOG")" 2>/dev/null
printf '%s [%s] host=%s service="%s" state=%s %s\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$type" "$host" "$service" "$state" "$message" >> "$NOTIFY_LOG" 2>/dev/null

if [[ -n "$ADMIN_EMAIL" ]] && command -v mail >/dev/null 2>&1; then
  printf '%s\n' "$message" | mail -s "[AutoHealOps][$type] $host / $service is $state" "$ADMIN_EMAIL" 2>/dev/null || true
fi
exit 0

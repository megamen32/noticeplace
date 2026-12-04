#!/bin/sh
# Recover one NoticePlace unit through an existing, host-key-verified SSH route.
set -eu

: "${NOTICEPLACE_RECOVERY_SSH_TARGET:?NOTICEPLACE_RECOVERY_SSH_TARGET is required}"
: "${NOTICEPLACE_RECOVERY_EXPECTED_HOST:?NOTICEPLACE_RECOVERY_EXPECTED_HOST is required}"
: "${NOTICEPLACE_RECOVERY_UNIT:?NOTICEPLACE_RECOVERY_UNIT is required}"

exec timeout "${NOTICEPLACE_RECOVERY_TIMEOUT_SECONDS:-20}s" \
  ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes \
  -o ConnectTimeout="${NOTICEPLACE_RECOVERY_CONNECT_TIMEOUT_SECONDS:-5}" \
  -o ServerAliveInterval=4 -o ServerAliveCountMax=2 \
  -- "$NOTICEPLACE_RECOVERY_SSH_TARGET" /bin/bash -s -- \
  "$NOTICEPLACE_RECOVERY_EXPECTED_HOST" \
  "$NOTICEPLACE_RECOVERY_UNIT" \
  "${NOTICEPLACE_RECOVERY_MAINTENANCE_FILE:-/run/noticeplace-maintenance}" \
  "${NOTICEPLACE_RECOVERY_LOCK_FILE:-/run/lock/noticeplace-recovery.lock}" <<'REMOTE'
set -eu
expected_host=$1
unit=$2
maintenance_file=$3
lock_file=$4

[ "$(hostname -s)" = "$expected_host" ] || { echo "wrong target" >&2; exit 2; }
exec 9>"$lock_file"
flock -n 9 || exit 0
[ ! -e "$maintenance_file" ] || exit 0
[ "$(systemctl is-enabled "$unit" 2>/dev/null || true)" = enabled ] || exit 0

state=$(systemctl show "$unit" -p ActiveState --value)
case "$state" in
  active|activating|deactivating|reloading) exit 0 ;;
  failed|inactive)
    echo "NoticePlace unit $unit is $state; requesting start" >&2
    systemctl start --no-block "$unit"
    ;;
  *) echo "Unexpected NoticePlace state: $state" >&2; exit 1 ;;
esac
REMOTE

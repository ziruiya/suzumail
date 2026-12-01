#!/usr/bin/env bash
# gate-ctl.sh — scan-host side of the SuzuMail write gate.
#
# Runs ON the scan host (UMIDORI side of the private link). The mail
# host's lib/gate.sh invokes this over SSH (GATE_TRANSPORT=ssh) so
# that in the dual-host deployment (P0 determination D2: ClamAV
# lives on UMIDORI, not on the mail host) the gate operation matches
# the remote architecture: no docker commands are issued against
# ClamAV from the mail host.
#
# Subcommands:
#   stop-milter    stop clamav-milter (zombie-aware), wait for the
#                  process to be really gone; exit 0 on success
#   start-milter   start clamav-milter if not running; wait until
#                  the process is present
#   milter-status  print "running" or "stopped"; exit 0/1
#   hold-set HOLDER [REASON]
#                  write the gate hold INTO THE SCAN HOST'S OWN
#                  state directory ($AV_STATE_DIR/gate-hold.json,
#                  the file this host's watchdog reads). This is
#                  the authoritative hold (GPT P2 review round 2,
#                  P2-06-R1-R1 item A): a hold that only exists on
#                  the mail host cannot stop this host's watchdog
#                  from restarting the milter.
#   hold-clear     remove the scan-host gate hold
#   hold-status    print the hold JSON; exit 1 when no hold
#
# Environment:
#   CLAMAV_CONTAINER   container running clamd + clamav-milter
#                      (default: suzumail-scan-clamav)
#   MILTER_CONF        config path inside the container
#                      (default: /etc/clamav/clamav-milter.conf)
#   AV_STATE_DIR       watchdog state directory on this host
#                      (default: /var/lib/suzumail-av)
set -uo pipefail

CLAMAV_CONTAINER="${CLAMAV_CONTAINER:-suzumail-scan-clamav}"
MILTER_CONF="${MILTER_CONF:-/etc/clamav/clamav-milter.conf}"
AV_STATE_DIR="${AV_STATE_DIR:-/var/lib/suzumail-av}"
HOLD_FILE="$AV_STATE_DIR/gate-hold.json"

_milter_pids() {
  # Live (non-zombie) clamav-milter PIDs. The clamav image's init
  # does not reap children, so a killed milter lingers as a zombie;
  # state Z must not count as alive (P2 batch1 lesson).
  docker exec "$CLAMAV_CONTAINER" sh -c '
    for p in /proc/[0-9]*; do
      [ "$(cat $p/comm 2>/dev/null)" = "clamav-milter" ] || continue
      st=$(awk "{print \$3}" $p/stat 2>/dev/null)
      [ "$st" = "Z" ] || echo "${p#/proc/}"
    done' 2>/dev/null || true
}

# Forced-command invocation (authorized_keys command=...): sshd
# runs this script with NO arguments and puts the caller's
# requested command in SSH_ORIGINAL_COMMAND, whose first word is
# the remote path the caller used for this script. Re-dispatch on
# its remaining words so both invocation forms behave the same.
# (Found by the dual-host simulation: without this, every ssh
# gate operation died on the usage line and the hold never
# reached the scan host.)
if [ -z "${1:-}" ] && [ -n "${SSH_ORIGINAL_COMMAND:-}" ]; then
  # shellcheck disable=SC2086
  set -- $SSH_ORIGINAL_COMMAND
  case "${1:-}" in *gate-ctl.sh) shift ;; esac
fi

case "${1:-}" in
  stop-milter)
    pids="$(_milter_pids)"
    if [ -z "$pids" ]; then
      echo "gate-ctl: clamav-milter already stopped"
      exit 0
    fi
    docker exec "$CLAMAV_CONTAINER" sh -c "kill $pids" || exit 1
    for i in $(seq 1 15); do
      [ -z "$(_milter_pids)" ] && { echo "gate-ctl: clamav-milter stopped"; exit 0; }
      sleep 2
    done
    echo "gate-ctl: milter still alive after 30s" >&2
    exit 1
    ;;
  start-milter)
    if [ -n "$(_milter_pids)" ]; then
      echo "gate-ctl: clamav-milter already running"
      exit 0
    fi
    docker exec -d "$CLAMAV_CONTAINER" clamav-milter -c "$MILTER_CONF" || exit 1
    for i in $(seq 1 15); do
      [ -n "$(_milter_pids)" ] && { echo "gate-ctl: clamav-milter running"; exit 0; }
      sleep 2
    done
    echo "gate-ctl: milter process did not appear" >&2
    exit 1
    ;;
  milter-status)
    if [ -n "$(_milter_pids)" ]; then echo "running"; exit 0
    else echo "stopped"; exit 1; fi
    ;;
  hold-set)
    mkdir -p "$AV_STATE_DIR" || exit 1
    tmp="$HOLD_FILE.tmp.$$"
    printf '{"held": true, "held_by": "%s", "pid": null, "since": "%s", "reason": "%s", "origin": "gate-ctl"}\n' \
      "${2:-ops}" "$(date +%Y-%m-%dT%H:%M:%S%z)" "${3:-write gate closed}" \
      > "$tmp" || exit 1
    mv "$tmp" "$HOLD_FILE" || exit 1
    echo "gate-ctl: gate hold set on scan host ($HOLD_FILE)"
    ;;
  hold-clear)
    rm -f "$HOLD_FILE"
    echo "gate-ctl: gate hold cleared on scan host"
    ;;
  hold-status)
    if [ -f "$HOLD_FILE" ]; then cat "$HOLD_FILE"
    else echo "gate-ctl: no hold on scan host"; exit 1; fi
    ;;
  *)
    echo "usage: gate-ctl.sh stop-milter|start-milter|milter-status|hold-set HOLDER [REASON]|hold-clear|hold-status" >&2
    exit 64
    ;;
esac

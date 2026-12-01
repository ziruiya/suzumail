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
#
# Environment:
#   CLAMAV_CONTAINER   container running clamd + clamav-milter
#                      (default: suzumail-scan-clamav)
#   MILTER_CONF        config path inside the container
#                      (default: /etc/clamav/clamav-milter.conf)
set -uo pipefail

CLAMAV_CONTAINER="${CLAMAV_CONTAINER:-suzumail-scan-clamav}"
MILTER_CONF="${MILTER_CONF:-/etc/clamav/clamav-milter.conf}"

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
  *)
    echo "usage: gate-ctl.sh stop-milter|start-milter|milter-status" >&2
    exit 64
    ;;
esac

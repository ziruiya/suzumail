#!/usr/bin/env bash
# SuzuMail write-gate (shared by backup.sh and upgrade.sh).
#
# 定版操作序列 (p0-determinations-draft.md section 1, "明确停写窗口"):
#   gate_tempfail_on   -> inbound SMTP gets a genuine 451 at DATA stage
#                         (sender MTAs queue and retry; nothing bounces,
#                         nothing is lost), and submissions are tempfailed
#                         the same way. Implemented by stopping the
#                         clamav-milter process inside the ClamAV
#                         container: Stalwart's AV milter object is
#                         configured OnFail Defer + tempFailOnError=true,
#                         exactly the mechanism the ClamAV watchdog uses
#                         for stale signature databases.
#   (then the caller stops the services -> every remaining write path,
#    IMAP APPEND / JMAP included, is blocked at the stopped service)
#   gate_tempfail_off  -> starts clamav-milter again after the services
#                         are back; callers verify with probe_smtp.py.
#
# The gate state is verified by an SMTP probe, never assumed.
#
# Environment:
#   CLAMAV_CONTAINER   container running clamd + clamav-milter
#                      (default: suzumail-clamav)
#   PROBE_HOST/PROBE_PORT/PROBE_RCPT   SMTP probe target
#                      (defaults: 127.0.0.1 / 25 / probe@nopei.com)
#   GATE_LOG           file to append gate events to (optional)

: "${CLAMAV_CONTAINER:=suzumail-clamav}"
: "${PROBE_HOST:=127.0.0.1}"
: "${PROBE_PORT:=25}"
: "${PROBE_RCPT:=probe@nopei.com}"
GATE_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

gate_log() {
  local line="[gate $(date +%Y-%m-%dT%H:%M:%S%z)] $*"
  echo "$line"
  [ -n "${GATE_LOG:-}" ] && echo "$line" >> "$GATE_LOG" || true
}

_milter_pids() {
  # PIDs of live (non-zombie) clamav-milter processes in the container.
  # The clamav image's init does not reap children, so a killed milter
  # lingers as a zombie; the watchdog learned this the hard way
  # (p2-batch1) -- state Z must not count as alive.
  docker exec "$CLAMAV_CONTAINER" sh -c '
    for p in /proc/[0-9]*; do
      [ "$(cat $p/comm 2>/dev/null)" = "clamav-milter" ] || continue
      st=$(awk "{print \$3}" $p/stat 2>/dev/null)
      [ "$st" = "Z" ] || echo "${p#/proc/}"
    done' 2>/dev/null || true
}

gate_tempfail_on() {
  local pids i
  pids="$(_milter_pids)"
  if [ -z "$pids" ]; then
    gate_log "tempfail_on: clamav-milter already stopped"
  else
    docker exec "$CLAMAV_CONTAINER" sh -c "kill $pids" \
      || { gate_log "tempfail_on: FAILED to stop clamav-milter"; return 1; }
    gate_log "tempfail_on: stop signal sent to clamav-milter pid(s) $pids"
    # clamav-milter can take seconds to actually exit; wait for the
    # process to be gone (zombie-aware) before probing, max ~30s.
    for i in $(seq 1 15); do
      [ -z "$(_milter_pids)" ] && break
      sleep 2
    done
    [ -z "$(_milter_pids)" ] \
      || { gate_log "tempfail_on: milter still alive after 30s"; return 1; }
    gate_log "tempfail_on: clamav-milter confirmed stopped"
  fi
  # Ground-truth check: an inbound DATA attempt must now get 451.
  if python3 "$GATE_LIB_DIR/probe_smtp.py" --host "$PROBE_HOST" \
       --port "$PROBE_PORT" --rcpt "$PROBE_RCPT" --expect 451 \
       --subject-tag gate-close >/dev/null 2>&1; then
    gate_log "tempfail_on: verified, SMTP DATA -> 451"
  else
    gate_log "tempfail_on: PROBE FAILED (expected 451)"
    return 1
  fi
}

gate_milter_start() {
  # Process-only milter start (no probe): used by upgrade.sh after the
  # image swap, so isolated verification runs against a fully
  # functional stack while the deployment is still network-isolated.
  local i
  if [ -n "$(_milter_pids)" ]; then
    gate_log "milter_start: clamav-milter already running"
    return 0
  fi
  docker exec -d "$CLAMAV_CONTAINER" \
    clamav-milter -c /etc/clamav/clamav-milter.conf \
    || { gate_log "milter_start: FAILED to start clamav-milter"; return 1; }
  for i in $(seq 1 15); do
    [ -n "$(_milter_pids)" ] && break
    sleep 2
  done
  [ -n "$(_milter_pids)" ] \
    || { gate_log "milter_start: milter process did not appear"; return 1; }
  gate_log "milter_start: clamav-milter running"
}

gate_tempfail_off() {
  local i
  gate_milter_start || return 1
  # Wait until the milter answers again (probe DATA -> 250), max ~60s.
  local i
  for i in $(seq 1 12); do
    if python3 "$GATE_LIB_DIR/probe_smtp.py" --host "$PROBE_HOST" \
         --port "$PROBE_PORT" --rcpt "$PROBE_RCPT" --expect 250 \
         --subject-tag gate-open >/dev/null 2>&1; then
      gate_log "tempfail_off: verified, SMTP DATA -> 250"
      return 0
    fi
    sleep 5
  done
  gate_log "tempfail_off: PROBE FAILED (expected 250 after milter restart)"
  return 1
}

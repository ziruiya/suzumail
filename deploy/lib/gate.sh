#!/usr/bin/env bash
# SuzuMail write-gate (shared by backup.sh and restore.sh; upgrade.sh
# uses lib/isolation.sh instead — see below).
#
# 定版操作序列 (p0-determinations-draft.md section 1, "明确停写窗口"):
#   gate_tempfail_on   -> inbound SMTP gets a genuine 451 at DATA
#                         stage (sender MTAs queue and retry; nothing
#                         bounces, nothing is lost), and submissions
#                         are tempfailed the same way. Implemented by
#                         stopping the clamav-milter process:
#                         Stalwart's AV milter object is configured
#                         OnFail Defer + tempFailOnError=true, exactly
#                         the mechanism the ClamAV watchdog uses for
#                         stale signature databases.
#   (then the caller stops the services -> every remaining write
#    path, IMAP APPEND / JMAP included, is blocked at the stopped
#    service)
#   gate_tempfail_off  -> starts clamav-milter again after the
#                         services are back; callers verify with
#                         probe_smtp.py.
#
# Transports (GPT P2 review P2-06-R1: the gate must speak the remote
# architecture). Where the milter lives decides how it is driven:
#   GATE_TRANSPORT=local   docker exec against $CLAMAV_CONTAINER on
#                          this host (single-host test stack only).
#   GATE_TRANSPORT=ssh     ssh to the scan host and run its
#                          host-scan/gate-ctl.sh there. This is the
#                          production dual-host form (D2): ClamAV
#                          runs on UMIDORI; the mail host never
#                          issues docker commands against it.
# The SMTP probe always runs against the mail stack itself — the
# gate state is verified by an SMTP probe, never assumed.
#
# Gate hold: gate_tempfail_on sets the gate hold so the ClamAV
# watchdog does not restart the milter mid-window;
# gate_tempfail_off clears it. AUTHORITY (P2-06-R1-R1): the hold
# lives on the SCAN host, in the watchdog's own state directory —
# with the ssh transport it is written there by gate-ctl.sh
# (hold-set/hold-clear) BEFORE the milter is stopped; the mail
# host's local state/av/gate-hold.json is only a mirror. With the
# local transport the co-located file written via lib/ops.sh is
# the hold itself. The hold is coordination state, not the gate:
# the gate is the stopped milter + the probe.
#
# Environment:
#   GATE_TRANSPORT     local (default) | ssh
#   GATE_SSH_TARGET    e.g. suzumail-scan@10.8.0.2 (ssh transport)
#   GATE_SSH_IDENTITY  ssh key file (optional)
#   GATE_CTL_REMOTE    remote gate-ctl.sh path
#                      (default: /opt/suzumail-scan/gate-ctl.sh)
#   CLAMAV_CONTAINER   local transport container (default differs by
#                      topology: suzumail-clamav single-host)
#   PROBE_HOST/PROBE_PORT/PROBE_RCPT   SMTP probe target
#                      (defaults: 127.0.0.1 / 25 / probe@nopei.com)
#   GATE_LOG           file to append gate events to (optional)

: "${GATE_TRANSPORT:=local}"
: "${CLAMAV_CONTAINER:=suzumail-clamav}"
: "${PROBE_HOST:=127.0.0.1}"
: "${PROBE_PORT:=25}"
: "${PROBE_RCPT:=probe@nopei.com}"
GATE_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=ops.sh
[ -n "${SUZUMAIL_HOME:-}" ] && [ -f "$GATE_LIB_DIR/ops.sh" ] \
  && source "$GATE_LIB_DIR/ops.sh" || true

gate_log() {
  local line="[gate $(date +%Y-%m-%dT%H:%M:%S%z)] $*"
  echo "$line"
  [ -n "${GATE_LOG:-}" ] && echo "$line" >> "$GATE_LOG" || true
}

_gate_ctl() {
  # $1 = stop-milter|start-milter|milter-status
  case "$GATE_TRANSPORT" in
    local)
      # Post-AV-removal form (2026-12-11): the gate is driven locally
      # by stopping/starting the attachment-limit milter container
      # (see lib/gate-ctl-docker.sh). GATE_CTL_LOCAL may override.
      GATE_CONTAINER="${GATE_CONTAINER:-suzumail-attachlimit}" \
        "${GATE_CTL_LOCAL:-$GATE_LIB_DIR/gate-ctl-docker.sh}" "$1"
      ;;
    ssh)
      local idargs=()
      [ -n "${GATE_SSH_IDENTITY:-}" ] && idargs=(-i "$GATE_SSH_IDENTITY")
      ssh -o BatchMode=yes -o ConnectTimeout=10 "${idargs[@]}" \
        "${GATE_SSH_TARGET:?GATE_SSH_TARGET required for ssh transport}" \
        "${GATE_CTL_REMOTE:-/opt/suzumail-scan/gate-ctl.sh} $1"
      ;;
    *)
      gate_log "unknown GATE_TRANSPORT=$GATE_TRANSPORT"
      return 2
      ;;
  esac
}

gate_tempfail_on() {
  # Cross-host hold (GPT P2 review round 2, P2-06-R1-R1 item A):
  # with the ssh transport, the gate hold must exist ON THE SCAN
  # HOST — that is where the watchdog reads it. The old code only
  # wrote the mail host's local file, so in the real dual-host
  # form the watchdog never saw the hold and could restart the
  # milter mid-window. Order matters: remote hold FIRST (if this
  # fails, nothing has been stopped and the gate simply stays
  # open), then the local mirror, then the stop. If the stop
  # fails, both holds are cleared again — a hold without a closed
  # gate would freeze the watchdog's milter management.
  if [ "$GATE_TRANSPORT" = "ssh" ]; then
    if ! _gate_ctl hold-set "${GATE_HOLDER:-ops}" "write gate closed"; then
      gate_log "tempfail_on: FAILED to set the gate hold on the scan host"
      return 1
    fi
    gate_log "tempfail_on: gate hold set on scan host (ssh transport)"
  fi
  # Local mirror (observability on the mail host; in the local
  # transport this file IS the authoritative hold, same directory
  # the co-located watchdog reads).
  if [ -n "${SUZUMAIL_HOME:-}" ]; then
    gate_hold_set "${GATE_HOLDER:-ops}" "write gate closed" || true
  fi
  if ! _gate_ctl stop-milter; then
    gate_log "tempfail_on: FAILED to stop clamav-milter"
    if [ "$GATE_TRANSPORT" = "ssh" ]; then
      _gate_ctl hold-clear >/dev/null 2>&1 || true
    fi
    if [ -n "${SUZUMAIL_HOME:-}" ]; then gate_hold_clear || true; fi
    return 1
  fi
  gate_log "tempfail_on: clamav-milter stopped (transport=$GATE_TRANSPORT)"
  if [ "${GATE_FAIL_MODE:-}" = "probe" ]; then
    # Drill hook (P2-03-R1-R1 item B): the stop has SUCCEEDED; only
    # the verification probe fails. Callers must recover from this
    # partial state (their cleanup reopens the gate).
    gate_log "tempfail_on: INJECTED probe failure (GATE_FAIL_MODE=probe)"
    return 1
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
  # Process-only milter start (no probe).
  _gate_ctl start-milter
}

gate_tempfail_off() {
  gate_milter_start || return 1
  # The milter process is back: the deliberate stop is over, so the
  # gate hold clears NOW — on the scan host first (authoritative),
  # then the local mirror. (If it stayed until the probe passed, a
  # probe-side problem would leave the watchdog locked out of
  # milter management indefinitely — the hold exists to cover the
  # window, not to outlive it. The probe result is still reported
  # and still decides this function's exit code.)
  if [ "$GATE_TRANSPORT" = "ssh" ]; then
    _gate_ctl hold-clear \
      || gate_log "tempfail_off: WARNING: failed to clear the hold on the scan host"
  fi
  if [ -n "${SUZUMAIL_HOME:-}" ]; then gate_hold_clear || true; fi
  # Wait until the milter answers again (probe DATA -> 250), ~60s.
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

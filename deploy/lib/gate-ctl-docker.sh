#!/usr/bin/env bash
# gate-ctl-docker.sh — local write-gate actuator (post-AV-removal form,
# 2026-12-11). Implements the gate-ctl subcommand interface used by
# lib/gate.sh (stop-milter|start-milter|milter-status).
#
# Mechanism: a REJECT (tcp-reset) rule in the OUTPUT chain of the
# Stalwart container's own network namespace, matching traffic to the
# attachment-limit milter container. Stalwart's milter call is refused
# instantly and, the milter object being configured
# tempFailOnError=true, SMTP DATA tempfails 451 — the same write-gate
# semantics the ClamAV milter stop provided before the AV stack was
# removed (user order 2026-12-11).
#
# Why the source netns: container-to-container traffic on the same
# bridge is L2-switched and never reaches the host netns' DOCKER-USER
# chain (measured: 0 hits, probe still 250), and stopping the whole
# milter container blackholes its bridge address (ARP stalls raced
# Stalwart's 30s milter connect timeout — measured 19s pass / 30s
# probe timeout). A rule in the sender's OUTPUT chain is hit by every
# packet and refuses instantly. Fail-safe direction: if Stalwart is
# recreated, its netns (and the rule) vanishes = gate open; the backup
# flow stops the services right after closing the gate anyway.
# The attachment-limit milter is NOT an AV component and stays in
# service; only its reachability is toggled for a backup window.
set -uo pipefail
GATE_CONTAINER="${GATE_CONTAINER:-suzumail-attachlimit}"
GATE_PORT="${GATE_PORT:-7360}"
SOURCE_CONTAINER="${GATE_SOURCE_CONTAINER:-suzumail-stalwart}"
COMMENT="suzumail-gate"

_ip() { docker inspect "$GATE_CONTAINER" --format "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}" 2>/dev/null; }
_pid() { docker inspect "$SOURCE_CONTAINER" --format "{{.State.Pid}}" 2>/dev/null; }
_ipt() { nsenter -t "$(_pid)" -n iptables "$@"; }

_sweep() {
  local line spec
  _ipt -S OUTPUT 2>/dev/null | grep -F -- "--comment $COMMENT" | while IFS= read -r line; do
    spec="${line/-A OUTPUT/-D OUTPUT}"
    # shellcheck disable=SC2086
    _ipt $spec >/dev/null 2>&1 || true
  done
}

case "${1:-}" in
  stop-milter)
    ip="$(_ip)"; pid="$(_pid)"
    [ -n "$ip" ] && [ -n "$pid" ] && [ "$pid" != "0" ] || { echo "gate-ctl-docker: cannot resolve milter IP or stalwart pid" >&2; exit 1; }
    if _ipt -C OUTPUT -p tcp -d "$ip" --dport "$GATE_PORT" -m comment --comment "$COMMENT" -j REJECT --reject-with tcp-reset 2>/dev/null; then
      echo "gate-ctl-docker: $GATE_CONTAINER already isolated"; exit 0
    fi
    _ipt -I OUTPUT 1 -p tcp -d "$ip" --dport "$GATE_PORT" -m comment --comment "$COMMENT" -j REJECT --reject-with tcp-reset || exit 1
    echo "gate-ctl-docker: $GATE_CONTAINER isolated (stalwart netns OUTPUT REJECT $ip:$GATE_PORT)"
    ;;
  start-milter)
    _sweep
    echo "gate-ctl-docker: $GATE_CONTAINER reachable (gate rules cleared)"
    ;;
  milter-status)
    if _ipt -S OUTPUT 2>/dev/null | grep -qF -- "--comment $COMMENT"; then
      echo "stopped"; exit 1
    fi
    echo "running"; exit 0
    ;;
  hold-set|hold-clear|hold-status)
    # Local transport: the hold is the file lib/ops.sh manages from
    # lib/gate.sh itself; no watchdog remains to coordinate with.
    echo "gate-ctl-docker: $1 not applicable (local transport)"; exit 0
    ;;
  *) echo "usage: gate-ctl-docker.sh stop-milter|start-milter|milter-status" >&2; exit 64 ;;
esac

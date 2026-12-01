#!/usr/bin/env bash
# SuzuMail production write isolation — network layer (used by
# upgrade.sh; see GPT P2 review P2-05-R1).
#
# Why this exists: the frozen upgrade flow (M-19) requires that
# during isolated verification NO production write can reach the
# stack, and that this isolation is independent of the AV milter's
# process state. The old flow relied on the milter gate (a process
# inside the ClamAV container) plus an operator assumption about
# host firewalls. This library makes the isolation a real, scripted,
# verified mechanism:
#
#   isolation_on   installs an nftables table `inet suzumail_ops`
#                  that DROPs inbound TCP to the mail ports
#                  (25/465/587/993/443/4190) destined to the
#                  configured public addresses, except from the
#                  allowlist (loopback + management CIDRs). Sender
#                  MTAs see a timeout and queue/retry — nothing is
#                  accepted, nothing bounces, nothing is lost.
#                  The filter sits at PREROUTING priority -150 —
#                  after conntrack (-200), BEFORE Docker's dstnat
#                  (-100). This placement is load-bearing: published
#                  container ports are DNAT'd at -100, after which
#                  the destination is the container IP and the
#                  traffic traverses FORWARD, never INPUT — an
#                  input-chain drop silently never fires for
#                  containerized services (proven in the P2 sim:
#                  external probe connected straight through an
#                  input-chain table).
#   isolation_off  removes the table completely.
#   isolation_verify <external-probe-cmd> <local-probe-cmd>
#                  runs both probes and succeeds only if the
#                  external one FAILS to connect and the local one
#                  SUCCEEDS. Isolation is never assumed, only proven.
#
# Properties:
#   * Independent of any container/process state: killing or
#     restarting the milter, Stalwart or the watchdog cannot release
#     it. Only isolation_off (or host reboot — the table is not
#     persistent, and upgrade.sh treats a missing table mid-run as
#     an abort condition, never as success) removes it.
#   * Scoped by destination address: rules match ONLY the mail
#     host's own public address(es). On a dedicated mail host that
#     is the host's public IP; co-hosted unrelated services on other
#     addresses are untouched.
#   * State is recorded in state/isolation.json so other tools (and
#     the operator) can see that isolation is held, by whom, since
#     when. The watchdog never touches this state.
#   * Generation binding (GPT P2 review round 3, P2-05-R1-R1-R1):
#     every activation embeds a random nonce IN THE RULESET ITSELF
#     (an `szgen-<nonce>` comment on the drop rules). The state
#     JSON is only a mirror. Continuity checks read the nonce back
#     out of the LIVE rules (`nft list table`): a table that was
#     deleted and re-created — even inside the same boot, even by
#     isolation_on itself — carries a different generation and is
#     NOT the isolation the run established. A legacy table with
#     no marker carries no generation at all, which the gate
#     treats as unprovable, never as continuous.
#   * Observed isolation breaks are appended to
#     state/isolation-breaks.jsonl (audit trail + the upgrade
#     gate's "known break" input). Recording is one-way: nothing
#     in this library ever removes a break record.
#
# Environment:
#   OPS_PUBLIC_ADDRS   space-separated destination IPs to protect
#                      (default: the sim/test address must be set
#                      explicitly; production sets the VPS public IP)
#   OPS_ALLOW_CIDRS    space-separated source CIDRs always allowed
#                      (default: "127.0.0.0/8 ::1/128")
#   OPS_MAIL_PORTS     default "25 465 587 993 443 4190"
#   SUZUMAIL_HOME      deploy root (for the state file)

: "${SUZUMAIL_HOME:?SUZUMAIL_HOME must be set before sourcing isolation.sh}"
OPS_MAIL_PORTS="${OPS_MAIL_PORTS:-25 465 587 993 443 4190}"
OPS_ALLOW_CIDRS="${OPS_ALLOW_CIDRS:-127.0.0.0/8 ::1/128}"
ISOLATION_STATE="$SUZUMAIL_HOME/state/isolation.json"
NFT_TABLE_FAMILY="inet"
NFT_TABLE_NAME="suzumail_ops"

isolation_boot_id() {
  # Kernel boot identifier: changes on every host boot. Recorded in
  # the isolation state at activation time so a later checker can
  # prove the nft table it sees is the SAME activation, not a
  # table re-created (or a state file left behind) after a reboot
  # (GPT P2 review round 2, P2-05-R1-R1: table existence alone
  # proves nothing about continuity).
  cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo "unknown"
}

_iso_state_write() {
  mkdir -p "$(dirname "$ISOLATION_STATE")"
  python3 - "$ISOLATION_STATE" "$1" "${2:-}" "${3:-}" <<'PYEOF'
import json, sys, time
path, isolated, by, nonce = sys.argv[1], sys.argv[2] == "true", sys.argv[3], sys.argv[4]
try:
    boot_id = open("/proc/sys/kernel/random/boot_id").read().strip()
except OSError:
    boot_id = "unknown"
st = {"isolated": isolated, "by": by, "pid": None,
      "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
      "boot_id": boot_id, "nonce": nonce}
import os
st["addrs"] = os.environ.get("OPS_PUBLIC_ADDRS", "")
json.dump(st, open(path, "w"))
print(f"[isolation] state: isolated={isolated} boot_id={boot_id} nonce={nonce[:8]}")
PYEOF
}

isolation_nonce() {
  # The nonce recorded in the current isolation state file ("" if
  # none / unreadable). This is the MIRROR value; the authoritative
  # generation is the one embedded in the live rules —
  # isolation_nonce_actual().
  python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get("nonce",""))
except Exception: print("")' "$ISOLATION_STATE" 2>/dev/null || echo ""
}

isolation_nonce_actual() {
  # The generation nonce embedded in the LIVE nft ruleset (an
  # `szgen-<nonce>` comment on the drop rules), or "" when the
  # table is missing or carries no marker. This — not the state
  # JSON — is what continuity is proven against: deleting and
  # re-creating the table necessarily changes or loses it.
  nft list table $NFT_TABLE_FAMILY $NFT_TABLE_NAME 2>/dev/null \
    | grep -o 'szgen-[0-9a-f]*' | head -n 1 | sed 's/^szgen-//' || true
}

ISOLATION_BREAKS_FILE="$SUZUMAIL_HOME/state/isolation-breaks.jsonl"

isolation_record_break() {
  # $1 = reason, $2 = run_id (optional). Append-only audit record
  # of an OBSERVED isolation discontinuity (table missing while
  # state claimed isolation, generation mismatch, a failed
  # verification probe). The upgrade auto-rollback gate treats a
  # recorded break for its run as an absolute bar: once a break
  # is known, continuity can never be re-argued from live facts.
  mkdir -p "$(dirname "$ISOLATION_BREAKS_FILE")"
  python3 - "$ISOLATION_BREAKS_FILE" "$1" "${2:-}" <<'PYEOF'
import json, subprocess, sys, time
path, reason, run_id = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    boot_id = open("/proc/sys/kernel/random/boot_id").read().strip()
except OSError:
    boot_id = "unknown"
nonce = ""
try:
    out = subprocess.run(["nft", "list", "table", "inet", "suzumail_ops"],
                         capture_output=True, text=True, timeout=10).stdout
    import re
    m = re.search(r"szgen-([0-9a-f]*)", out)
    nonce = m.group(1) if m else ""
except Exception:
    pass
rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
       "boot_id": boot_id, "nonce_actual": nonce,
       "reason": reason, "run_id": run_id}
with open(path, "a") as fh:
    fh.write(json.dumps(rec) + "\n")
print(f"[isolation] BREAK recorded: {reason}")
PYEOF
}

isolation_break_recorded_for() {
  # $1 = run_id. Returns 0 when the breaks log holds any record
  # tagged with this run.
  [ -n "${1:-}" ] && [ -f "$ISOLATION_BREAKS_FILE" ] \
    && grep -q "\"run_id\": \"$1\"" "$ISOLATION_BREAKS_FILE"
}

isolation_continuity_ok() {
  # $1 = boot_id recorded when isolation was established for the
  # operation now being checked, $2 = nonce recorded at the same
  # moment. Returns 0 only when ALL hold: the nft table exists,
  # the state file says isolated, the state file's boot_id equals
  # BOTH the recorded boot_id and the host's current boot_id, and
  # the generation embedded in the LIVE rules equals BOTH the
  # recorded nonce and the state file's nonce. A missing/empty
  # recorded nonce fails: under the generation-binding rules a
  # continuity claim without a generation is unprovable. Any
  # doubt -> nonzero (conservative).
  local expected_boot="$1" expected_nonce="${2:-}"
  [ -n "$expected_boot" ] || return 1
  [ -n "$expected_nonce" ] || return 1
  isolation_active || return 1
  local cur_boot state_boot
  cur_boot="$(isolation_boot_id)"
  state_boot="$(python3 -c 'import json,sys
try:
    st = json.load(open(sys.argv[1]))
    print(st.get("boot_id","") if st.get("isolated") else "")
except Exception: print("")' "$ISOLATION_STATE" 2>/dev/null || echo "")"
  [ -n "$state_boot" ] || return 1
  [ "$state_boot" = "$cur_boot" ] || return 1
  [ "$state_boot" = "$expected_boot" ] || return 1
  [ "$(isolation_nonce)" = "$expected_nonce" ] || return 1
  [ "$(isolation_nonce_actual)" = "$expected_nonce" ] || return 1
  return 0
}

isolation_active() {
  nft list table $NFT_TABLE_FAMILY $NFT_TABLE_NAME >/dev/null 2>&1
}

isolation_on() {
  # $1 = holder label (e.g. upgrade run id)
  [ -n "${OPS_PUBLIC_ADDRS:-}" ] \
    || { echo "[isolation] OPS_PUBLIC_ADDRS not set — refusing to guess" >&2; return 2; }
  if isolation_active; then
    # A table is already there. Its generation is whatever the
    # LIVE rules carry — sync the state mirror to the actual
    # nonce ("" for a legacy table with no marker, which makes
    # continuity unprovable downstream, by design). Never claim
    # a fresh generation for a table this call did not create.
    local actual
    actual="$(isolation_nonce_actual)"
    _iso_state_write true "${1:-manual}" "$actual"
    echo "[isolation] table already present (held, generation ${actual:-none}); treating as active" >&2
    return 0
  fi
  # Fresh activation: mint the generation nonce FIRST and embed
  # it in the ruleset itself (comment on every drop rule), then
  # read it back from the live rules before recording it — the
  # state file only ever mirrors what the rules provably carry.
  local nonce
  nonce="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  local ports_nft allow_rules="" addr_rules="" a c
  ports_nft="$(echo $OPS_MAIL_PORTS | tr ' ' ',')"
  for c in $OPS_ALLOW_CIDRS; do
    allow_rules="$allow_rules      ip saddr $c accept
"
  done
  # IPv6 allow entries use ip6 saddr; split by colon presence.
  allow_rules=""
  for c in $OPS_ALLOW_CIDRS; do
    case "$c" in
      *:*) allow_rules="$allow_rules      ip6 saddr $c accept
" ;;
      *)   allow_rules="$allow_rules      ip saddr $c accept
" ;;
    esac
  done
  for a in $OPS_PUBLIC_ADDRS; do
    case "$a" in
      *:*) addr_rules="$addr_rules      ip6 daddr $a tcp dport { $ports_nft } drop comment \"szgen-$nonce\"
" ;;
      *)   addr_rules="$addr_rules      ip daddr $a tcp dport { $ports_nft } drop comment \"szgen-$nonce\"
" ;;
    esac
  done
  nft -f - <<EOF
table $NFT_TABLE_FAMILY $NFT_TABLE_NAME {
  chain prerouting {
    type filter hook prerouting priority -150; policy accept;
$allow_rules$addr_rules  }
}
EOF
  isolation_active \
    || { echo "[isolation] FAILED to install nft table" >&2; return 1; }
  local actual
  actual="$(isolation_nonce_actual)"
  if [ "$actual" != "$nonce" ]; then
    echo "[isolation] FAILED: generation marker not readable in live rules (got '${actual}')" >&2
    nft delete table $NFT_TABLE_FAMILY $NFT_TABLE_NAME 2>/dev/null || true
    return 1
  fi
  _iso_state_write true "${1:-manual}" "$actual"
  echo "[isolation] ON: mail ports {$ports_nft} to {${OPS_PUBLIC_ADDRS}} dropped except allowlist {$OPS_ALLOW_CIDRS} (generation ${actual:0:8})"
}

isolation_off() {
  if isolation_active; then
    nft delete table $NFT_TABLE_FAMILY $NFT_TABLE_NAME \
      || { echo "[isolation] FAILED to delete nft table" >&2; return 1; }
  fi
  _iso_state_write false ""
  echo "[isolation] OFF"
}

isolation_verify() {
  # $1 = external probe command (must FAIL to connect),
  # $2 = local probe command (must SUCCEED).
  # Returns 0 only when external is blocked AND local works AND the
  # table is actually present.
  isolation_active || { echo "[isolation] verify: nft table missing" >&2; return 1; }
  if eval "$1" >/dev/null 2>&1; then
    echo "[isolation] verify FAILED: external probe CONNECTED" >&2
    return 1
  fi
  echo "[isolation] verify: external probe blocked (expected)"
  if ! eval "$2" >/dev/null 2>&1; then
    echo "[isolation] verify FAILED: local/management probe did not connect" >&2
    return 1
  fi
  echo "[isolation] verify: local/management probe OK — isolation proven"
}

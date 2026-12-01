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

_iso_state_write() {
  mkdir -p "$(dirname "$ISOLATION_STATE")"
  printf '{"isolated": %s, "by": "%s", "pid": %s, "since": "%s", "addrs": "%s"}\n' \
    "$1" "${2:-}" "$$" "$(date +%Y-%m-%dT%H:%M:%S%z)" "${OPS_PUBLIC_ADDRS:-}" \
    > "$ISOLATION_STATE"
}

isolation_active() {
  nft list table $NFT_TABLE_FAMILY $NFT_TABLE_NAME >/dev/null 2>&1
}

isolation_on() {
  # $1 = holder label (e.g. upgrade run id)
  [ -n "${OPS_PUBLIC_ADDRS:-}" ] \
    || { echo "[isolation] OPS_PUBLIC_ADDRS not set — refusing to guess" >&2; return 2; }
  if isolation_active; then
    echo "[isolation] table already present (held); treating as active" >&2
    return 0
  fi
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
      *:*) addr_rules="$addr_rules      ip6 daddr $a tcp dport { $ports_nft } drop
" ;;
      *)   addr_rules="$addr_rules      ip daddr $a tcp dport { $ports_nft } drop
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
  _iso_state_write true "${1:-manual}"
  echo "[isolation] ON: mail ports {$ports_nft} to {${OPS_PUBLIC_ADDRS}} dropped except allowlist {$OPS_ALLOW_CIDRS}"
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

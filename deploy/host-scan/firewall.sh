#!/usr/bin/env bash
# Scan-host firewall for the ClamAV service ports (7357 milter,
# 3310 INSTREAM) — defense in depth behind the WireGuard-address
# port binding in docker-compose.yml (GPT P2 review round 2,
# P2-06-R1-R1 item B).
#
# The compose binding already ensures the published ports exist
# only on the WireGuard address. This nftables table covers the
# rest of the space: any packet to 7357/3310 that arrives on a
# non-WireGuard interface — e.g. a future container accidentally
# run with host networking, or a manual port publish — is dropped
# in the FORWARD chain (published-port traffic is DNAT'd and
# traverses FORWARD, not INPUT; an INPUT-only rule would silently
# never fire, the same lesson as lib/isolation.sh) and in INPUT
# for host-local listeners.
#
# Usage:
#   WG_IFACE=wg0 ./firewall.sh apply     install the table
#   ./firewall.sh remove                 remove the table
#   ./firewall.sh check                  syntax-check only (no load)
# Environment: WG_IFACE (default wg0), SCAN_PORTS (default "7357 3310")
set -euo pipefail

WG_IFACE="${WG_IFACE:-wg0}"
SCAN_PORTS="${SCAN_PORTS:-7357 3310}"
PORTS_NFT="$(echo $SCAN_PORTS | tr ' ' ',')"

ruleset() {
  cat <<EOF
table inet suzumail_scan {
  chain forward {
    type filter hook forward priority -10; policy accept;
    iifname != "$WG_IFACE" tcp dport { $PORTS_NFT } drop
  }
  chain input {
    type filter hook input priority -10; policy accept;
    iifname != "$WG_IFACE" tcp dport { $PORTS_NFT } drop
  }
}
EOF
}

case "${1:-}" in
  check)
    ruleset | nft -c -f -
    echo "[scan-firewall] ruleset syntax OK (wg iface: $WG_IFACE, ports: $PORTS_NFT)"
    ;;
  apply)
    nft delete table inet suzumail_scan 2>/dev/null || true
    ruleset | nft -f -
    echo "[scan-firewall] applied: tcp {$PORTS_NFT} dropped on every interface except $WG_IFACE"
    ;;
  remove)
    nft delete table inet suzumail_scan
    echo "[scan-firewall] table removed"
    ;;
  *)
    echo "usage: firewall.sh apply|remove|check" >&2
    exit 64
    ;;
esac

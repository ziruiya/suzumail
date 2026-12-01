# WireGuard — MAIL host side. Install as /etc/wireguard/wg0.conf
# (mode 600). Generate keys with `wg genkey`; exchange PUBLIC keys
# only. Addresses are the link identities used across deploy/:
# scan host = 10.8.0.1, mail host = 10.8.0.2.
[Interface]
Address = 10.8.0.2/24
PrivateKey = <MAIL-HOST PRIVATE KEY>
# No ListenPort needed on the initiator side; keep the tunnel
# alive across NAT with PersistentKeepalive on the peer.

[Peer]
# Scan host (UMIDORI)
PublicKey = <SCAN-HOST PUBLIC KEY>
Endpoint = <SCAN-HOST PUBLIC ENDPOINT>:51820
AllowedIPs = 10.8.0.1/32
PersistentKeepalive = 25

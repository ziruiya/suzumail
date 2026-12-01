# WireGuard — SCAN host side (UMIDORI). Install as
# /etc/wireguard/wg0.conf (mode 600). The scan services
# (clamav-milter 7357, clamd 3310) and sshd bind to 10.8.0.1 only;
# they exist on no other interface.
[Interface]
Address = 10.8.0.1/24
PrivateKey = <SCAN-HOST PRIVATE KEY>
ListenPort = 51820

[Peer]
# Mail host (VPS)
PublicKey = <MAIL-HOST PUBLIC KEY>
AllowedIPs = 10.8.0.2/32

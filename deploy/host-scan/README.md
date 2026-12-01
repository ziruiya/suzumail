# Scan host (UMIDORI)

The ClamAV half of the dual-host deployment (P0 determination
D2). Runs the realtime milter scanner and the storage-scan
engine, the signature watchdog + dead-man switch (host systemd,
`../clamav-watchdog/`), the remote gate endpoint
(`gate-ctl.sh`, driven from the mail host over SSH), and the
offsite restic repository that the mail host's backups land in.

Resource budget (caps): clamav 2560MiB + clamav-scan 2560MiB —
each sized above the measured ~1.80GiB signature-reload peak
(P0 batch3) — on a 32GB host shared with other projects.

Nothing here publishes a public port. The services exist only on
the private link (WireGuard, `../link/`): milter 7357, clamd
3310, sshd for gate/backup identities. The two scan ports are
published by compose ONLY on the host's WireGuard address
(`${SCAN_WG_ADDR}`, default 10.8.0.1) — a container on a bridge
does not appear on the WG address by itself; the explicit bind
is the mechanism, and `firewall.sh` (nftables, `check` mode =
syntax-only) adds a second layer that drops 7357/3310 arriving
on any non-WG interface. If the link or this host
is down, the mail host tempfails inbound mail (451) — see
`../link/LINK.md` for the failure matrix.

Access notes for the link identities (the simulation caught
both of these the hard way): the gate user (forced-command
`gate-ctl.sh`) must be able to WRITE the AV state directory
(`/var/lib/suzumail-av` — it records the gate hold) and reach
the Docker socket (it stops/starts the milter inside the
clamav container); the avsync user needs READ access to
`av-state.json` in the same directory.

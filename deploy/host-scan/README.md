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
3310, sshd for gate/backup identities. If the link or this host
is down, the mail host tempfails inbound mail (451) — see
`../link/LINK.md` for the failure matrix.

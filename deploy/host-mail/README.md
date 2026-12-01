# Mail host (the 2GB-class VPS)

One half of the dual-host deployment (P0 determination D2; the
other half is `../host-scan/` on UMIDORI, joined by
`../link/`).

Layout on this host (the deploy root = SUZUMAIL_HOME for all
tools; `install.sh` copies this directory's compose to the deploy
root as `docker-compose.yml`):

```
docker-compose.yml     (this directory's compose, copied to root)
stalwart/etc, stalwart/data
bulwark/data, certs/
storage-scanner.json
state/                 (av hold, scanner, backup status, ops lock)
snapshots are NOT kept here — the restic repository is offsite
```

The tools in `../backup/`, `../restore/`, `../upgrade/`,
`../config/`, `../lib/` run on this host against this layout.
Their remote operations (AV gate, backup repository) cross the
link: gate via `GATE_TRANSPORT=ssh` to the scan host's
`gate-ctl.sh`, backup via the sftp restic repository.

AV state on this host is a REPLICA. `av-state-sync.sh` +
`suzumail-av-state-sync.service`/`.timer` (in this directory,
60s cadence) pull the scan host watchdog's `av-state.json` over
the link (read-only `suzumail-avsync` identity) into
`state/av/av-state.json` — the file the storage scanner reads —
and record each attempt in `state/av/av-state-sync.json`.
A failed pull keeps the previous replica; once its heartbeat
is older than the scanner's `av_state_max_age_s` (600s) the
scanner treats AV state as unknown and defers storage-entry
scanning. There is no path by which a dead link leaves the
scanner believing scans are healthy.

Resource budget (caps): stalwart 1280 + bulwark 256 +
attachlimit 128 + storage-scanner 192 + proxy 64 = **1920MiB**,
inside the 2048MiB host class with the OS and Docker overhead
accounted by the frozen limits table (Stalwart's own measured
peak RSS at this envelope was 867MiB in P0 batch2).

Before first start: `../candidate/` for the image pin,
`../DEPLOY-CHECKLIST.md` for the go-live gates (certificate
trust, offline first-run guidance, DNS on the owner's go only).

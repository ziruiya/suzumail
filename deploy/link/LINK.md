# The private link (mail host <-> scan host)

P0 determination D2 puts ClamAV on UMIDORI and the mail stack on
the small VPS. The two hosts are joined by a private link with
exactly three consumers:

| Flow | From -> To | Protocol | Port |
|---|---|---|---|
| Realtime AV scanning | Stalwart (mail host) -> clamav-milter (scan host) | milter | 7357 |
| Storage-entry scanning | storage-scanner (mail host) -> clamd (scan host) | INSTREAM | 3310 |
| Gate control | backup/upgrade (mail host) -> gate-ctl (scan host) | SSH | 22 (link address only) |
| AV state replica | av-state-sync (mail host) <- watchdog state (scan host) | SCP pull | 22 (link address only) |
| Backup transport | backup.sh (mail host) -> restic repository (scan host) | SFTP | 22 (link address only) |

## Form and authentication

- **WireGuard** is the link (templates: `wg-mail.conf.tpl`,
  `wg-scan.conf.tpl`). Each host has exactly one peer — the other
  host — pinned by public key. WireGuard's cryptokey routing is
  the authentication: a packet from the link address range
  (10.8.0.0/24) can only originate from the key holder.
- The scan services bind **only** to the link address on the scan
  host (10.8.0.1) and the mail host's firewall accepts the link
  range only on the wg interface. The milter and clamd ports exist
  on no public interface, on either host.
- SSH over the link (gate control, backup SFTP) uses dedicated
  key pairs, separate from operator keys: the mail host's backup
  identity can write only the restic repository path (sftp-only
  account), and the gate identity can run only gate-ctl.sh
  (forced command). gate-ctl.sh re-dispatches on
  `SSH_ORIGINAL_COMMAND` — under a forced command sshd passes
  no argv, so the subcommand arrives there; both invocation
  forms (direct and forced) behave identically.
- Two state flows ride the link in opposite directions, each
  with a single authoritative source on the scan host:
  the **gate hold** is pushed by the mail host (gate.sh ssh
  transport → gate-ctl `hold-set`/`hold-clear`) and takes
  effect in the scan host's watchdog; **av-state** is pulled
  by the mail host (`av-state-sync.sh`, read-only identity,
  60s timer) into a local replica the storage scanner reads.
  The scan-side accounts need real permissions to match: the
  gate user must be able to write the AV state directory and
  reach the Docker socket (it stops/starts the milter), and
  the avsync user needs read access to `av-state.json`.

## Failure behavior (fail-closed, by construction)

| Failure | Effect | Why nothing is lost |
|---|---|---|
| Link down / scan host down | Stalwart's AV milter object cannot connect -> `OnFail Defer` + `tempFailOnError=true` -> SMTP DATA gets **451** | Sender MTAs queue and retry; no mail is accepted unscanned, none bounces |
| Signatures stale > 72h | Watchdog (scan host) stops the milter -> same 451 path | Same as above; storage-entry mail is deferred by the scanner and rescanned first on recovery |
| Watchdog dead | Dead-man switch stops the milter -> same 451 path | Same as above |
| Gate closed (backup window) | gate-ctl stops the milter remotely -> 451, then services stop on the mail host | Stop-write window semantics (M-19) |
| Link flaps during DATA | Milter error mid-stage -> tempfail (451) | Sender retries the whole message |

There is no configuration in which mail is accepted without the
AV milter answering: the fail-open combination
(`tempFailOnError=false`) is a frozen non-goal (P1 review).

## Simulation form

On one physical host (the UMIDORI test bench) the link is a
dedicated Docker bridge (`suzumail-link`) shared by the two
compose projects as an external network; containers address each
other by the same names the settings manifest already uses
(`clamav`). "Link down" is simulated by disconnecting the mail
host's stalwart container from the bridge. The failure semantics
above were verified in exactly this form (P2 rework evidence);
WireGuard itself is a deployment-stage instantiation of the same
topology, with the same addresses (10.8.0.1 scan / 10.8.0.2 mail)
replacing bridge IPs.

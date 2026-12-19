SuzuMail brand deploy backup — 2026-12-03 (pre-deploy snapshot)
Contents:
- docker-compose.yml / env.snapshot (.env, root-only): compose + pins as running BEFORE the brand deploy (stalwart suzumail/stalwart:1.2.0-suzu.1 via CANDIDATE_IMAGE, bulwark suzumail/bulwark:1.22.1-suzu.1 literal).
- Caddyfile: proxy routes as running (mail.nopei.com -> bulwark, inbound.nopei.com -> stalwart).
- stalwart-etc/: full copy of deploy/stalwart/etc (config.json etc).
- bulwark-data/: full copy of deploy/bulwark/data.
- docker-inspect-before.json / docker-images-before.txt / docker-ps-before.txt: runtime state before.
- candidate-pin-before.txt: CANDIDATE_IMAGE line before.
Mail data (stalwart/data) is NOT in this dir: it is covered by the restic snapshot upgrade.sh takes during its run (tag upgrade-<runid>) plus the scheduled restic backups.
Rollback: pre-commit -> upgrade.sh automatic rollback. Post-commit -> incident procedure only (RUNBOOK sec.3); restore compose/.env from this dir + restic snapshot from the upgrade run.

DEPLOY OUTCOME (2026-12-03, brand deploy batch):
- Stalwart: upgrade.sh run 20261203-041511 COMMITTED; restic snapshot 86f098e3dde4a4f902d4b9a2d4a68de56d0349e3e90df00d4e545b8d76f7efba (pre-upgrade data+etc+compose). Earlier runs: 20261203-040904 aborted pre-snapshot (default ext probe vantage invalid on this host; recovered manually, no changes), 20261203-041134 rolled back automatically (baseline proof tripped by CANDIDATE_IMAGE leaked into process env by the operator sourcing .env; data restored whole-directory from snapshot b60af351...). Post-commit unconditional rollback is FORBIDDEN by the frozen upgrade contract; the snapshots above are incident-procedure material only.
- Bulwark: compose image line -> suzumail/bulwark:1.22.1-suzu.2 (id 4ad43e1e...); compose also gained PWA_THEME_COLOR=#F39800 and PWA_BACKGROUND_COLOR=#C9D6E4 env on the bulwark service (per overlay README production form; without them the served manifest background/meta theme stay upstream white).
- WebAdmin: x:Application jrkmesowaaab resourceUrl -> file:///etc/stalwart/webui-suzumail-20261203.zip (host: deploy/stalwart/etc/webui-suzumail-20261203.zip, sha256 332cd12c...), description "SuzuMail Admin". Served bundle byte-identical to the zip entry (sha256 1257030f...).
- x:Http hotfix values verified byte-identical before/after (x-http-before.json / x-http-after.json in this dir).
- Temporary STALWART_RECOVERY_ADMIN was enabled for the deploy and REMOVED afterwards (verified 401). Test accounts brandtest1/brandtest2 created for verification and DESTROYED afterwards.

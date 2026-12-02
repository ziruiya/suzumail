# The candidate image (what production actually runs)

M-20 sign-off (GPT, P0) covers exactly one statement: this tree
builds a community-edition Stalwart with the same capability
surface as upstream's community build (`/api/schema` sha256
identical, JMAP capability set identical — p0-build-fix.md).
Production must therefore run an image built from THIS tree, not
the upstream-published image (GPT P2 review P2-06-R1).

## Current candidate (BRAND-04c, PENDING_TECHNICAL_REVIEW)

BRAND-04c (2026-12-03) is an incremental rebuild of the BRAND-04a
candidate with the second round of contract SUZUMAIL-BRAND-V1.0
table-F server-side brand strings fixed in source — the protocol
greeting family that BRAND-04a's isolated-instance verification
found still carrying the upstream name (IMAP greeting + ID
response name/vendor with the upstream support-url removed, IMAP
BYE, POP3 greeting + farewells, ManageSieve greeting +
IMPLEMENTATION + farewell, JMAP sieve capability implementation
`SuzuMail v1.0.0`, OIDC user-agent literal — 10 files, display
strings only, no logic change; the `Capability::Stalwart` enum
and `urn:stalwart:jmap` protocol identifiers are unchanged).
Source identity for this batch =
`logs/brand04c-source-manifest.sha256` on the build host (10-file
sha256 manifest, also copied to `/root/suzumail-candidate/`),
on top of the BRAND-01 + BRAND-04a manifests.

| Field | Value |
|---|---|
| Source tree | ziruiya/suzumail @ `79295dc49f25d923b909542b7a2b118d10cbac8f` (main; baseline `433b84c5` + BRAND-01 branding diff + BRAND-04a table-F diff + BRAND-04c greeting-family diff, pushed 2026-12-03 as commits `ee528b13` + `79295dc4`; changed-file sha256 manifests kept with the build evidence on the build host, `logs/brand01-source-manifest.sha256` + `logs/brand04a-source-manifest.sha256` + `logs/brand04c-source-manifest.sha256`) |
| Binary | `stalwart-brand04c-community`, sha256 `91e7abb4682074cb96f1d2411072782df7285b6f4316a88b9c90382c227def70` |
| Image | `suzumail/stalwart:1.2.0-suzu.2`, id sha256 `0d78c3eea50a84a99d0d7fc51491afefdd067fc0d9ac9bd705c9fed5e5e4177d` (local-only, `CANDIDATE_DEPLOYABLE=false` — no registry push) |
| Layout base | upstream image `stalwartlabs/stalwart@sha256:79ea09d2…` with `/usr/local/bin/stalwart` replaced by the tree-built binary |
| Status | TECHNICAL_REVIEW: APPROVED_WITH_CONDITIONS (GPT re-review 2026-12-03, brand mustfixes M-01–M-06 all CLOSED, DEPLOYABLE: TRUE; deployment NOT_AUTHORIZED, separate dispatch) — not deployed anywhere; isolated-instance verification passed 2026-12-03 (fresh bootstrap at `/root/suzumail-brand04c-verify`, data retained, instance removed): SMTP greeting `SuzuMail ESMTP`, IMAP greeting `SuzuMail IMAP4rev2 at your service.` + ID response name/vendor `SuzuMail` with no upstream URL, POP3 greeting `SuzuMail POP3 at your service.`, ManageSieve greeting + `IMPLEMENTATION "SuzuMail ManageSieve"`, JMAP sieve capability implementation `SuzuMail v1.0.0`, inbound Received header `(SuzuMail SMTP)`, login page 200 / `lang="zh-CN"` / SuzuMail bundle. Test-stack data stores created by the upstream (SEL) edition cannot be opened by this community binary (verified 2026-12-02), so any future swap needs an edition-migration plan |

BRAND rework batch (2026-12-03, GPT technical-review mustfixes
M-01–M-06): the Stalwart binary and image above are **unchanged**.
Only the WebAdmin bundle was rebuilt — `deploy/webadmin-custom/
webui.zip` sha256 `b3f51271…` → `332cd12c…` (schema dictionary
expanded to full coverage + server-error localization; identity
record in `deploy/webadmin-custom/README.md`, coverage in
`deploy/webadmin-custom/i18n/COVERAGE.md`). All six mustfixes were
verified on an isolated instance running this exact binary/image
plus the new bundle; evidence in the deploy research record
`brand-rework-evidence-20261203.md`. GPT re-review (2026-12-03,
MARKER SUZUMAIL-BRAND-REWORK-REVIEW-20261203-M1):
TECHNICAL_REVIEW: APPROVED_WITH_CONDITIONS — all six mustfixes
CLOSED, MUSTFIX_COUNT: 0, DEPLOYABLE: TRUE. Deployment itself is
NOT_AUTHORIZED by that verdict (separate dispatch), and final
product sign-off waits on post-deploy conditions C-01–C-04.

Previous candidate (BRAND-04a): binary `stalwart-brand04a-community`
sha256 `bbf3b44386a7be4c3e077cd98cff866ce2c8f7987f477d1591fbc0139974f18e`,
image `suzumail/stalwart:1.2.0-suzu.2` id sha256
`66a1bdeb288439ca8a4c2b5a257651fe571d93c4a9446036be449c8bf61c2789`
(replaced by the BRAND-04c image above under the same tag).

Previous candidate (BRAND-01): binary `stalwart-brand01-community`
sha256 `1ad94369b9be6ffb76d5820ca1c820bc76923ddd8dac1f6fd9d5072828923ab2`,
image `suzumail/stalwart:1.2.0-suzu.2` id sha256
`898be0837ab2aca21b515e7ebaa6f5e665a1fb5383a04ea848b3b7967b55ba57`
(replaced by the BRAND-04a image above under the same tag).

Previous candidate (P2 rework): binary `stalwart-ours-fixed-community`
sha256 `714ec3256c78b53dc374749cdd66428393ef108b45b59d08e71dd99f2201c842`,
image `suzumail/stalwart:1.2.0-suzu.1` id sha256
`58f4a5a066970c319fd48fc193429218003aeb6e6652ef9e509ce3e3b2c56c83`.

`build-candidate.sh` reproduces the image from a tree-built
binary and rewrites `candidate-image.env`; the mail-host `.env`
takes `CANDIDATE_IMAGE` from that file. Rebuilds for future
versions follow the same chain: source commit + binary sha256 +
image identity are recorded every time, so any running stack
can be traced back to the exact reviewed source.

## Binding rules (P2 rework round 2, P2-06-R1-R1 item D)

Two different identifiers are recorded, and they are not
interchangeable:

- **Image ID** (`CANDIDATE_IMAGE_ID`) — the build host's LOCAL
  content identifier. Meaningful only on that host; it is not
  a deployable reference.
- **Manifest digest** (`CANDIDATE_MANIFEST_DIGEST`) — the
  digest the registry serves for the pushed manifest, read
  back from the pushed reference's RepoDigests entry FOR THIS
  REGISTRY (never index 0 verbatim: a RepoDigests list can
  start with the base image's registry entry). The deployable
  reference is `CANDIDATE_IMAGE=<registry>/suzumail/stalwart@<manifest digest>`,
  and `CANDIDATE_DEPLOYABLE=true` is recorded only when a push
  actually produced one. Without a registry the build records
  `deployable=false` and the tag form — a local-only artifact
  that production must not consume.

The build inputs are BOUND, not optional: `SOURCE_COMMIT`
(the reviewed source commit the binary was built from) and
`EXPECTED_BINARY_SHA256` (the full sha256 of the reviewed
binary) are both required — the build aborts if either is
missing, if the binary's actual hash differs, or (when run in
a git checkout) if the checkout HEAD is not `SOURCE_COMMIT`.
An upgrade consumes exactly this chain: `upgrade.sh` persists
the deployed digest reference into the production `.env`
(`CANDIDATE_IMAGE`), so the running stack, the `.env`, and
this record cannot silently diverge.

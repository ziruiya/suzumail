# The candidate image (what production actually runs)

M-20 sign-off (GPT, P0) covers exactly one statement: this tree
builds a community-edition Stalwart with the same capability
surface as upstream's community build (`/api/schema` sha256
identical, JMAP capability set identical — p0-build-fix.md).
Production must therefore run an image built from THIS tree, not
the upstream-published image (GPT P2 review P2-06-R1).

## Current candidate (as of the P2 rework)

| Field | Value |
|---|---|
| Source tree | ziruiya/suzumail, community build of the fixed tree (build evidence: research/p0-build-fix.md) |
| Binary | `stalwart-ours-fixed-community`, sha256 `714ec3256c78b53dc374749cdd66428393ef108b45b59d08e71dd99f2201c842` |
| Image | `suzumail/stalwart:1.2.0-suzu.1`, id sha256 `58f4a5a066970c319fd48fc193429218003aeb6e6652ef9e509ce3e3b2c56c83` |
| Layout base | upstream image `stalwartlabs/stalwart@sha256:79ea09d2…` with `/usr/local/bin/stalwart` replaced by the tree-built binary |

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

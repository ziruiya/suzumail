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
image id are recorded every time, so any running stack can be
traced back to the exact reviewed source.

Note: the image *id* above is the build host's local identifier.
At deployment the image is pushed to the project's registry (or
transferred as an archive) and the digest read back from the
registry replaces it in `candidate-image.env` — the binding that
matters (source commit + binary sha256) is unchanged by transport.

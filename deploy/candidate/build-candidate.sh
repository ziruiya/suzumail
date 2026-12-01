#!/usr/bin/env bash
# Build the SuzuMail candidate Stalwart image from THIS repository
# tree and pin it for the mail-host compose.
#
# Binding chain (GPT P2 review P2-06-R1 + round 2 P2-06-R1-R1
# item D — the round-1 version left the hash check optional, took
# the "source commit" from whatever HEAD the build host happened
# to sit on, and recorded the LOCAL image id as if it were a
# deployable reference):
#
#   reviewed source commit (SOURCE_COMMIT, REQUIRED — the ziruiya/
#     suzumail commit whose tree the binary was built from; when
#     this script runs inside a git checkout, HEAD must equal it)
#     -> community-feature cargo build (the P0 build procedure:
#        build on the build host, ~77 min at reference speed)
#     -> binary sha256 (EXPECTED_BINARY_SHA256, REQUIRED — a
#        mismatch, or a missing expectation, aborts the build)
#     -> overlay image: upstream image layout with /usr/local/bin/
#        stalwart replaced by the tree-built binary
#     -> distribution: pushed to $REGISTRY; the reference recorded
#        in candidate-image.env is the registry MANIFEST digest
#        (<registry>/suzumail/stalwart:<ver>@sha256:<manifest>),
#        which any host can pull and verify. The local image id is
#        recorded separately (CANDIDATE_IMAGE_ID) for forensics —
#        it is NOT a deployable reference and is never written
#        into CANDIDATE_IMAGE. Without REGISTRY the build still
#        succeeds for local testing but candidate-image.env is
#        marked CANDIDATE_DEPLOYABLE=false and the pin must not be
#        used for a deployment.
#
# The mail-host compose consumes CANDIDATE_IMAGE from its .env;
# upgrade.sh commit persists new pins into that same .env.
# Production never deploys the upstream binary.
#
# Usage:
#   SOURCE_COMMIT=<reviewed commit> \
#   EXPECTED_BINARY_SHA256=<sha256> \
#   REGISTRY=<registry host[:port]> \
#   ./build-candidate.sh /path/to/built/stalwart-binary [version]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BINARY="${1:?usage: build-candidate.sh /path/to/stalwart-binary [version]}"
VERSION="${2:-1.2.0-suzu.1}"
UPSTREAM_IMAGE="${UPSTREAM_IMAGE:-stalwartlabs/stalwart@sha256:79ea09d25baad7e074d8df53db474571c5dc62621298e35e09e9cfd764333ed8}"

[ -f "$BINARY" ] || { echo "binary not found: $BINARY" >&2; exit 1; }

# --- mandatory provenance binding ---------------------------------
[ -n "${SOURCE_COMMIT:-}" ] \
  || { echo "[candidate] ABORT: SOURCE_COMMIT is required (the reviewed source commit this binary was built from)" >&2; exit 1; }
[ -n "${EXPECTED_BINARY_SHA256:-}" ] \
  || { echo "[candidate] ABORT: EXPECTED_BINARY_SHA256 is required (no unverified binaries)" >&2; exit 1; }
# Cross-check when run inside a git checkout of the tree: the
# checkout must sit exactly at the claimed commit. (The build
# host's packaging tree may not be a checkout — then the two
# required attestations above are the binding, and they are
# recorded verbatim in candidate-image.env.)
TREE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
if git -C "$TREE_DIR" rev-parse --git-dir >/dev/null 2>&1; then
  HEAD_COMMIT="$(git -C "$TREE_DIR" rev-parse HEAD)"
  [ "$HEAD_COMMIT" = "$SOURCE_COMMIT" ] \
    || { echo "[candidate] ABORT: tree HEAD ($HEAD_COMMIT) != SOURCE_COMMIT ($SOURCE_COMMIT)" >&2; exit 1; }
  echo "[candidate] source commit cross-checked against tree HEAD: $SOURCE_COMMIT"
fi

BIN_SHA="$(sha256sum "$BINARY" | cut -d' ' -f1)"
echo "[candidate] binary sha256: $BIN_SHA"
[ "$BIN_SHA" = "$EXPECTED_BINARY_SHA256" ] \
  || { echo "[candidate] ABORT: binary sha256 != EXPECTED_BINARY_SHA256" >&2; exit 1; }
echo "[candidate] binary hash matches the reviewed expectation"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cp "$BINARY" "$WORK/stalwart"
cat > "$WORK/Dockerfile" <<EOF
FROM $UPSTREAM_IMAGE
COPY stalwart /usr/local/bin/stalwart
EOF
TAG="suzumail/stalwart:$VERSION"
docker build -t "$TAG" "$WORK" >/dev/null
IMAGE_ID="$(docker image inspect "$TAG" --format '{{.Id}}')"

DEPLOYABLE=false
CANDIDATE_IMAGE="$TAG@$IMAGE_ID"
MANIFEST_DIGEST=""
if [ -n "${REGISTRY:-}" ]; then
  REMOTE="$REGISTRY/suzumail/stalwart:$VERSION"
  docker tag "$TAG" "$REMOTE"
  docker push "$REMOTE" >/dev/null
  # The manifest digest is the reference other hosts pull by; read
  # it back from the registry-facing metadata, never from the
  # local image id. RepoDigests can contain digests from OTHER
  # registries (the layout base's origin registry, e.g.), so the
  # entry for THIS registry must be selected by prefix — taking
  # index 0 verbatim recorded the wrong reference in drills.
  # (RepoDigests are <registry>/<repo>@<digest>: no tag element.)
  MANIFEST_REF="$(docker image inspect "$REMOTE" \
    --format '{{range .RepoDigests}}{{println .}}{{end}}' \
    | grep "^$REGISTRY/suzumail/stalwart@" | head -1 || true)"
  [ -n "$MANIFEST_REF" ] \
    || { echo "[candidate] ABORT: push produced no repo digest for $REMOTE" >&2; exit 1; }
  CANDIDATE_IMAGE="$MANIFEST_REF"
  MANIFEST_DIGEST="${MANIFEST_REF##*@}"
  DEPLOYABLE=true
  echo "[candidate] pushed: $CANDIDATE_IMAGE"
else
  echo "[candidate] WARNING: REGISTRY not set — recording the LOCAL image id; this pin is NOT deployable to another host" >&2
fi

cat > "$SCRIPT_DIR/candidate-image.env" <<EOF
# Generated by build-candidate.sh — do not edit by hand.
CANDIDATE_IMAGE=$CANDIDATE_IMAGE
CANDIDATE_IMAGE_ID=$IMAGE_ID
CANDIDATE_MANIFEST_DIGEST=$MANIFEST_DIGEST
CANDIDATE_DEPLOYABLE=$DEPLOYABLE
CANDIDATE_BINARY_SHA256=$BIN_SHA
CANDIDATE_SOURCE_COMMIT=$SOURCE_COMMIT
CANDIDATE_BUILT_AT=$(date +%Y-%m-%dT%H:%M:%S%z)
EOF
echo "[candidate] image (deployable=$DEPLOYABLE): $CANDIDATE_IMAGE"
echo "[candidate] wrote $SCRIPT_DIR/candidate-image.env"

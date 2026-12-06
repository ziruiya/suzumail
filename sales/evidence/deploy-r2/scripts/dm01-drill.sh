#!/usr/bin/env bash
set -x
BOUND_ID="sha256:35eda33c8e5937515c174a1c0350352cc4f8b71d8c4b6026d04b269e3092ad08"
BOUND_BIN="04c7a7c39d425c4a1dbd3ce00ea33b09dbaf7a7c8d3024f6b963322c518e044a"
SRC="suzumail/stalwart:1.2.0-sales08r6"
REF="127.0.0.1:5000/suzumail/stalwart:1.2.0-sales08r6"
date -Is
docker image inspect "$SRC" --format "SRC_ID={{.Id}}"
ss -ltn | grep ":5000 " && { echo "PORT 5000 BUSY - ABORT"; exit 1; } || echo "port 5000 free"
docker rm -f suzumail-drill-registry >/dev/null 2>&1 || true
docker run -d --name suzumail-drill-registry -p 127.0.0.1:5000:5000 registry:2
sleep 3
curl -s http://127.0.0.1:5000/v2/ && echo " <- registry API up"
docker tag "$SRC" "$REF"
docker push "$REF"
MANIFEST_REF=$(docker image inspect "$REF" --format "{{range .RepoDigests}}{{println .}}{{end}}" | grep "^127.0.0.1:5000/suzumail/stalwart@" | head -1)
echo "MANIFEST_REF=$MANIFEST_REF"
DIGEST="${MANIFEST_REF##*@}"
echo "MANIFEST_DIGEST=$DIGEST"
curl -s http://127.0.0.1:5000/v2/suzumail/stalwart/tags/list; echo
# prove pull-by-digest: drop local refs to the pushed name, pull by digest only
docker rmi "$REF" >/dev/null
docker pull "127.0.0.1:5000/suzumail/stalwart@$DIGEST"
PULLED_ID=$(docker image inspect "127.0.0.1:5000/suzumail/stalwart@$DIGEST" --format "{{.Id}}")
echo "PULLED_ID=$PULLED_ID"
[ "$PULLED_ID" = "$BOUND_ID" ] && echo "IMAGE_ID_MATCH=YES" || echo "IMAGE_ID_MATCH=NO"
BIN_SHA=$(docker run --rm "127.0.0.1:5000/suzumail/stalwart@$DIGEST" sha256sum /usr/local/bin/stalwart | cut -d" " -f1)
echo "PULLED_BINARY_SHA256=$BIN_SHA"
[ "$BIN_SHA" = "$BOUND_BIN" ] && echo "BINARY_SHA_MATCH=YES" || echo "BINARY_SHA_MATCH=NO"
echo "PIN=127.0.0.1:5000/suzumail/stalwart@$DIGEST"
date -Is

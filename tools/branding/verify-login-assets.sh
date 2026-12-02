#!/usr/bin/env bash
# Rebuild the login assets into a scratch copy of the tree and verify
# the committed .min.gz products match byte-for-byte, and that every
# gzip stream decompresses cleanly.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
HT="$ROOT/resources/html-templates"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$WORK/tree/resources" "$WORK/tree/tools"
cp -r "$HT" "$WORK/tree/resources/html-templates"
cp -r "$ROOT/tools/branding" "$WORK/tree/tools/branding"
"$WORK/tree/tools/branding/build-login-assets.sh" >/dev/null

fail=0
for f in ui.js.min.gz ui.css.min.gz login.html.min.gz calendar-rsvp.html.min.gz ui.hash; do
    if ! cmp -s "$HT/$f" "$WORK/tree/resources/html-templates/$f"; then
        echo "[verify] MISMATCH: $f differs from a fresh rebuild" >&2; fail=1
    fi
    case "$f" in
        *.gz) gzip -t "$HT/$f" || { echo "[verify] corrupt gzip: $f" >&2; fail=1; } ;;
    esac
done
[ "$fail" -eq 0 ] && echo "[verify] login assets reproducible: byte-identical, gzip OK"
exit "$fail"

#!/usr/bin/env bash
# SuzuMail BRAND-01: reproducible login-SPA asset pipeline.
#
# Chain: resources/html-templates/{login.html,ui.js,ui.css} sources
#   + resources/html-templates/i18n/{zh-CN,ja,en}.json dictionaries
#   -> dictionary injection into ui.js at the /*__SUZUMAIL_I18N__*/ marker
#   -> pinned minifiers (versions below; do not float)
#   -> deterministic gzip (mtime=0, no stored filename, level 9)
#   -> resources/html-templates/{login.html,ui.js,ui.css}.min.gz
#   -> ui.hash = first 12 hex chars of sha256(minified ui.js bytes
#      concatenated with minified ui.css bytes). The Rust server
#      (crates/http/src/request.rs) asserts the asset prefix
#      "ui-"+hash is exactly 12 hash chars.
#
# Pinned tools (fetched via npx, exact versions):
#   terser 5.31.6, clean-css-cli 5.6.3, html-minifier-terser 7.2.0
set -euo pipefail

TERSER_VERSION=5.31.6
CLEANCSS_VERSION=5.6.3
HTMLMIN_VERSION=7.2.0

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
HT="$ROOT/resources/html-templates"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# 1. Inject dictionaries into a build copy of ui.js.
python3 - "$HT" "$WORK" <<'PYEOF'
import json, sys
ht, work = sys.argv[1], sys.argv[2]
src = open(f"{ht}/ui.js").read()
marker = "/*__SUZUMAIL_I18N__*/null"
assert marker in src, "i18n marker missing in ui.js"
bundle = {}
for loc in ("zh-CN", "ja", "en"):
    bundle[loc] = json.load(open(f"{ht}/i18n/{loc}.json"))
injected = src.replace(marker, json.dumps(bundle, ensure_ascii=False, separators=(",", ":")), 1)
open(f"{work}/ui.injected.js", "w").write(injected)
PYEOF

# 2. Minify with pinned tools.
npx --yes "terser@$TERSER_VERSION" "$WORK/ui.injected.js" --compress --mangle \
    -o "$WORK/ui.js.min"
npx --yes "clean-css-cli@$CLEANCSS_VERSION" -o "$WORK/ui.css.min" "$HT/ui.css"
npx --yes "html-minifier-terser@$HTMLMIN_VERSION" \
    --collapse-whitespace --remove-comments --minify-css true --minify-js false \
    -o "$WORK/login.html.min" "$HT/login.html"
npx --yes "html-minifier-terser@$HTMLMIN_VERSION" \
    --collapse-whitespace --remove-comments --minify-css true --minify-js false \
    -o "$WORK/calendar-rsvp.html.min" "$HT/calendar-rsvp.html"

cp "$WORK/ui.js.min" "$WORK/ui-check.js" && node --check "$WORK/ui-check.js"

# 3. ui.hash over minified js+css bytes.
HASH="$(cat "$WORK/ui.js.min" "$WORK/ui.css.min" | sha256sum | cut -c1-12)"
printf '%s' "$HASH" > "$WORK/ui.hash"

# The HTML templates reference /ui-HASH.{css,js}; the hash is baked
# into the minified HTML at build time (the server serves the asset
# only under /ui-<hash>.* and does not substitute the token).
sed -i "s|/ui-HASH\.|/ui-$HASH.|g" "$WORK/login.html.min" "$WORK/calendar-rsvp.html.min"

# 4. Deterministic gzip into the tree (plus the plain .min copy of
# login.html kept alongside for parity with the other templates).
cp "$WORK/login.html.min" "$HT/login.html.min"
cp "$WORK/calendar-rsvp.html.min" "$HT/calendar-rsvp.html.min"
gzip -n -9 -c "$WORK/ui.js.min" > "$HT/ui.js.min.gz"
gzip -n -9 -c "$WORK/ui.css.min" > "$HT/ui.css.min.gz"
gzip -n -9 -c "$WORK/login.html.min" > "$HT/login.html.min.gz"
gzip -n -9 -c "$WORK/calendar-rsvp.html.min" > "$HT/calendar-rsvp.html.min.gz"
printf '%s' "$HASH" > "$HT/ui.hash"

echo "[branding] built assets; ui.hash=$HASH (terser $TERSER_VERSION, clean-css $CLEANCSS_VERSION, html-minifier-terser $HTMLMIN_VERSION)"

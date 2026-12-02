#!/bin/bash
# SuzuMail Admin reproducible build (BRAND-03).
# Clones the locked upstream WebUI source, applies patches/brand03.patch,
# builds with the pinned Node toolchain and emits webui.zip + sha256.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${WEBADMIN_WORK:-/root/webui-brand03}"
SRC="$WORK/src"
EXPECTED_NODE="v24.11.1"
EXPECTED_NPM="11.6.2"
COMMIT="51f47f0f81484d49942a82525b5ba99bb7cce867"

[ "$(node --version)" = "$EXPECTED_NODE" ] || { echo "node version mismatch: $(node --version) != $EXPECTED_NODE" >&2; exit 1; }
[ "$(npm --version)" = "$EXPECTED_NPM" ] || { echo "npm version mismatch: $(npm --version) != $EXPECTED_NPM" >&2; exit 1; }

mkdir -p "$WORK"
if [ ! -d "$SRC/.git" ]; then
  git clone https://github.com/stalwartlabs/webui "$SRC"
fi
cd "$SRC"
git fetch --tags --quiet
git checkout --quiet "$COMMIT"
git reset --hard --quiet "$COMMIT"
git clean -fdx --quiet -e node_modules
git apply --check "$HERE/patches/brand03.patch"
git apply "$HERE/patches/brand03.patch"
# Branding/i18n sources of truth live outside the patch as well; verify parity.
cmp -s "$HERE/branding/logo.svg" public/logo.svg
cmp -s "$HERE/branding/favicon.ico" public/favicon.ico
cmp -s "$HERE/i18n/zh.json" src/i18n/zh.json
cmp -s "$HERE/i18n/schema-zh.json" src/i18n/schema-zh.json

npm ci --no-audit --no-fund
npm run build

mkdir -p "$WORK/out"
rm -f "$WORK/out/webui.zip"
python3 - "$WORK/out/webui.zip" dist <<'PYEOF'
import os, sys, zipfile
out, dist = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
    for dirpath, _dirs, files in os.walk(dist):
        for name in sorted(files):
            full = os.path.join(dirpath, name)
            z.write(full, os.path.relpath(full, dist))
PYEOF
sha256sum "$WORK/out/webui.zip" | tee "$WORK/out/webui.zip.sha256"
python3 - "$WORK/out/webui.zip" <<'PY'
import json, sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
names = z.namelist()
manifest = json.loads(z.read('stalwart-app.json'))
assert manifest['id'] == 'webui' and manifest['version'] == '2.1.2', manifest
for required in ('index.html', 'oauth-client.json', 'logo.svg', 'favicon.ico'):
    assert required in names, required
index = z.read('index.html').decode()
assert '<title>SuzuMail Admin</title>' in index, 'title not branded'
oauth = json.loads(z.read('oauth-client.json'))
assert oauth['client_name'] == 'SuzuMail Admin', oauth
assert oauth['redirect_uris'] == ['oauth/callback'], oauth
assert oauth['post_logout_redirect_uris'] == ['login'], oauth
print(f"bundle ok: {len(names)} files, manifest {manifest}")
PY

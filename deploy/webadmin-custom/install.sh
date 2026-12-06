#!/bin/bash
# SuzuMail Admin install (BRAND-03) — TEST STACK ONLY unless TARGET is set.
# Points the server's Application object at the locally built webui.zip via
# the registry (JMAP) API, using the recovery administrator over Basic auth.
# The server deletes its cached bundle when resourceUrl changes and only
# re-fetches on unpack(update); with a file:// URL pinned to this exact zip,
# no automatic update can pull the unbranded upstream bundle.
#
# GPT 全审 M6-10/M6-12 后本脚本分三段且每段硬验：
#   1. 验包：ZIP 的 sha256 必须与 EXPECTED_SHA（或 ZIP 同目录的
#      .sha256 旁车文件）一致；RESOURCE_URL 必须是指向**同一批
#      字节**的 file:// URL——URL 路径在本机可见时直接核哈希，
#      容器内路径不可见时须给 RESOURCE_FILE（该 URL 在宿主机上
#      的对应文件）核哈希，两者都无法核验即中止，绝不让服务器
#      去加载一个没有验过的包。
#   2. 装配：x:Application/set 的应答必须不是方法 error、
#      notUpdated 为空、且目标对象出现在 updated 中；随后按 id
#      权威读回，resourceUrl/description 与目标值逐字一致才算数。
#   3. 激活：轮询 /admin/ 直到实际对外服务的 index 引用了被验
#      ZIP 内的主资产文件名为止（VERIFY_TIMEOUT 秒，默认 60）；
#      未生效即非零退出。服务器尚未刷新时先重启栈（或调用
#      UpdateApps），再以 VERIFY_ONLY=1 只跑读回＋激活核验。
#
# Usage (on the host that runs the stack):
#   ZIP=/path/webui.zip APP_BASE=http://127.0.0.1:19080 \
#   RECOVERY_ADMIN='admin:<password>' ./install.sh
#   VERIFY_ONLY=1 ... ./install.sh   # 只核验、不写入
set -euo pipefail
: "${ZIP:?set ZIP to the built webui.zip}"
: "${APP_BASE:?set APP_BASE e.g. http://127.0.0.1:19080}"
: "${RECOVERY_ADMIN:?set RECOVERY_ADMIN as user:password}"
VERIFY_ONLY="${VERIFY_ONLY:-0}"
VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-60}"

# ---- stage 1: verify the archive and bind the resource URL to it ----
EXPECTED_SHA="${EXPECTED_SHA:-}"
if [ -z "$EXPECTED_SHA" ] && [ -f "$ZIP.sha256" ]; then
  EXPECTED_SHA="$(awk '{print $1}' "$ZIP.sha256")"
fi
ACTUAL_SHA="$(sha256sum "$ZIP" | awk '{print $1}')"
if [ -n "$EXPECTED_SHA" ] && [ "$EXPECTED_SHA" != "$ACTUAL_SHA" ]; then
  echo "zip sha256 mismatch: $ACTUAL_SHA != $EXPECTED_SHA" >&2; exit 1
fi
if [ -z "$EXPECTED_SHA" ]; then
  echo "WARNING: no EXPECTED_SHA and no $ZIP.sha256 sidecar —" >&2
  echo "installing an archive whose digest no second source confirms" >&2
fi
echo "installing zip sha256=$ACTUAL_SHA"

RESOURCE_URL="${RESOURCE_URL:-file://$ZIP}"
case "$RESOURCE_URL" in
  file://*) ;;
  *) echo "RESOURCE_URL must be a file:// URL bound to the verified zip" >&2; exit 1 ;;
esac
RESOURCE_PATH="${RESOURCE_URL#file://}"
RESOURCE_HOST_FILE="${RESOURCE_FILE:-}"
if [ -f "$RESOURCE_PATH" ]; then
  RESOURCE_HOST_FILE="$RESOURCE_PATH"
fi
if [ -n "$RESOURCE_HOST_FILE" ]; then
  SERVED_SHA="$(sha256sum "$RESOURCE_HOST_FILE" | awk '{print $1}')"
  if [ "$SERVED_SHA" != "$ACTUAL_SHA" ]; then
    echo "resource bytes differ from verified zip: $SERVED_SHA != $ACTUAL_SHA" >&2
    exit 1
  fi
  echo "resource URL bytes verified identical to the checked zip"
else
  echo "cannot see the resource URL target on this host; set RESOURCE_FILE" >&2
  echo "to the host path that $RESOURCE_URL serves, so its bytes can be" >&2
  echo "verified against the checked zip (M6-10). Refusing to install." >&2
  exit 1
fi

# Main asset referenced by the zip's index.html — the fingerprint the
# activation stage looks for in the actually-served admin page.
MAIN_ASSET="$(python3 - "$ZIP" <<'PY'
import re, sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
idx = [n for n in z.namelist() if n.endswith("index.html")][0]
html = z.read(idx).decode("utf-8", "replace")
assets = [a for a in re.findall(r'(?:src|href)="([^"]+)"', html)
          if a.startswith("./assets/") and a.endswith(".js")]
print(assets[0] if assets else "")
PY
)"
if [ -z "$MAIN_ASSET" ]; then
  echo "could not extract main asset reference from zip index.html" >&2; exit 1
fi

JMAP_TMP="$(mktemp -d)"
trap 'rm -rf "$JMAP_TMP"' EXIT

# 1. Read the current Application object (id + resourceUrl) for the record.
curl -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
  -d '{"using":["urn:stalwart:jmap"],"methodCalls":[["x:Application/get",{"ids":null},"0"]]}' \
  > "$JMAP_TMP/before.json"
APP_ID="$(python3 -c "import json;d=json.load(open('$JMAP_TMP/before.json'));print(d['methodResponses'][0][1]['list'][0]['id'])")"
echo "application id: $APP_ID"

if [ "$VERIFY_ONLY" != "1" ]; then
  # ---- stage 2: mutate, validate the set response, read back --------
  python3 - "$APP_ID" "$RESOURCE_URL" <<'PY' > "$JMAP_TMP/set.json"
import json, sys
app_id, resource_url = sys.argv[1], sys.argv[2]
body = {"using": ["urn:stalwart:jmap"], "methodCalls": [[
  "x:Application/set",
  {"update": {app_id: {"resourceUrl": resource_url, "description": "SuzuMail Admin"}}},
  "0"]]}
print(json.dumps(body))
PY
  curl -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
    -d @"$JMAP_TMP/set.json" > "$JMAP_TMP/after.json"
  python3 - "$JMAP_TMP/after.json" "$APP_ID" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
app_id = sys.argv[2]
name, mr = d["methodResponses"][0][0], d["methodResponses"][0][1]
if name == "error":
    raise SystemExit(f"x:Application/set method error: {mr}")
if mr.get("notUpdated"):
    raise SystemExit(f"x:Application/set notUpdated: {mr['notUpdated']}")
if app_id not in (mr.get("updated") or {}):
    raise SystemExit(f"x:Application/set did not confirm update of {app_id}: {mr}")
print("set response verified: object updated")
PY
fi

# ---- stage 2b: authoritative readback by id --------------------------
python3 - "$APP_ID" <<'PY' > "$JMAP_TMP/get.json"
import json, sys
body = {"using": ["urn:stalwart:jmap"], "methodCalls": [[
  "x:Application/get", {"ids": [sys.argv[1]]}, "0"]]}
print(json.dumps(body))
PY
curl -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
  -d @"$JMAP_TMP/get.json" > "$JMAP_TMP/readback.json"
python3 - "$JMAP_TMP/readback.json" "$APP_ID" "$RESOURCE_URL" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
app_id, want_url = sys.argv[2], sys.argv[3]
lst = d["methodResponses"][0][1].get("list") or []
obj = next((o for o in lst if o.get("id") == app_id), None)
if obj is None:
    raise SystemExit(f"readback: application {app_id} not found")
if obj.get("resourceUrl") != want_url:
    raise SystemExit(
        f"readback resourceUrl mismatch: {obj.get('resourceUrl')!r} != {want_url!r}")
if obj.get("description") != "SuzuMail Admin":
    raise SystemExit(
        f"readback description mismatch: {obj.get('description')!r}")
print("readback verified: resourceUrl and description as intended")
PY

# ---- stage 3: activation — the expected bundle must be served -------
echo "waiting for the served /admin/ bundle to reference $MAIN_ASSET ..."
deadline=$(( $(date +%s) + VERIFY_TIMEOUT ))
while :; do
  if curl -sf "$APP_BASE/admin/" -o "$JMAP_TMP/admin.html" 2>/dev/null \
     && grep -qF "$MAIN_ASSET" "$JMAP_TMP/admin.html"; then
    echo "activation verified: /admin/ serves the verified bundle ($MAIN_ASSET)"
    break
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "activation NOT verified within ${VERIFY_TIMEOUT}s: the running" >&2
    echo "server is not yet serving the verified bundle. Restart the stack" >&2
    echo "(or call the UpdateApps action), then re-run with VERIFY_ONLY=1." >&2
    exit 5
  fi
  sleep 3
done
echo "install complete and verified end to end"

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
#      .sha256 旁车文件）一致——**两者皆无即非零退出**（R2/A07：
#      无可信预期摘要时不存在「警告后继续」）。RESOURCE_URL 必
#      须是指向**同一批字节**的 file:// URL，且该批字节必须在
#      **Stalwart 实际文件系统命名空间内**核验（R3/A07-R2）：
#      部署模式二选一且必须明确——
#      · 容器模式：只要指定了 STALWART_CONTAINER 即**优先且无
#        条件**在该容器命名空间内 sha256sum URL 路径（docker
#        exec）；宿主同名文件存在与否、字节对错一律不参与判
#        断，不得短路容器核验。可再给 RESOURCE_FILE＋docker
#        inspect 挂载映射做独立旁证。
#      · 原生模式：须显式 DEPLOY_MODE=native 且 APP_BASE 为本机
#        回环地址（服务器与本脚本同宿主，其文件系统即宿主文件
#        系统——这是原生模式的部署约束）；不满足任一条件时，
#        宿主文件存在不构成服务器命名空间证明，一律拒绝。
#      仅声明一个宿主文件（RESOURCE_FILE）而无命名空间核验/挂
#      载映射者一律拒绝——调用者自声明两条无关路径不构成绑定。
#   2. 装配：x:Application/set 的应答必须不是方法 error、
#      notUpdated 为空、且目标对象出现在 updated 中；随后按 id
#      权威读回，resourceUrl/description 与目标值逐字一致才算数。
#   3. 激活：轮询 /admin/，对实际服务的 index 及其中引用的全部
#      关键资产逐个做**字节哈希**核验（R2/A08：与被验 ZIP 内对
#      应条目逐字比对，不再只 grep 资产文件名）；全部 curl 带连
#      接/总超时；未生效即非零退出。VERIFY_ONLY=1 只读。
#
# Usage (on the host that runs the stack):
#   ZIP=/path/webui.zip APP_BASE=http://127.0.0.1:19080 \
#   RECOVERY_ADMIN='admin:<password>' ./install.sh
#   VERIFY_ONLY=1 ... ./install.sh   # 只核验、不写入
# 部署模式（A07-R2）：容器部署给 STALWART_CONTAINER=<容器名>；
# 原生部署给 DEPLOY_MODE=native（且 APP_BASE 须为回环地址）。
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
# A07：没有可信预期摘要（EXPECTED_SHA 与旁车文件皆无）＝硬失败，
# 不再「警告后继续」安装一个无第二来源确认的包。
if [ -z "$EXPECTED_SHA" ]; then
  echo "no trusted expected digest: set EXPECTED_SHA or provide" >&2
  echo "$ZIP.sha256 sidecar. Refusing to install an unverifiable archive." >&2
  exit 1
fi
if [ "$EXPECTED_SHA" != "$ACTUAL_SHA" ]; then
  echo "zip sha256 mismatch: $ACTUAL_SHA != $EXPECTED_SHA" >&2; exit 1
fi
echo "installing zip sha256=$ACTUAL_SHA"

RESOURCE_URL="${RESOURCE_URL:-file://$ZIP}"
case "$RESOURCE_URL" in
  file://*) ;;
  *) echo "RESOURCE_URL must be a file:// URL bound to the verified zip" >&2; exit 1 ;;
esac
RESOURCE_PATH="${RESOURCE_URL#file://}"
if [ -n "${STALWART_CONTAINER:-}" ]; then
  # A07-R2：容器模式**优先且无条件**——只要指定了容器，就只认
  # 容器命名空间内的字节；宿主同名路径即使存在（哪怕字节正确）
  # 也绝不短路本核验（R2 复核反例：宿主正确 ZIP＋容器不同 ZIP
  # 时旧顺序先验宿主、阶段一误过）。
  SERVED_SHA="$(docker exec "$STALWART_CONTAINER" sha256sum "$RESOURCE_PATH" \
    | awk '{print $1}')" || {
    echo "cannot read $RESOURCE_PATH inside container $STALWART_CONTAINER" >&2
    exit 1
  }
  if [ "$SERVED_SHA" != "$ACTUAL_SHA" ]; then
    echo "container resource bytes differ from verified zip: $SERVED_SHA != $ACTUAL_SHA" >&2
    exit 1
  fi
  echo "resource URL bytes verified inside container $STALWART_CONTAINER namespace"
  # 可选独立旁证：RESOURCE_FILE 给定时，必须能经 docker inspect
  # 的挂载表独立证明「宿主该文件＝容器该路径」（同一 bind mount
  # 的源/目标前缀映射），且宿主字节哈希一致；映射对不上即拒。
  # 仅自声明一个宿主文件、没有命名空间核验与挂载映射者不通过。
  if [ -n "${RESOURCE_FILE:-}" ]; then
    HOST_SHA="$(sha256sum "$RESOURCE_FILE" | awk '{print $1}')"
    if [ "$HOST_SHA" != "$ACTUAL_SHA" ]; then
      echo "RESOURCE_FILE bytes differ from verified zip: $HOST_SHA != $ACTUAL_SHA" >&2
      exit 1
    fi
    python3 - "$STALWART_CONTAINER" "$RESOURCE_FILE" "$RESOURCE_PATH" <<'PY'
import json, subprocess, sys
container, host_file, res_path = sys.argv[1:4]
info = json.loads(subprocess.run(
    ["docker", "inspect", container], capture_output=True, text=True,
    check=True).stdout)[0]
for m in info.get("Mounts", []):
    src, dst = m.get("Source", ""), m.get("Destination", "")
    if host_file == src or host_file.startswith(src.rstrip("/") + "/"):
        suffix = host_file[len(src):]
        if dst.rstrip("/") + suffix == res_path:
            print(f"mount mapping independently verified: {src} -> {dst}")
            break
else:
    raise SystemExit(
        f"no docker mount maps {host_file} to {res_path}; "
        "caller-declared paths are not a binding (M6-10/A07)")
PY
  fi
elif [ "${DEPLOY_MODE:-}" = "native" ]; then
  # A07-R2 原生模式：必须满足明确部署约束——服务器进程与本脚本
  # 同宿主（APP_BASE 为本机回环地址）时，宿主文件系统才**就是**
  # 服务器的文件系统命名空间。远程 APP_BASE 下宿主同名文件与
  # 服务器无关，存在也不构成证明。
  case "$APP_BASE" in
    http://127.0.0.1|http://127.0.0.1:*|http://localhost|http://localhost:*|http://\[::1\]|http://\[::1\]:*)
      ;;
    *)
      echo "native deployment requires a loopback APP_BASE (server on" >&2
      echo "this host); got $APP_BASE. A host file cannot prove the" >&2
      echo "namespace of a remote server (M6-10/A07-R2). Refusing." >&2
      exit 1
      ;;
  esac
  if [ ! -f "$RESOURCE_PATH" ]; then
    echo "native deployment: $RESOURCE_PATH not found on this host" >&2
    exit 1
  fi
  SERVED_SHA="$(sha256sum "$RESOURCE_PATH" | awk '{print $1}')"
  if [ "$SERVED_SHA" != "$ACTUAL_SHA" ]; then
    echo "resource bytes differ from verified zip: $SERVED_SHA != $ACTUAL_SHA" >&2
    exit 1
  fi
  echo "resource URL bytes verified in host filesystem namespace (native deployment, loopback APP_BASE)"
else
  echo "cannot verify the resource URL target in the server's filesystem" >&2
  echo "namespace: no deployment mode established — set STALWART_CONTAINER" >&2
  echo "for container deployment, or DEPLOY_MODE=native with a loopback" >&2
  echo "APP_BASE for native deployment. A caller-declared RESOURCE_FILE alone" >&2
  echo "does not bind the URL to the verified bytes (M6-10/A07). Refusing." >&2
  exit 1
fi

# A08：被验 ZIP 的字节清单——index 本体哈希＋index 引用的全部
# 资产（相对路径 → sha256）。激活段据此对实际服务的字节逐个核
# 验，不再只 grep 资产文件名（同名旧字节也能蒙混过关的旧口径
# 已废止）。
MANIFEST="$(python3 - "$ZIP" <<'PY'
import hashlib, posixpath, re, sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
idx = [n for n in z.namelist() if n.endswith("index.html")][0]
raw = z.read(idx)
print("INDEX_SHA " + hashlib.sha256(raw).hexdigest())
base = posixpath.dirname(idx)
html = raw.decode("utf-8", "replace")
seen = []
for a in re.findall(r'(?:src|href)="([^"]+)"', html):
    if a.startswith("./assets/") and a not in seen:
        seen.append(a)
for a in seen:
    entry = posixpath.join(base, a[2:]) if base else a[2:]
    print("ASSET " + a + " " + hashlib.sha256(z.read(entry)).hexdigest())
PY
)"
INDEX_SHA="$(echo "$MANIFEST" | awk '$1=="INDEX_SHA"{print $2}')"
MAIN_ASSET="$(echo "$MANIFEST" | awk '$1=="ASSET"{print $2; exit}')"
if [ -z "$INDEX_SHA" ] || [ -z "$MAIN_ASSET" ]; then
  echo "could not extract index/asset hashes from zip" >&2; exit 1
fi

# A08：全部 curl 必须有界——连接超时＋总超时，避免验证无限挂起。
CURL_OPTS=(--connect-timeout 5 --max-time 20)

JMAP_TMP="$(mktemp -d)"
trap 'rm -rf "$JMAP_TMP"' EXIT

# 1. Read the current Application object (id + resourceUrl) for the record.
curl "${CURL_OPTS[@]}" -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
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
  curl "${CURL_OPTS[@]}" -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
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
curl "${CURL_OPTS[@]}" -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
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

# ---- stage 3: activation — the verified bytes must be served -------
# A08：对实际服务的 index 本体及其引用的全部资产逐个比对字节哈
# 希与被验 ZIP 清单；任一不一致即未激活（同名旧资产不得通过）。
verify_served_bytes() {
  curl "${CURL_OPTS[@]}" -sf "$APP_BASE/admin/" -o "$JMAP_TMP/admin.html" \
    2>/dev/null || return 1
  local served_index_sha
  served_index_sha="$(sha256sum "$JMAP_TMP/admin.html" | awk '{print $1}')"
  [ "$served_index_sha" = "$INDEX_SHA" ] || return 1
  local asset want_sha served_sha
  while read -r _ asset want_sha; do
    [ -n "$asset" ] || continue
    curl "${CURL_OPTS[@]}" -sf "$APP_BASE/admin/${asset#./}" \
      -o "$JMAP_TMP/asset.bin" 2>/dev/null || return 1
    served_sha="$(sha256sum "$JMAP_TMP/asset.bin" | awk '{print $1}')"
    [ "$served_sha" = "$want_sha" ] || return 1
  done <<EOF
$(echo "$MANIFEST" | awk '$1=="ASSET"')
EOF
  return 0
}
echo "waiting for /admin/ to serve the verified bytes (index sha256=$INDEX_SHA) ..."
deadline=$(( $(date +%s) + VERIFY_TIMEOUT ))
while :; do
  if verify_served_bytes; then
    echo "activation verified: /admin/ serves byte-identical index and assets"
    break
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "activation NOT verified within ${VERIFY_TIMEOUT}s: the running" >&2
    echo "server is not yet serving the verified bundle bytes. Restart the" >&2
    echo "stack (or call the UpdateApps action), then re-run VERIFY_ONLY=1." >&2
    exit 5
  fi
  sleep 3
done
echo "install complete and verified end to end"

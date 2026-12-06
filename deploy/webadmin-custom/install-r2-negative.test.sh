#!/bin/bash
# SuzuMail install.sh R2 返工负向测试（A07/A08）。
#
# GPT 终审点名的反例必须可重复证明无法绕过：
#  A07-1 无可信预期 SHA（EXPECTED_SHA 与旁车皆无）→ 非零退出
#  A07-2 调用者自声明两条无关路径（RESOURCE_FILE=已验 ZIP 本人，
#        RESOURCE_URL 指向宿主不可见的另一路径、无容器命名空间
#        核验）→ 必须拒绝（GPT 原例）
#  A07-3 预期 SHA 不符 → 非零退出
#  A08-1 服务器实际服务的资产字节与被验 ZIP 不一致（同名旧资
#        产）→ 激活核验必须失败（旧口径只 grep 文件名会误过）
#  A08-2 正路径对照：字节一致时全程通过（证明负向不是全拒）
#  A07-4（R3）指定 STALWART_CONTAINER 时：宿主同名文件字节正确、
#        容器内同名路径字节不同 → 必须拒绝（容器核验不得被宿
#        主短路，GPT R2 复核原例）
#  A07-5（R3）指定容器时反向对照：宿主同名文件字节错误、容器
#        内字节正确 → 必须以容器为准全程通过
#  A07-6（R3）无容器、未显式 DEPLOY_MODE=native：宿主文件存在
#        也不得作为服务器命名空间证明 → 必须拒绝；A08 正路径
#        改走显式原生模式（DEPLOY_MODE=native＋回环 APP_BASE）
#
# 用法：bash install-r2-negative.test.sh（需要 python3、curl）
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"; kill ${MOCK_PID:-} 2>/dev/null || true' EXIT
PASS=0
check() { # name expected_nonzero actual_code
  if [ "$2" = "nz" ] && [ "$3" -ne 0 ]; then
    echo "ok - $1 (exit $3)"; PASS=$((PASS+1))
  elif [ "$2" = "z" ] && [ "$3" -eq 0 ]; then
    echo "ok - $1 (exit 0)"; PASS=$((PASS+1))
  else
    echo "FAIL - $1 (exit $3, wanted $2)"; exit 1
  fi
}

# ---- 夹具 ZIP：index 引用两个资产 --------------------------------
python3 - "$WORK" <<'PY'
import sys, zipfile
w = sys.argv[1]
idx = ('<html><head><link href="./assets/style-1.css" rel="stylesheet">'
       '</head><body><script src="./assets/index-1.js"></script></body></html>')
with zipfile.ZipFile(f"{w}/webui.zip", "w") as z:
    z.writestr("index.html", idx)
    z.writestr("assets/index-1.js", "console.log('new bundle');")
    z.writestr("assets/style-1.css", "body{color:#000}")
PY
SHA="$(sha256sum "$WORK/webui.zip" | awk '{print $1}')"
echo "$SHA  webui.zip" > "$WORK/webui.zip.sha256"

run_install() { # extra env via env vars already exported by caller
  ZIP="$WORK/webui.zip" APP_BASE="http://127.0.0.1:19876" \
  RECOVERY_ADMIN='admin:pw' VERIFY_TIMEOUT=6 \
  "$HERE/install.sh" > "$WORK/last.log" 2>&1
  echo $?
}

# ---- A07-1：无 EXPECTED_SHA、无旁车 → 硬失败 ----------------------
mv "$WORK/webui.zip.sha256" "$WORK/sidecar.bak"
code="$( ( unset EXPECTED_SHA; run_install ) )"
check "A07-1 missing trusted digest refuses" nz "$code"
mv "$WORK/sidecar.bak" "$WORK/webui.zip.sha256"

# ---- A07-3：EXPECTED_SHA 不符 → 硬失败 ----------------------------
code="$(EXPECTED_SHA=0000000000000000000000000000000000000000000000000000000000000000 run_install)"
check "A07-3 digest mismatch refuses" nz "$code"

# ---- A07-2：GPT 原例——自声明无关路径不得通过 ---------------------
code="$(RESOURCE_URL="file:///container/other.zip" RESOURCE_FILE="$WORK/webui.zip" run_install)"
check "A07-2 caller-declared unrelated paths refuse" nz "$code"
grep -q "does not bind" "$WORK/last.log" || { echo "FAIL - A07-2 message"; exit 1; }

# ---- Mock Stalwart（JMAP + /admin/） ------------------------------
cat > "$WORK/mock.py" <<'PY'
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

W = os.environ["MOCK_WORK"]
TAMPER = os.environ.get("MOCK_TAMPER") == "1"
state = {"resourceUrl": "file:///old.zip", "description": "old"}

def zip_bytes(name):
    import zipfile
    with zipfile.ZipFile(f"{W}/webui.zip") as z:
        return z.read(name)

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        method, args, tag = body["methodCalls"][0]
        if method == "x:Application/get":
            obj = {"id": "app1", **state}
            out = {"list": [obj], "notFound": []}
        elif method == "x:Application/set":
            upd = args["update"]["app1"]
            state.update(upd)
            out = {"updated": {"app1": None}, "notUpdated": {}}
        else:
            out = {"type": "unknownMethod"}
            method = "error"
        resp = {"methodResponses": [[method, out, tag]]}
        data = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path == "/admin/":
            data = zip_bytes("index.html")
        elif self.path.startswith("/admin/assets/"):
            name = "assets/" + self.path[len("/admin/assets/"):]
            data = zip_bytes(name)
            if TAMPER and name.endswith(".js"):
                data = b"console.log('OLD bundle, same filename');"
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

HTTPServer(("127.0.0.1", 19876), H).serve_forever()
PY

# ---- A07-6：无部署模式时宿主文件存在不构成证明 → 拒绝 ------------
code="$(run_install)"
check "A07-6 no deployment mode refuses despite host file" nz "$code"
grep -q "does not bind" "$WORK/last.log" || { echo "FAIL - A07-6 message"; exit 1; }

# ---- 假 docker：exec 只认容器侧夹具文件的字节 ----------------------
mkdir -p "$WORK/fakebin"
cat > "$WORK/fakebin/docker" <<'EOF'
#!/bin/bash
# 只模拟 `docker exec <c> sha256sum <path>`：回容器侧夹具的哈希，
# 与宿主同名文件无关（同名不同字节正是本组反例的核心）。
if [ "$1" = "exec" ]; then
  sha256sum "$FAKE_CONTAINER_FILE"
  exit 0
fi
echo "fake docker: unsupported" >&2; exit 1
EOF
chmod +x "$WORK/fakebin/docker"
# 容器侧「不同字节」夹具（内容不同但仍是合法 zip 形状不重要：
# 阶段一在清单提取前就会因哈希不符拒绝）
cp "$WORK/webui.zip" "$WORK/container-other.zip"
printf 'tampered' >> "$WORK/container-other.zip"
# 宿主侧「不同字节」夹具（A07-5 用：RESOURCE_URL 指向它）
cp "$WORK/webui.zip" "$WORK/host-other.zip"
printf 'tampered' >> "$WORK/host-other.zip"

run_install_container() { # $1=container-side file
  FAKE_CONTAINER_FILE="$1" PATH="$WORK/fakebin:$PATH" \
  STALWART_CONTAINER=fake-stalwart \
  ZIP="$WORK/webui.zip" APP_BASE="http://127.0.0.1:19876" \
  RECOVERY_ADMIN='admin:pw' VERIFY_TIMEOUT=6 \
  RESOURCE_URL="file://$WORK/webui.zip" \
  "$HERE/install.sh" > "$WORK/last.log" 2>&1
  echo $?
}

# ---- A07-4：宿主正确＋容器不同字节 → 拒绝（阶段一，免起服务器） --
code="$(run_install_container "$WORK/container-other.zip")"
check "A07-4 container bytes differ refuses despite correct host file" nz "$code"
grep -q "container resource bytes differ" "$WORK/last.log" || { echo "FAIL - A07-4 message"; sed -n 1,10p "$WORK/last.log"; exit 1; }

# ---- A08-2：正路径对照（原生模式，字节一致 → 全程通过） -----------
MOCK_WORK="$WORK" MOCK_TAMPER=0 python3 "$WORK/mock.py" &
MOCK_PID=$!
sleep 1
code="$(DEPLOY_MODE=native run_install)"
check "A08-2 byte-identical bundle installs and verifies (native mode)" z "$code"

# ---- A07-5：宿主错误＋容器正确 → 以容器为准全程通过 ---------------
code="$(FAKE_CONTAINER_FILE="$WORK/webui.zip" PATH="$WORK/fakebin:$PATH" \
  STALWART_CONTAINER=fake-stalwart \
  ZIP="$WORK/webui.zip" APP_BASE="http://127.0.0.1:19876" \
  RECOVERY_ADMIN='admin:pw' VERIFY_TIMEOUT=6 \
  RESOURCE_URL="file://$WORK/host-other.zip" \
  "$HERE/install.sh" > "$WORK/last.log" 2>&1; echo $?)"
check "A07-5 container bytes govern despite wrong host file" z "$code"
grep -q "verified inside container" "$WORK/last.log" || { echo "FAIL - A07-5 message"; sed -n 1,10p "$WORK/last.log"; exit 1; }
kill $MOCK_PID 2>/dev/null; wait $MOCK_PID 2>/dev/null

# ---- A08-1：同名旧资产（字节不同）→ 激活核验失败 ------------------
MOCK_WORK="$WORK" MOCK_TAMPER=1 python3 "$WORK/mock.py" &
MOCK_PID=$!
sleep 1
code="$(DEPLOY_MODE=native run_install)"
# 激活段专属退出码 5（装配/读回都已通过、仅字节核验不过）
if [ "$code" -eq 5 ]; then
  echo "ok - A08-1 same-name different-bytes asset fails activation (exit 5)"
  PASS=$((PASS+1))
else
  echo "FAIL - A08-1 (exit $code, wanted 5)"; sed -n 1,20p "$WORK/last.log"; exit 1
fi
kill $MOCK_PID 2>/dev/null; wait $MOCK_PID 2>/dev/null
MOCK_PID=""

echo ""
echo "$PASS/8 install.sh negative tests passed (R2 5 + R3 3)"

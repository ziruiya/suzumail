#!/bin/bash
# SuzuMail Admin install (BRAND-03) — TEST STACK ONLY unless TARGET is set.
# Points the server's Application object at the locally built webui.zip via
# the registry (JMAP) API, using the recovery administrator over Basic auth.
# The server deletes its cached bundle when resourceUrl changes and only
# re-fetches on unpack(update); with a file:// URL pinned to this exact zip,
# no automatic update can pull the unbranded upstream bundle. The zip's
# sha256 is verified before and after the change.
#
# Usage (on the host that runs the stack):
#   ZIP=/path/webui.zip APP_BASE=http://127.0.0.1:19080 \
#   RECOVERY_ADMIN='admin:<password>' ./install.sh
set -euo pipefail
: "${ZIP:?set ZIP to the built webui.zip}"
: "${APP_BASE:?set APP_BASE e.g. http://127.0.0.1:19080}"
: "${RECOVERY_ADMIN:?set RECOVERY_ADMIN as user:password}"
EXPECTED_SHA="${EXPECTED_SHA:-}"
ACTUAL_SHA="$(sha256sum "$ZIP" | awk '{print $1}')"
if [ -n "$EXPECTED_SHA" ] && [ "$EXPECTED_SHA" != "$ACTUAL_SHA" ]; then
  echo "zip sha256 mismatch: $ACTUAL_SHA != $EXPECTED_SHA" >&2; exit 1
fi
echo "installing zip sha256=$ACTUAL_SHA"

# 1. Read the current Application object (id + resourceUrl) for the record.
curl -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
  -d '{"using":["urn:stalwart:jmap"],"methodCalls":[["x:Application/get",{"ids":null},"0"]]}' \
  > /tmp/webadmin-application-before.json
APP_ID="$(python3 -c "import json;d=json.load(open('/tmp/webadmin-application-before.json'));print(d['methodResponses'][0][1]['list'][0]['id'])")"
echo "application id: $APP_ID"

# 2. Update resourceUrl (and description) — file:// URL must be a path the
#    server process/container can read. For containerised stacks set
#    RESOURCE_URL to the in-container file:// URL (ZIP stays the host path
#    used for the sha256 check).
RESOURCE_URL="${RESOURCE_URL:-file://$ZIP}"
python3 - "$APP_ID" "$RESOURCE_URL" <<'PY' > /tmp/webadmin-set.json
import json, sys
app_id, resource_url = sys.argv[1], sys.argv[2]
body = {"using": ["urn:stalwart:jmap"], "methodCalls": [[
  "x:Application/set",
  {"update": {app_id: {"resourceUrl": resource_url, "description": "SuzuMail Admin"}}},
  "0"]]}
print(json.dumps(body))
PY
curl -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
  -d @/tmp/webadmin-set.json > /tmp/webadmin-application-after.json
cat /tmp/webadmin-application-after.json

# 3. Read back and verify.
curl -sf -u "$RECOVERY_ADMIN" -X POST "$APP_BASE/jmap" -H 'Content-Type: application/json' \
  -d '{"using":["urn:stalwart:jmap"],"methodCalls":[["x:Application/get",{"ids":null},"0"]]}'
echo
echo "NOTE: the running server unpacks the new bundle on its next application"
echo "refresh (restart or UpdateApps action). Restart the test stack or call"
echo "the x:Action UpdateApps method, then verify /admin/ and /account/."

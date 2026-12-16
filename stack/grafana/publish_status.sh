#!/bin/bash
# Shares the "BrainKB status" dashboard as a Grafana public dashboard at /public-dashboards/<access_token>
# (both from public.json). Visitors see only its panels: no sign-in, no other dashboards, no ad-hoc queries.
#   GRAFANA_URL (default http://127.0.0.1:3000), GRAFANA_ADMIN_PASSWORD
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
URL=${GRAFANA_URL:-http://127.0.0.1:3000}
AUTH="admin:${GRAFANA_ADMIN_PASSWORD:?}"
read -r UID_ TOKEN <<<"$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["dashboard_uid"], d["access_token"])' "$HERE/public.json")"
for i in $(seq 1 60); do curl -fsS "$URL/api/health" >/dev/null 2>&1 && break; sleep 2; done
for i in $(seq 1 30); do curl -fsS -u "$AUTH" "$URL/api/dashboards/uid/$UID_" >/dev/null 2>&1 && break; sleep 2; done   # provisioned yet?

body="{\"isEnabled\":true,\"share\":\"public\",\"accessToken\":\"$TOKEN\",\"timeSelectionEnabled\":true,\"annotationsEnabled\":true}"
existing=$({ curl -fsS -u "$AUTH" "$URL/api/dashboards/uid/$UID_/public-dashboards" 2>/dev/null || true; } | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("uid",""))
except Exception: print("")')
if [ -n "$existing" ]; then
  curl -fsS -u "$AUTH" -H 'Content-Type: application/json' -X PATCH "$URL/api/dashboards/uid/$UID_/public-dashboards/$existing" -d "$body" >/dev/null
else
  curl -fsS -u "$AUTH" -H 'Content-Type: application/json' -X POST "$URL/api/dashboards/uid/$UID_/public-dashboards" -d "$body" >/dev/null
fi
got=$(curl -fsS -u "$AUTH" "$URL/api/dashboards/uid/$UID_/public-dashboards" | python3 -c 'import json,sys; print(json.load(sys.stdin)["accessToken"])')
echo "public status page: /public-dashboards/$got"
[ "$got" = "$TOKEN" ] || echo "warning: Grafana chose its own access token; update public.json to $got" >&2

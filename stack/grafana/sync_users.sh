#!/bin/bash
# Creates Grafana sign-in users from a list, with generated passwords kept in AWS Secrets Manager.
#
#   GRAFANA_USERS   "alice@example.org:Admin, bob@example.org:Editor, carol@example.org"   (role: Admin, Editor or
#                   Viewer; default Editor). The login is the email address.
#   USERS_SECRET    Secrets Manager secret holding {"email": "password", ...}; new passwords are added to it
#   GRAFANA_URL     default http://127.0.0.1:3000
#   GRAFANA_ADMIN_PASSWORD
#
# Runs on the monitoring host after `docker compose up` (brainkb-monitoring-update). Existing users keep their
# password (also if changed in Grafana); their role follows the list. Users removed from the list are left alone:
# delete them in Grafana (Administration -> Users) if they should lose access.
set -euo pipefail
URL=${GRAFANA_URL:-http://127.0.0.1:3000}
AUTH="admin:${GRAFANA_ADMIN_PASSWORD:?}"
[ -n "${GRAFANA_USERS:-}" ] || { echo "grafana users: none configured"; exit 0; }

for i in $(seq 1 60); do curl -fsS "$URL/api/health" >/dev/null 2>&1 && break; sleep 2; done

store=$(aws secretsmanager get-secret-value --secret-id "${USERS_SECRET:?}" --query SecretString --output text 2>/dev/null || echo '{}')
[ -n "$store" ] || store='{}'
changed=0
api() { curl -fsS -u "$AUTH" -H 'Content-Type: application/json' "$@"; }

for item in $(echo "$GRAFANA_USERS" | tr ',;' '  '); do
  email=${item%%:*}; role=Editor
  [[ "$item" == *:* ]] && role=${item#*:}
  case "$role" in Admin|Editor|Viewer) ;; *) echo "grafana users: $email: unknown role $role, using Editor"; role=Editor ;; esac
  id=$(api "$URL/api/users/lookup?loginOrEmail=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1]))' "$email")" 2>/dev/null \
       | python3 -c 'import json,sys; print(json.load(sys.stdin).get("id",""))' 2>/dev/null || true)
  if [ -z "$id" ]; then
    pw=$(STORE="$store" python3 -c 'import json,os,sys; print(json.loads(os.environ["STORE"]).get(sys.argv[1],""))' "$email")
    [ -n "$pw" ] || pw=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
    body=$(python3 -c 'import json,sys; e,p=sys.argv[1:]; print(json.dumps({"name":e.split("@")[0],"email":e,"login":e,"password":p,"OrgId":1}))' "$email" "$pw")
    id=$(api -X POST "$URL/api/admin/users" -d "$body" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
    store=$(STORE="$store" python3 -c 'import json,os,sys; d=json.loads(os.environ["STORE"]); d[sys.argv[1]]=sys.argv[2]; print(json.dumps(d))' "$email" "$pw")
    changed=1
    echo "grafana users: created $email ($role)"
  fi
  api -X PATCH "$URL/api/org/users/$id" -d "{\"role\":\"$role\"}" >/dev/null 2>&1 || true
  if [ "$role" = Admin ]; then
    api -X PUT "$URL/api/admin/users/$id/permissions" -d '{"isGrafanaAdmin":true}' >/dev/null 2>&1 || true
  fi
done

if [ "$changed" = 1 ]; then
  aws secretsmanager put-secret-value --secret-id "$USERS_SECRET" --secret-string "$store" >/dev/null
  echo "grafana users: passwords stored in Secrets Manager"
fi

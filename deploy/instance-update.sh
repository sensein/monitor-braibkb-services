#!/bin/bash
# Runs on the monitoring instance (from /opt/brainkb-monitoring/src, freshly downloaded by brainkb-monitoring-update):
# writes stack/.env, starts the stack and the agent, and sets up sign-in (BrainKB, or password users).
# Environment from the updater: AWS_DEFAULT_REGION DOMAIN GRAFANA_SECRET USERS_SECRET PROMETHEUS_RETENTION
#                               REGISTRY_SSM_PATH SETTINGS_PATH
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p /data/monitoring/prometheus /data/monitoring/grafana /data/monitoring/targets /var/lib/node-exporter/textfile

# Docker on Amazon Linux ships an old buildx; `docker compose build` needs 0.17+
need_buildx() {
  local v; v=$(docker buildx version 2>/dev/null | grep -oE 'v[0-9]+\.[0-9]+' | head -1 | tr -d v)
  [ -z "$v" ] && return 0
  [ "$(printf '%s\n0.17\n' "$v" | sort -V | head -1)" != 0.17 ]
}
if need_buildx; then
  arch=$(uname -m); [ "$arch" = aarch64 ] && arch=arm64; [ "$arch" = x86_64 ] && arch=amd64
  mkdir -p /usr/local/lib/docker/cli-plugins
  curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-buildx \
    "https://github.com/docker/buildx/releases/download/v0.19.3/buildx-v0.19.3.linux-$arch"
  chmod 755 /usr/local/lib/docker/cli-plugins/docker-buildx
fi

pw=$(aws secretsmanager get-secret-value --secret-id "$GRAFANA_SECRET" --query SecretString --output text)
param() { aws ssm get-parameter --name "$SETTINGS_PATH/$1" --with-decryption --query Parameter.Value --output text 2>/dev/null || true; }
users=$(param grafana-users)
# Sign-in through BrainKB when its user-management address is set (deploy_monitoring.sh, from deploy/config.env)
auth_url=$(param brainkb-auth-url)
sso=false; [ -n "$auth_url" ] && sso=true
( umask 077; cat > stack/.env <<EOF
GRAFANA_ADMIN_PASSWORD=$pw
GRAFANA_ROOT_URL=https://$DOMAIN/
GRAFANA_COOKIE_SECURE=true
MONITORING_DATA=/data/monitoring
PROMETHEUS_RETENTION=$PROMETHEUS_RETENTION
AWS_REGION=$AWS_DEFAULT_REGION
REGISTRY_SSM=true
REGISTRY_SSM_PATH=$REGISTRY_SSM_PATH
BRAINKB_AUTH_URL=$auth_url
SSO_ENABLED=$sso
GRAFANA_SIGNOUT_URL=/manage/sso/logout
GRAFANA_USERS=$users
EOF
)
# --force-recreate: each update unpacks a fresh copy of the repo, and a running container's
# folder mounts would keep pointing at the old, deleted copy (Grafana would never see new dashboards)
docker compose -f stack/compose.yml --env-file stack/.env up -d --build --remove-orphans --force-recreate
docker compose -f agent/compose.yml up -d --remove-orphans

# Super admins: GRAFANA_USERS (SSM $SETTINGS_PATH/grafana-users), created or fixed up at every update. Admins add
# more people on /manage. With BrainKB sign-in, BrainKB SuperAdmins/Admins also get in; passwords matter only
# without it.
GRAFANA_ADMIN_PASSWORD="$pw" GRAFANA_USERS="$users" USERS_SECRET="$USERS_SECRET" bash stack/grafana/sync_users.sh
GRAFANA_ADMIN_PASSWORD="$pw" bash stack/grafana/publish_status.sh

docker image prune -f >/dev/null
docker compose -f stack/compose.yml --env-file stack/.env ps --format '{{.Service}}: {{.State}}'

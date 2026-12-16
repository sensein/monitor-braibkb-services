#!/bin/bash
# Runs on the monitoring instance (from /opt/brainkb-monitoring/src, freshly downloaded by brainkb-monitoring-update):
# writes stack/.env, starts the stack and the agent, and creates the Grafana sign-in users.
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
( umask 077; cat > stack/.env <<EOF
GRAFANA_ADMIN_PASSWORD=$pw
GRAFANA_ROOT_URL=https://$DOMAIN/
GRAFANA_COOKIE_SECURE=true
MONITORING_DATA=/data/monitoring
PROMETHEUS_RETENTION=$PROMETHEUS_RETENTION
AWS_REGION=$AWS_DEFAULT_REGION
REGISTRY_SSM=true
REGISTRY_SSM_PATH=$REGISTRY_SSM_PATH
EOF
)
# --force-recreate: each update unpacks a fresh copy of the repo, and a running container's
# folder mounts would keep pointing at the old, deleted copy (Grafana would never see new dashboards)
docker compose -f stack/compose.yml --env-file stack/.env up -d --build --remove-orphans --force-recreate
docker compose -f agent/compose.yml up -d --remove-orphans

# Sign-in users: list in SSM $SETTINGS_PATH/grafana-users (set by deploy_monitoring.sh from GRAFANA_USERS)
users=$(aws ssm get-parameter --name "$SETTINGS_PATH/grafana-users" --query Parameter.Value --output text 2>/dev/null || true)
GRAFANA_ADMIN_PASSWORD="$pw" GRAFANA_USERS="$users" USERS_SECRET="$USERS_SECRET" bash stack/grafana/sync_users.sh
GRAFANA_ADMIN_PASSWORD="$pw" bash stack/grafana/publish_status.sh

docker image prune -f >/dev/null
docker compose -f stack/compose.yml --env-file stack/.env ps --format '{{.Service}}: {{.State}}'

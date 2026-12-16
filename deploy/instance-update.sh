#!/bin/bash
# Runs on the monitoring instance (from /opt/brainkb-monitoring/src, freshly downloaded by brainkb-monitoring-update):
# writes stack/.env, starts the stack and the agent, and creates the Grafana sign-in users.
# Environment from the updater: AWS_DEFAULT_REGION DOMAIN GRAFANA_SECRET USERS_SECRET PROMETHEUS_RETENTION
#                               REGISTRY_SSM_PATH SETTINGS_PATH
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p /data/monitoring/prometheus /data/monitoring/grafana /data/monitoring/targets /var/lib/node-exporter/textfile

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
docker compose -f stack/compose.yml --env-file stack/.env up -d --build --remove-orphans
docker compose -f agent/compose.yml up -d --remove-orphans

# Sign-in users: list in SSM $SETTINGS_PATH/grafana-users (set by deploy_monitoring.sh from GRAFANA_USERS)
users=$(aws ssm get-parameter --name "$SETTINGS_PATH/grafana-users" --query Parameter.Value --output text 2>/dev/null || true)
GRAFANA_ADMIN_PASSWORD="$pw" GRAFANA_USERS="$users" USERS_SECRET="$USERS_SECRET" bash stack/grafana/sync_users.sh

docker image prune -f >/dev/null
docker compose -f stack/compose.yml --env-file stack/.env ps --format '{{.Service}}: {{.State}}'

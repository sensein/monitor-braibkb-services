#!/bin/bash
# Deploy the BrainKB monitoring instance (Prometheus + Grafana) behind an existing Application Load Balancer.
#
#   deploy/deploy_monitoring.sh deploy      create or update the stack, point DNS at the load balancer, wait for Grafana
#   deploy/deploy_monitoring.sh update      re-fetch this repository on the instance and restart the containers
#   deploy/deploy_monitoring.sh status      stack outputs, containers, Grafana health, registered services
#   deploy/deploy_monitoring.sh password    print the Grafana admin password (user: admin)
#   deploy/deploy_monitoring.sh users       sign-in users (GRAFANA_USERS) and their generated passwords
#   deploy/deploy_monitoring.sh destroy     delete the stack (the data volume is snapshotted first) and the DNS record
#
# Settings: deploy/config.env (copy config.example.env), overridable from the environment. Nothing else is hard-coded:
# the VPC, subnet, security group and listener are looked up from the load balancer's name.
set -euo pipefail
cd "$(dirname "$0")"
[ -f config.env ] && set -a && . ./config.env && set +a

STACK_NAME=${STACK_NAME:-brainkb-monitoring}
export AWS_REGION=${AWS_REGION:-us-east-2} AWS_DEFAULT_REGION=${AWS_REGION:-us-east-2}
DOMAIN=${DOMAIN:-status.brainkb.org}
ALB_NAME=${ALB_NAME:?set ALB_NAME, the existing load balancer that serves DOMAIN}
HOSTED_ZONE=${HOSTED_ZONE:-}                 # default: the Route 53 zone that DOMAIN belongs to
INSTANCE_TYPE=${INSTANCE_TYPE:-t4g.small}
DATA_VOLUME_GIB=${DATA_VOLUME_GIB:-20}
PROMETHEUS_RETENTION=${PROMETHEUS_RETENTION:-90d}
CERTIFICATE_ARN=${CERTIFICATE_ARN:-}         # only if no certificate on the listener covers DOMAIN
RULE_PRIORITY=${RULE_PRIORITY:-}             # default: kept on update, first free from 10 on create
REPO=${REPO:-sensein/monitor-braibkb-services}
REF=${REF:-main}
REGISTRY_SSM_PATH=${REGISTRY_SSM_PATH:-/brainkb/monitoring/services}
SETTINGS_SSM_PATH=${SETTINGS_SSM_PATH:-/brainkb/monitoring/settings}
GRAFANA_USERS=${GRAFANA_USERS:-}             # who may sign in: "alice@example.org:Admin,bob@example.org:Editor" (default Admin)
GLOBUS_CLIENT_ID=${GLOBUS_CLIENT_ID:-}       # Globus app (app.globus.org/settings/developers): sign in with Globus
GLOBUS_CLIENT_SECRET=${GLOBUS_CLIENT_SECRET:-}

log() { printf '\033[1m[monitoring]\033[0m %s\n' "$*"; }
out() { aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
stack_exists() { aws cloudformation describe-stacks --stack-name "$STACK_NAME" >/dev/null 2>&1; }
ssm_run() {   # run a command on the instance through SSM and print its output
  local id cmd
  id=$(out InstanceId)
  cmd=$(aws ssm send-command --instance-ids "$id" --document-name AWS-RunShellScript \
    --parameters "commands=[\"$1\"]" --query Command.CommandId --output text)
  local st
  for _ in $(seq 1 180); do   # up to 15 minutes
    st=$(aws ssm get-command-invocation --command-id "$cmd" --instance-id "$id" --query Status --output text 2>/dev/null || echo Pending)
    case "$st" in Pending|InProgress|Delayed) sleep 5 ;; *) break ;; esac
  done
  aws ssm get-command-invocation --command-id "$cmd" --instance-id "$id" \
    --query '[StandardOutputContent,StandardErrorContent]' --output text
}

zone_id() {
  if [ -n "$HOSTED_ZONE" ]; then echo "$HOSTED_ZONE"; return; fi
  local d="$DOMAIN" z zones
  zones=$(aws route53 list-hosted-zones --query 'HostedZones[?Config.PrivateZone==`false`].[Name,Id]' --output text) || return 1
  while [[ "$d" == *.* ]]; do
    z=$(awk -v n="$d." '$1 == n { print $2; exit }' <<<"$zones")
    [ -n "$z" ] && { echo "${z##*/}"; return; }
    d=${d#*.}
  done
  echo "no public Route 53 zone found for $DOMAIN" >&2; return 1
}

put_settings() {   # sign-in settings the instance reads at each update
  if [ -n "$GRAFANA_USERS" ]; then
    aws ssm put-parameter --name "$SETTINGS_SSM_PATH/grafana-users" --type String --overwrite --value "$GRAFANA_USERS" >/dev/null
  fi
  if [ -n "$GLOBUS_CLIENT_ID" ] && [ -n "$GLOBUS_CLIENT_SECRET" ]; then
    aws ssm put-parameter --name "$SETTINGS_SSM_PATH/globus-client-id" --type String --overwrite --value "$GLOBUS_CLIENT_ID" >/dev/null
    aws ssm put-parameter --name "$SETTINGS_SSM_PATH/globus-client-secret" --type SecureString --overwrite --value "$GLOBUS_CLIENT_SECRET" >/dev/null
    log "sign-in: Globus, for the emails in GRAFANA_USERS"
  else
    aws ssm delete-parameters --names "$SETTINGS_SSM_PATH/globus-client-id" "$SETTINGS_SSM_PATH/globus-client-secret" >/dev/null 2>&1 || true
    log "sign-in: passwords (set GLOBUS_CLIENT_ID and GLOBUS_CLIENT_SECRET for Globus)"
  fi
}

cmd_deploy() {
  log "load balancer $ALB_NAME"
  local lb vpc subnet az sg listener dns lbzone priority cert_ok
  read -r lb vpc dns lbzone <<<"$(aws elbv2 describe-load-balancers --names "$ALB_NAME" \
    --query 'LoadBalancers[0].[LoadBalancerArn,VpcId,DNSName,CanonicalHostedZoneId]' --output text)"
  sg=$(aws elbv2 describe-load-balancers --load-balancer-arns "$lb" --query 'LoadBalancers[0].SecurityGroups[0]' --output text)
  read -r az subnet <<<"$(aws elbv2 describe-load-balancers --load-balancer-arns "$lb" \
    --query 'LoadBalancers[0].AvailabilityZones[0].[ZoneName,SubnetId]' --output text)"
  listener=$(aws elbv2 describe-listeners --load-balancer-arn "$lb" --query "Listeners[?Protocol=='HTTPS'] | [0].ListenerArn" --output text)
  [ "$listener" != None ] || { echo "$ALB_NAME has no HTTPS listener" >&2; exit 1; }

  # Keep the instance's subnet on updates: a different subnet would replace the instance
  if stack_exists; then
    subnet=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Parameters[?ParameterKey=='SubnetId'].ParameterValue" --output text)
    az=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Parameters[?ParameterKey=='AvailabilityZone'].ParameterValue" --output text)
    [ -n "$RULE_PRIORITY" ] || RULE_PRIORITY=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
      --query "Stacks[0].Parameters[?ParameterKey=='RulePriority'].ParameterValue" --output text)
  fi
  local used signed_in redirect
  used=" $(aws elbv2 describe-rules --listener-arn "$listener" --query 'Rules[].Priority' --output text) "
  if [ -z "$RULE_PRIORITY" ]; then
    priority=10; while [[ "$used" == *" $priority "* ]]; do priority=$((priority + 1)); done
    RULE_PRIORITY=$priority
  fi
  # The two "/" rules must come before the host rule: keep them on updates, else the first free numbers below it
  if stack_exists; then
    signed_in=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Parameters[?ParameterKey=='SignedInRulePriority'].ParameterValue" --output text)
    redirect=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Parameters[?ParameterKey=='RedirectRulePriority'].ParameterValue" --output text)
    aws cloudformation describe-stack-resource --stack-name "$STACK_NAME" --logical-resource-id PublicRedirectRule >/dev/null 2>&1 \
      || { signed_in=""; redirect=""; }     # not created yet: those numbers are only defaults
  fi
  if [ -z "${redirect:-}" ] || [ "$redirect" = None ]; then
    redirect=$((RULE_PRIORITY - 1)); while [[ "$used" == *" $redirect "* ]]; do redirect=$((redirect - 1)); done
    signed_in=$((redirect - 1)); while [[ "$used" == *" $signed_in "* ]]; do signed_in=$((signed_in - 1)); done
    [ "$signed_in" -ge 1 ] || { echo "no free rule priorities below $RULE_PRIORITY; set RULE_PRIORITY higher" >&2; exit 1; }
  fi
  local public_path
  public_path="/public-dashboards/$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["access_token"])' ../stack/grafana/public.json)"

  # A listener certificate must cover DOMAIN (an exact name or *.parent)
  if [ -z "$CERTIFICATE_ARN" ]; then
    cert_ok=no
    for c in $(aws elbv2 describe-listener-certificates --listener-arn "$listener" --query 'Certificates[].CertificateArn' --output text); do
      for n in $(aws acm describe-certificate --certificate-arn "$c" --query 'Certificate.SubjectAlternativeNames' --output text 2>/dev/null); do
        [ "$n" = "$DOMAIN" ] || [ "$n" = "*.${DOMAIN#*.}" ] && cert_ok=yes
      done
    done
    [ $cert_ok = yes ] || { echo "no certificate on the listener covers $DOMAIN; set CERTIFICATE_ARN" >&2; exit 1; }
  fi

  local tarball="https://codeload.github.com/$REPO/tar.gz/$REF"
  curl -fsI "$tarball" >/dev/null || { echo "cannot download $tarball (is the repository public and $REF pushed?)" >&2; exit 1; }

  put_settings   # who may sign in, and the Globus client if configured

  log "stack $STACK_NAME: $INSTANCE_TYPE in $az, rule priority $RULE_PRIORITY, $DOMAIN"
  aws cloudformation deploy --stack-name "$STACK_NAME" --template-file monitoring-ec2.yaml \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
    --parameter-overrides InstanceType="$INSTANCE_TYPE" VpcId="$vpc" SubnetId="$subnet" AvailabilityZone="$az" \
      AlbSecurityGroupId="$sg" ListenerArn="$listener" RulePriority="$RULE_PRIORITY" Domain="$DOMAIN" \
      CertificateArn="$CERTIFICATE_ARN" PublicPath="$public_path" SignedInRulePriority="$signed_in" RedirectRulePriority="$redirect" DataVolumeSizeGiB="$DATA_VOLUME_GIB" PrometheusRetention="$PROMETHEUS_RETENTION" \
      RepoTarball="$tarball" RegistrySsmPath="$REGISTRY_SSM_PATH" SettingsSsmPath="$SETTINGS_SSM_PATH" \
    --tags Project=brainkb Component=monitoring

  log "DNS: $DOMAIN -> $ALB_NAME"
  local zone; zone=$(zone_id) || exit 1
  aws route53 change-resource-record-sets --hosted-zone-id "$zone" --change-batch "{\"Changes\":[{\"Action\":\"UPSERT\",
    \"ResourceRecordSet\":{\"Name\":\"$DOMAIN\",\"Type\":\"A\",\"AliasTarget\":{\"HostedZoneId\":\"$lbzone\",
    \"DNSName\":\"dualstack.$dns\",\"EvaluateTargetHealth\":false}}}]}" --query ChangeInfo.Status --output text

  log "waiting for https://$DOMAIN/api/health (first boot takes a few minutes)"
  # The instance keeps running across updates: apply the new repository version and user list now
  ssm_run "/usr/local/bin/brainkb-monitoring-update 2>&1 | tail -15" 2>/dev/null || true
  for i in $(seq 1 60); do
    curl -fsS --max-time 5 "https://$DOMAIN/api/health" >/dev/null 2>&1 && { log "Grafana is up: https://$DOMAIN/"; break; }
    sleep 10
  done
  cmd_status
}

# The instance's updater: fetch the repository and run its deploy/instance-update.sh. The boot script in
# monitoring-ec2.yaml installs the same thing; `update` reinstalls it, so instances created by an older
# template pick up changes too.
updater_script() {   # $1: tarball URL
  cat <<EOS
#!/bin/bash
set -euo pipefail
exec 9>/run/brainkb-monitoring-update.lock; flock 9
export AWS_DEFAULT_REGION=$AWS_REGION DOMAIN=$DOMAIN
export GRAFANA_SECRET=$(out GrafanaAdminPasswordSecret) USERS_SECRET=$(out GrafanaUsersSecret)
export PROMETHEUS_RETENTION=$PROMETHEUS_RETENTION REGISTRY_SSM_PATH=$REGISTRY_SSM_PATH SETTINGS_PATH=$SETTINGS_SSM_PATH
mkdir -p /opt/brainkb-monitoring && cd /opt/brainkb-monitoring
curl -fsSL "$1" -o src.tgz
rm -rf src.new && mkdir src.new && tar -xzf src.tgz -C src.new --strip-components=1
rm -rf src && mv src.new src && rm -f src.tgz
exec bash src/deploy/instance-update.sh
EOS
}

cmd_update() {
  # Run from the exact pushed commit: GitHub's download for a branch name can stay cached for minutes
  # after a push, and the instance would rebuild from the previous version.
  local sha boot pinned
  sha=$(git ls-remote "https://github.com/$REPO.git" "$REF" | awk 'NR==1 {print $1}')
  [ -n "$sha" ] || { echo "can't resolve $REPO@$REF" >&2; exit 1; }
  put_settings
  boot=$(updater_script "https://codeload.github.com/$REPO/tar.gz/$REF" | base64 | tr -d '\n')
  pinned=$(updater_script "https://codeload.github.com/$REPO/tar.gz/$sha" | base64 | tr -d '\n')
  log "updating the instance from $REPO at ${sha:0:7}"
  ssm_run "echo $boot | base64 -d > /usr/local/bin/brainkb-monitoring-update && chmod 755 /usr/local/bin/brainkb-monitoring-update && echo $pinned | base64 -d | bash 2>&1"
}

cmd_status() {
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table
  curl -fsS --max-time 5 "https://$DOMAIN/api/health" 2>/dev/null && echo || echo "Grafana not reachable at https://$DOMAIN/"
  echo "registered services:"
  aws ssm get-parameters-by-path --path "$REGISTRY_SSM_PATH" --recursive --query 'Parameters[].Name' --output text | tr '\t' '\n' | sed 's/^/  /'
}

cmd_users() {
  aws secretsmanager get-secret-value --secret-id "$(out GrafanaUsersSecret)" --query SecretString --output text \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print("\n".join(f"{k}  {v}" for k,v in d.items()) or "no users yet")'
}

cmd_password() { aws secretsmanager get-secret-value --secret-id "$(out GrafanaAdminPasswordSecret)" --query SecretString --output text; }

cmd_destroy() {
  read -r -p "Delete $STACK_NAME and the DNS record for $DOMAIN? The data volume is snapshotted. [y/N] " ok
  [ "$ok" = y ] || exit 1
  local zone rec
  zone=$(zone_id)
  rec=$(aws route53 list-resource-record-sets --hosted-zone-id "$zone" --query "ResourceRecordSets[?Name=='$DOMAIN.' && Type=='A'] | [0]" --output json)
  [ "$rec" != null ] && aws route53 change-resource-record-sets --hosted-zone-id "$zone" \
    --change-batch "{\"Changes\":[{\"Action\":\"DELETE\",\"ResourceRecordSet\":$rec}]}" >/dev/null
  aws cloudformation delete-stack --stack-name "$STACK_NAME"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
  log "deleted"
}

case "${1:-}" in
  deploy) cmd_deploy ;;
  update) cmd_update ;;
  status) cmd_status ;;
  password) cmd_password ;;
  users) cmd_users ;;
  destroy) cmd_destroy ;;
  *) sed -n '2,10p' "$0"; exit 1 ;;
esac

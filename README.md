# BrainKB monitoring

Prometheus and Grafana for BrainKB services, at **https://status.brainkb.org**.

| Who | What they see |
|---|---|
| Everyone | A public status page: each service is up, down or in maintenance and for how long, its uptime and total downtime over the last 30 days, and a 30-day availability timeline. Maintenance is planned work and doesn't count as downtime |
| Signed-in team members | All of Grafana: the overview (uptime, requests, response times, errors, maintenance, self-test, backups) and per-service details (routes, status codes, host, containers). Drag across a chart to zoom in; the time picker goes from 5 minutes to 90 days |

How it works:
- Visitors to `https://status.brainkb.org/` without a Grafana session are redirected to the public dashboard `/public-dashboards/<token>`. The token is in `stack/grafana/public.json`.
- The public page shows only its own panels. Visitors can't open other dashboards or run their own queries.
- Signed-in users land on the overview. The public page links to sign-in ("Team sign-in").

```
            https://status.brainkb.org
                       │  (existing ALB, host rule, *.brainkb.org certificate)
┌──────────────────────▼──────────────────────┐        ┌────────────────────────────┐
│ monitoring instance (t4g.small)             │ scrape │ service host (e.g. QLever) │
│  Grafana :3000 ── Prometheus (90 days)      ├───────►│  agent: node-exporter :9100│
│  blackbox (health checks every 30 s)        │        │         cAdvisor      :9102│
│  registry (service list, maintenance)       │        │  app metrics          :9101│
└──────────────┬──────────────────────────────┘        └──────────────┬─────────────┘
               │ reads                                                │ registers itself
               └────────────── SSM /brainkb/monitoring/services/<id> ◄┘
```

## Layout

| Path | What it is |
|---|---|
| `stack/` | Prometheus, Grafana, blackbox exporter and the registry, as Docker Compose. Runs on the monitoring instance, or on a service host (QLever `MONITORING=same`) |
| `agent/` | node-exporter and cAdvisor. Runs on every monitored host |
| `stack/grafana/build_dashboards.py` | Generates the dashboards in `stack/grafana/dashboards/`. Edit this file, run it, commit both |
| `stack/registry/` | Reads registered services and maintenance windows, then writes Prometheus targets and `brainkb_maintenance` metrics |
| `deploy/` | The monitoring instance: CloudFormation template and `deploy_monitoring.sh` |

Nothing about a service is hard-coded. Each service registers itself, and the registry picks it up within 30 seconds. Replacing an instance, changing its type or its IP needs no change here.

## Deploy the monitoring instance

```bash
cp deploy/config.example.env deploy/config.env   # set DOMAIN, ALB_NAME (existing ALB with an HTTPS listener)
deploy/deploy_monitoring.sh deploy               # stack + ALB rule + DNS record, waits for Grafana
deploy/deploy_monitoring.sh password             # Grafana admin password (user: admin)
deploy/deploy_monitoring.sh update               # after pushing changes to main: re-fetch and restart
deploy/deploy_monitoring.sh status
```

Sign-in users come from `GRAFANA_USERS` in `deploy/config.env`, for example `alice@example.org:Admin,bob@example.org:Editor` (roles Admin, Editor or Viewer; default Editor). The login is the email address. `deploy` creates new users with generated passwords, stored in Secrets Manager, and `deploy_monitoring.sh users` prints them. To add people, extend the list and run `deploy` again. To remove someone, delete them in Grafana (Administration → Users).

`deploy` does the following:
- Looks up the load balancer's VPC, subnet, security group and HTTPS listener.
- Checks that a listener certificate covers `DOMAIN`. Otherwise, set `CERTIFICATE_ARN`.
- Creates the instance with an Elastic IP and a 20 GB data volume. The volume is snapshotted when the stack is deleted.
- Adds three rules to the listener and points `DOMAIN` at the load balancer: `/` with a Grafana session cookie goes to Grafana, `/` without one goes to the public status page, and everything else under `DOMAIN` goes to Grafana.

The instance runs this repository's `main` branch; set `REF` to pin another branch or tag.

Cost: about $12/month for t4g.small, $2 for disks and $3.60 for the Elastic IP. The ALB rule is free.

## Add a microservice

1. **Run the agent** on its host:
   ```bash
   docker compose -f agent/compose.yml up -d
   ```
   It serves host metrics on :9100 and container metrics on :9102. Keep both ports closed to the internet. Allow only the monitoring instance's Elastic IP (`deploy_monitoring.sh status` shows it as `PublicIp`).

2. **Export request metrics** on a metrics port (QLever uses 9101), with these names, so the dashboards work without changes:

   | Metric | Labels | Type |
   |---|---|---|
   | `http_requests_total` | `route` (template, not the raw path), `method`, `status` | counter |
   | `http_request_duration_seconds` | `route` | histogram |
   | `http_response_bytes_total` | `route` | counter (optional) |
   | `http_requests_in_progress` | | gauge (optional) |
   | `query_failures_total` | `kind` | counter (optional) |

   In Python, `prometheus_client` provides these. See `api/app/metrics.py` in qlever-aws-test for a FastAPI middleware.

3. **Register** the service by writing one JSON document to SSM, from its deploy or boot script:
   ```bash
   aws ssm put-parameter --overwrite --type String --name /brainkb/monitoring/services/search-api --value '{
     "id": "search-api", "name": "Search API", "description": "Monitoring BrainKB",
     "health_url": "http://203.0.113.10/health",
     "targets": {"node": "203.0.113.10:9100", "app": "203.0.113.10:9101", "containers": "203.0.113.10:9102"},
     "maintenance_parameter": "/status/search-api/maintenance"}'
   ```
   - `health_url` is probed every 30 s. Any 2xx response means up. `"probe_module": "storage_ok"` also requires `"storage":"ok"` in the body.
   - Use the host's private address if it shares the monitoring instance's VPC, otherwise its public address.
   - Services outside AWS go in `stack/registry.d/<id>.json` with the same content.

4. **Optional self-test:** write `brainkb_selftest_passed 1` (or 0) and `brainkb_selftest_timestamp_seconds` to a `.prom` file in the agent's textfile directory (`TEXTFILE_DIR`).

## Maintenance

A service is shown as **maintenance**, not down, while a window is open, and the window is left out of uptime. Windows are JSON in the SSM parameter named by `maintenance_parameter`:

```json
{"windows": [{"start": "2026-12-20T02:00:00Z", "expected_end": "2026-12-20T04:00:00Z", "message": "Instance upgrade"}]}
```

A window without `end` is open. Add `end` to close it. Windows starting within 7 days are listed as planned on the status page.

For QLever, use the deploy script; `deploy`, `pause` and `resume` announce their own windows:
```bash
deploy/ec2/deploy_ec2_ebs.sh maintenance start "Upgrading the instance" 60
deploy/ec2/deploy_ec2_ebs.sh maintenance end
deploy/ec2/deploy_ec2_ebs.sh maintenance schedule 2026-12-20T02:00Z 120 "Instance upgrade"
```

## Run locally

```bash
cd stack
printf 'GRAFANA_ADMIN_PASSWORD=%s\nMONITORING_DATA=./local/data\n' "$(openssl rand -hex 12)" > local/.env
docker compose -f compose.yml -f local/compose.local.yml --env-file local/.env up -d --build
open http://localhost:3000/login  # sign in as admin (password in local/.env)
GRAFANA_URL=http://127.0.0.1:3000 GRAFANA_ADMIN_PASSWORD=... grafana/publish_status.sh   # then /public-dashboards/<token>
```

The local preview reads services from `stack/local/registry.d/` and runs a local agent. To watch a different service, edit `graph-database.json`.

## Security notes

- Anonymous access is off. The public sees only the shared status dashboard, whose queries are fixed. Everything else needs a sign-in. Still, never put secrets in metric labels.
- Prometheus (:9090) listens only on the instance itself. For ad-hoc queries, use an SSM port forward.
- Sign-in is over HTTPS through the load balancer. The `admin` password (`deploy_monitoring.sh password`) and the users' passwords are in Secrets Manager.

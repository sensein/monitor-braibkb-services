# BrainKB service status

Public status page for BrainKB's services: current state, uptime, response times, errors, and incidents and maintenance over the last 90 days.

**Page:** https://sensein.github.io/monitor-braibkb-services/

Today it monitors one service, the graph database (QLever and its REST API, deployed with [qlever-aws-test](https://github.com/sensein)'s `deploy/ec2`). More services are added in `services.json`.

## How it works

```
QLever stack in AWS                         this repo (GitHub Actions, every 30 min)          GitHub Pages
  host metrics, API request metrics,  ───►  collector/collect.py reads CloudWatch, SSM, EC2 ───►  site/ (static)
  self-test, alarms, backups, drills        with a read-only role (OIDC, no stored keys)          + data/status.json
```

- **Up or down** comes from a check on the server every minute (`QleverUp`). No heartbeat means down.
- **Degraded** means the service answers but the 30-minute self-test failed (health, query, write and delete round trip, disk, backup age).
- **Maintenance** is announced by the operators and shown as maintenance, not as an outage. It is left out of uptime.
- **Requests, response times and errors** come from the API: one metric line per request.
- Nothing private is published: no IP addresses, user names or query text.

The page has filters for the service, the time range (24 hours to 90 days) and which charts to show, and the incident log filters by type. Every chart has a table view, and the page follows the system's light or dark theme (toggle top right).

## Announcing maintenance

From the qlever-aws-test project:

```bash
deploy/ec2/deploy_ec2_ebs.sh maintenance start "Upgrading the instance" 60   # now, expected 60 min
deploy/ec2/deploy_ec2_ebs.sh maintenance end
deploy/ec2/deploy_ec2_ebs.sh maintenance schedule 2026-12-20T02:00Z 120 "Instance upgrade"   # shown ahead of time
```

`deploy`, `pause` and `resume` announce their own window. Alarm emails are paused while a window is open. The page picks the change up at its next run (within 30 minutes), or right away with **Actions → Update status page → Run workflow**.

## Adding a service

1. Add an entry to `services.json`:
   ```json
   { "id": "search-api", "name": "Search API", "description": "…", "type": "qlever-stack", "stack": "…", "region": "us-east-2" }
   ```
2. If it is a new kind of service, add a `collect_<type>` function to `collector/collect.py` that returns the same shape as `collect_qlever_stack` (status, components, summary, daily, hourly, fine, incidents, maintenance), and register it in `COLLECTORS`.
3. If it lives in another AWS account or region, extend the read-only role (below).

## Setup (once)

1. **AWS role:** in qlever-aws-test, run `deploy/monitoring/deploy_status_role.sh`. It creates a read-only role that only this repo's `main` branch can assume, and prints its ARN.
2. **Secret:** store that ARN as the repository secret `AWS_ROLE_ARN` (Settings → Secrets and variables → Actions).
3. **Pages:** Settings → Pages → Source: **GitHub Actions** (needs a repository admin).
4. Run the workflow once (Actions → Update status page → Run workflow).

## Run locally

```bash
pip install boto3
python collector/collect.py --config services.json --out site/data/status.json   # needs AWS credentials
python -m http.server -d site 8000                                                # open http://localhost:8000
```

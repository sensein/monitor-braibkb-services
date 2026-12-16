"""Collect the status of BrainKB's services from AWS (read-only) into one JSON file for the status page.

The services are listed in services.json. Each has a "type" with a collector below; today:
  qlever-stack   a QLever deployment from qlever-aws-test (deploy/ec2), identified by its CloudFormation stack name
To monitor another microservice, add an entry to services.json and, if it is a new kind, a collect_<type> function
that returns the same shape (see collect_qlever_stack).

For a qlever-stack service:

Runs in GitHub Actions with a read-only IAM role (OIDC). Sources, all written by the QLever stack:
  CloudWatch  namespace QLever, dimension Stack: QleverUp (every minute), SelfTestPassed (every 30 min),
              Requests / Latency / Errors4xx / Errors5xx / QueryOutOfMemory / QueryTimeouts (per request),
              MemoryUsedPercent / DataDiskUsedPercent / QleverMemoryGB (every minute)
  CloudWatch  alarms <stack>-selftest and <stack>-restore-drill
  SSM         /qlever/<stack>/maintenance (maintenance windows) and /qlever/<stack>/last-restore-drill
  EC2         newest backup snapshot (tag qlever-stack=<stack>)

Nothing private goes into the output: no addresses, user names or query text.

    python collector/collect.py --config services.json --out site/data/status.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
from pathlib import Path

import boto3

UTC = dt.timezone.utc
NS = "QLever"


def iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def floor(t: dt.datetime, seconds: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(int(t.timestamp()) // seconds * seconds, UTC)


class Metrics:
    def __init__(self, cw, stack: str):
        self.cw, self.stack = cw, stack

    def series(self, specs: dict[str, tuple[str, str]], start, end, period: int) -> dict[str, dict[int, float]]:
        """specs: key -> (metric name, statistic). Returns key -> {epoch seconds: value}."""
        queries = [{
            "Id": f"m{i}",
            "Label": key,
            "MetricStat": {"Metric": {"Namespace": NS, "MetricName": name,
                                      "Dimensions": [{"Name": "Stack", "Value": self.stack}]},
                           "Period": period, "Stat": stat},
            "ReturnData": True,
        } for i, (key, (name, stat)) in enumerate(specs.items())]
        out: dict[str, dict[int, float]] = {k: {} for k in specs}
        for chunk in (queries[i:i + 100] for i in range(0, len(queries), 100)):
            token = None
            while True:
                kw = dict(MetricDataQueries=chunk, StartTime=start, EndTime=end, ScanBy="TimestampAscending")
                if token:
                    kw["NextToken"] = token
                r = self.cw.get_metric_data(**kw)
                for res in r["MetricDataResults"]:
                    d = out[res["Label"]]
                    for t, v in zip(res["Timestamps"], res["Values"]):
                        d[int(t.timestamp())] = v
                token = r.get("NextToken")
                if not token:
                    break
        return out


def maintenance_windows(ssm, stack: str) -> list[dict]:
    try:
        v = ssm.get_parameter(Name=f"/qlever/{stack}/maintenance")["Parameter"]["Value"]
        return json.loads(v).get("windows", [])
    except ssm.exceptions.ParameterNotFound:
        return []


def in_maintenance(t0: dt.datetime, t1: dt.datetime, windows: list[dict], now: dt.datetime) -> dict | None:
    for w in windows:
        s = parse(w["start"])
        e = parse(w["end"]) if w.get("end") else now
        if s < t1 and e > t0:
            return w
    return None


def buckets(start, end, period, m, windows, now, monitoring_start):
    """One row per period: availability state plus the traffic numbers."""
    rows = []
    t = start
    while t < end:
        k = int(t.timestamp())
        t1 = t + dt.timedelta(seconds=period)
        up = m["up"].get(k)
        w = in_maintenance(t, t1, windows, now)
        if w:
            state = "maintenance"
        elif monitoring_start is None or t1 <= monitoring_start:
            state = "nodata"                     # before monitoring began
        elif up is None:
            state = "down" if t1 <= now - dt.timedelta(minutes=5) else "nodata"   # no heartbeat = down
        elif up >= 0.999:
            state = "up"
        elif up >= 0.5:
            state = "degraded"
        else:
            state = "down"
        if state == "up" and m.get("selftest", {}).get(k) == 0:
            state = "degraded"
        req = m["req"].get(k, 0.0)
        rows.append({
            "t": iso(t), "state": state,
            "up": None if up is None else round(up, 4),
            "requests": int(req),
            "p50": None if req == 0 or m["p50"].get(k) is None else round(m["p50"][k], 1),
            "p95": None if req == 0 or m["p95"].get(k) is None else round(m["p95"][k], 1),
            "errors": int(m["e5"].get(k, 0)),
            "client_errors": int(m["e4"].get(k, 0)),
            "failed_queries": int(m["oom"].get(k, 0) + m["to"].get(k, 0)),
            "mem": None if m["mem"].get(k) is None else round(m["mem"][k], 1),
            "disk": None if m["disk"].get(k) is None else round(m["disk"][k], 1),
            "qlever_gb": None if m["qgb"].get(k) is None else round(m["qgb"][k], 2),
        })
        t = t1
    return rows


def incidents(rows: list[dict], period: int) -> list[dict]:
    """Consecutive down/degraded rows become incidents (maintenance never does)."""
    out, cur = [], None
    for r in rows + [{"t": None, "state": "end"}]:
        bad = r["state"] in ("down", "degraded")
        if bad and cur and cur["kind"] == ("outage" if r["state"] == "down" else "degraded"):
            cur["end"] = r["t"]
            continue
        if cur:
            cur["end"] = iso(parse(cur["end"]) + dt.timedelta(seconds=period))
            cur["minutes"] = round((parse(cur["end"]) - parse(cur["start"])).total_seconds() / 60)
            out.append(cur)
            cur = None
        if bad:
            cur = {"kind": "outage" if r["state"] == "down" else "degraded", "start": r["t"], "end": r["t"]}
    return out


def uptime(rows: list[dict]) -> float | None:
    counted = [r for r in rows if r["state"] in ("up", "degraded", "down")]
    if not counted:
        return None
    good = sum(1 for r in counted if r["state"] != "down")
    return round(100 * good / len(counted), 3)


def collect_qlever_stack(svc: dict) -> dict:
    a = argparse.Namespace(stack=svc["stack"], region=svc.get("region", "us-east-2"))
    s = boto3.session.Session(region_name=a.region)
    cw, ssm, ec2 = s.client("cloudwatch"), s.client("ssm"), s.client("ec2")
    M = Metrics(cw, a.stack)
    now = dt.datetime.now(UTC).replace(microsecond=0)
    windows = maintenance_windows(ssm, a.stack)

    spec = {"up": ("QleverUp", "Average"), "req": ("Requests", "Sum"), "p50": ("Latency", "p50"),
            "p95": ("Latency", "p95"), "e5": ("Errors5xx", "Sum"), "e4": ("Errors4xx", "Sum"),
            "oom": ("QueryOutOfMemory", "Sum"), "to": ("QueryTimeouts", "Sum"),
            "mem": ("MemoryUsedPercent", "Average"), "disk": ("DataDiskUsedPercent", "Maximum"),
            "qgb": ("QleverMemoryGB", "Maximum"), "selftest": ("SelfTestPassed", "Minimum")}

    h_end = floor(now, 3600) + dt.timedelta(hours=1)
    h_start = h_end - dt.timedelta(days=90)
    hourly_m = M.series(spec, h_start, h_end, 3600)
    f_end = floor(now, 300) + dt.timedelta(minutes=5)
    f_start = f_end - dt.timedelta(days=7)
    fine_m = M.series(spec, f_start, f_end, 300)

    first = min(list(hourly_m["up"]) + list(fine_m["up"]) or [None]) if (hourly_m["up"] or fine_m["up"]) else None
    monitoring_start = dt.datetime.fromtimestamp(first, UTC) if first else None

    hourly = buckets(h_start, h_end, 3600, hourly_m, windows, now, monitoring_start)
    fine = buckets(f_start, f_end, 300, fine_m, windows, now, monitoring_start)

    # Daily summary for the 90-day bar: worst state of the day, uptime from the hourly rows
    days = {}
    for r in hourly:
        days.setdefault(r["t"][:10], []).append(r)
    rank = {"nodata": 0, "up": 1, "maintenance": 2, "degraded": 3, "down": 4}
    daily = []
    for d, rs in sorted(days.items()):
        worst = max(rs, key=lambda r: rank[r["state"]])["state"]
        daily.append({"date": d, "state": worst, "uptime": uptime(rs),
                      "requests": sum(r["requests"] for r in rs),
                      "maintenance_hours": sum(1 for r in rs if r["state"] == "maintenance"),
                      "errors": sum(r["errors"] for r in rs)})

    # Incidents: 5-minute detail for the last 7 days, hourly before that
    cutoff = iso(f_start)
    inc = [i for i in incidents(hourly, 3600) if i["end"] <= cutoff] + incidents(fine, 300)

    # Current state
    recent_up = [v for t, v in sorted(fine_m["up"].items()) if t >= int((now - dt.timedelta(minutes=10)).timestamp())]
    open_w = next((w for w in windows if parse(w["start"]) <= now and not w.get("end")), None)
    alarms = {al["AlarmName"]: al["StateValue"] for al in cw.describe_alarms(
        AlarmNamePrefix=a.stack + "-")["MetricAlarms"]}
    selftest_vals = [v for _, v in sorted(fine_m["selftest"].items())]
    last_selftest = selftest_vals[-1] if selftest_vals else None
    if open_w:
        state, msg = "maintenance", open_w.get("message", "Scheduled maintenance")
    elif not recent_up or recent_up[-1] < 0.5:
        state, msg = "down", "The query service is not responding."
    elif last_selftest == 0 or alarms.get(f"{a.stack}-selftest") == "ALARM":
        state, msg = "degraded", "The service answers, but the last self-test found a problem."
    else:
        state, msg = "operational", "All systems operational."

    snaps = ec2.describe_snapshots(OwnerIds=["self"], Filters=[
        {"Name": "tag:qlever-stack", "Values": [a.stack]}, {"Name": "status", "Values": ["completed"]}])["Snapshots"]
    newest = max((x["StartTime"] for x in snaps), default=None)
    try:
        drill = ssm.get_parameter(Name=f"/qlever/{a.stack}/last-restore-drill")["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        drill = None

    def window(rows, hours):
        cut = iso(now - dt.timedelta(hours=hours))
        rs = [r for r in rows if r["t"] >= cut]
        req = sum(r["requests"] for r in rs)
        p95s = [r["p95"] for r in rs if r["p95"] is not None and r["requests"]]
        return {"uptime": uptime(rs), "requests": req, "errors": sum(r["errors"] for r in rs),
                "error_rate": round(100 * sum(r["errors"] for r in rs) / req, 3) if req else None,
                "p95_ms": round(sorted(p95s)[math.ceil(0.95 * len(p95s)) - 1], 1) if p95s else None}

    components = [
        {"name": "SPARQL query service", "state": "maintenance" if open_w else ("up" if recent_up and recent_up[-1] >= 0.5 else "down"),
         "detail": "QLever answers health checks every minute"},
        {"name": "API self-test", "state": "unknown" if last_selftest is None else ("up" if last_selftest == 1 else "degraded"),
         "detail": "Health, query, write and delete round trip every 30 minutes"},
        {"name": "Backups", "state": "unknown" if not newest else ("up" if now - newest < dt.timedelta(hours=36) else "degraded"),
         "detail": f"Newest snapshot {iso(newest)}" if newest else "No completed snapshot yet"},
        {"name": "Restore drill", "state": "unknown" if not drill else ("up" if "PASSED" in drill else "degraded"),
         "detail": (drill.split(":")[0] + (" passed" if "PASSED" in drill else " failed")) if drill else "Not run yet"},
    ]

    return {
        "status": {"state": state, "message": msg,
                   "maintenance": open_w},
        "components": components,
        "summary": {"24h": window(fine, 24), "7d": window(fine, 24 * 7), "30d": window(hourly, 24 * 30),
                    "90d": window(hourly, 24 * 90)},
        "monitoring_since": iso(monitoring_start) if monitoring_start else None,
        "maintenance": [w for w in windows if w.get("end") is None or parse(w["end"]) >= now - dt.timedelta(days=90)],
        "incidents": sorted(inc, key=lambda i: i["start"], reverse=True),
        "daily": daily, "hourly": hourly, "fine": fine,
    }


COLLECTORS = {"qlever-stack": collect_qlever_stack}
RANK = {"operational": 0, "maintenance": 1, "unknown": 2, "degraded": 3, "down": 4}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="services.json")
    ap.add_argument("--out", default="site/data/status.json")
    a = ap.parse_args()
    cfg = json.loads(Path(a.config).read_text())
    services = []
    for svc in cfg["services"]:
        meta = {k: svc.get(k) for k in ("id", "name", "description", "type")}
        try:
            data = COLLECTORS[svc["type"]](svc)
        except Exception as e:   # one broken collector must not take the whole page down
            print(f"{svc['id']}: collector failed: {type(e).__name__}: {e}")
            data = {"status": {"state": "unknown", "message": "Status could not be collected."},
                    "components": [], "summary": {}, "maintenance": [], "incidents": [], "daily": [],
                    "hourly": [], "fine": [], "monitoring_since": None}
        services.append({**meta, **data})
        print(f"{svc['id']}: {data['status']['state']}; {len(data['incidents'])} incidents")
    worst = max(services, key=lambda x: RANK.get(x["status"]["state"], 2))["status"]["state"] if services else "unknown"
    out = {"generated_at": iso(dt.datetime.now(UTC).replace(microsecond=0)), "title": cfg.get("title", "Service status"),
           "overall": worst, "services": services}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, separators=(",", ":")))
    print(f"wrote {a.out}: overall {worst}")


if __name__ == "__main__":
    main()

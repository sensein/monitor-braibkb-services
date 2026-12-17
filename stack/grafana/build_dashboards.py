#!/usr/bin/env python3
"""Generates the Grafana dashboards in dashboards/ (run after editing: python3 build_dashboards.py).

brainkb-status.json   public home page: current state, maintenance, uptime, availability, traffic, errors
brainkb-service.json  one service in depth: routes, status codes, host, containers, self-test

Colors follow the BrainKB status palette: up #0aac23, degraded #fbb315, down #dc3c3d, maintenance #6a4ce2;
series blue #257de0, orange #f47230, aqua #00b894. One y-axis per panel.
"""
import json
from pathlib import Path

OUT = Path(__file__).parent / "dashboards"
DS = {"type": "prometheus", "uid": "prometheus"}
UP, WARN, DOWN, MAINT, NODATA = "#0aac23", "#fbb315", "#dc3c3d", "#6a4ce2", "#9aa0a6"
BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"
STATE_MAP = [{"type": "value", "options": {
    "0": {"text": "Down", "color": DOWN, "index": 0},
    "1": {"text": "Up", "color": UP, "index": 1},
    "2": {"text": "Maintenance", "color": MAINT, "index": 2}}}]

_id = 0


def nid():
    global _id
    _id += 1
    return _id


def q(expr, legend="", ref="A", instant=False, fmt="time_series", interval=""):
    t = {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": ref, "format": fmt}
    if instant:
        t["instant"], t["range"] = True, False
    if interval:
        t["interval"] = interval
    return t


def panel(kind, title, x, y, w, h, targets, desc="", **kw):
    p = {"id": nid(), "type": kind, "title": title, "description": desc, "datasource": DS,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets}
    p.update(kw)
    return p


def fixed(color):
    return {"mode": "fixed", "fixedColor": color}


def override_color(regex, color):
    return {"matcher": {"id": "byRegexp", "options": regex},
            "properties": [{"id": "color", "value": fixed(color)}]}


def timeseries(title, x, y, w, h, targets, unit="short", label="", desc="", overrides=None, bars=False,
               color=BLUE, stack=False, minv=0, maxv=None):
    custom = {"drawStyle": "bars" if bars else "line", "lineWidth": 2, "fillOpacity": 80 if bars else 0,
              "pointSize": 8, "showPoints": "never", "spanNulls": False, "axisLabel": label,
              "axisPlacement": "left", "gradientMode": "none", "barAlignment": 0,
              "stacking": {"mode": "normal" if stack else "none"}}
    defaults = {"unit": unit, "custom": custom, "color": fixed(color) if color else {"mode": "palette-classic"},
                "min": minv}
    if maxv is not None:
        defaults["max"] = maxv
    return panel("timeseries", title, x, y, w, h, targets, desc,
                 fieldConfig={"defaults": defaults, "overrides": overrides or []},
                 options={"legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                          "tooltip": {"mode": "multi", "sort": "desc"}})


def stat(title, x, y, w, h, targets, unit="short", desc="", mappings=None, thresholds=None, decimals=None,
         color_mode="value", text_mode="auto", no_value="No data yet", graph=False, text=None,
         orientation="auto"):
    defaults = {"unit": unit, "mappings": mappings or [], "noValue": no_value,
                "thresholds": {"mode": "absolute", "steps": thresholds or [{"color": "text", "value": None}]},
                "color": {"mode": "thresholds"}}
    if decimals is not None:
        defaults["decimals"] = decimals
    return panel("stat", title, x, y, w, h, targets, desc,
                 fieldConfig={"defaults": defaults, "overrides": []},
                 options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                          "colorMode": color_mode, "graphMode": "area" if graph else "none", "justifyMode": "auto",
                          "textMode": text_mode, "orientation": orientation, "wideLayout": True,
                          "showPercentChange": False, **({"text": text} if text else {})})


def table(title, x, y, w, h, targets, desc="", no_value="", rename=None, hide=None):
    org = {"excludeByName": {k: True for k in (hide or [])}, "renameByName": rename or {}, "indexByName": {}}
    return panel("table", title, x, y, w, h, targets, desc,
                 fieldConfig={"defaults": {"noValue": no_value, "custom": {"align": "auto"}}, "overrides": []},
                 options={"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
                 transformations=[{"id": "merge", "options": {}}, {"id": "organize", "options": org}])


def row(title, y, collapsed=False, panels=None):
    return {"id": nid(), "type": "row", "title": title, "collapsed": collapsed,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": panels or []}


def service_var(multi):
    return {"name": "service", "label": "Service", "type": "query", "datasource": DS,
            "query": {"query": "label_values(brainkb_service_info, service)", "refId": "service"},
            "definition": "label_values(brainkb_service_info, service)", "refresh": 2, "sort": 1,
            "multi": multi, "includeAll": multi, "allValue": ".*" if multi else None,
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]} if multi else {}}


def dashboard(uid, title, panels, templating, desc, links=None):
    return {"uid": uid, "title": title, "description": desc, "tags": ["brainkb"], "timezone": "browser",
            "editable": False, "graphTooltip": 1, "refresh": "1m", "schemaVersion": 39, "version": 1,
            "time": {"from": "now-24h", "to": "now"},
            "timepicker": {"refresh_intervals": ["30s", "1m", "5m", "15m", "1h"]},
            "templating": {"list": templating}, "panels": panels, "links": links or [],
            "annotations": {"list": [
                {"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"}, "enable": True,
                 "hide": True, "iconColor": "rgba(0, 211, 255, 1)", "name": "Annotations & Alerts", "type": "dashboard"},
                {"name": "Maintenance", "datasource": DS, "enable": True, "iconColor": MAINT,
                 "expr": 'brainkb:service_maintenance{service=~"$service"} == 1', "step": "60s",
                 "titleFormat": "Maintenance", "textFormat": "{{service}}: planned work, not a failure",
                 "useValueForTime": False}]}}


SEL = 'service=~"$service"'
RATE = "$__rate_interval"
# One info series per service, the newest: right after a rename (and a Prometheus restart) the old name lingers
# for a few minutes, and two series for one service would make every join below fail.
def latest_info(sel=""):
    return f"(topk by (service) (1, timestamp(brainkb_service_info{sel})) * 0 + 1)"


NAMED = f"* on (service) group_left (name) {latest_info()}"   # adds the display name to a per-service series

# ------------------------------------------------------------------ overview (signed-in users)
y = 0
status = [
    panel("text", "", 0, y, 24, 3, [], options={"mode": "html", "content": (
        '<div style="display:flex;align-items:center;gap:16px;height:100%">'
        '<img src="/public/img/brainkb/logo-light.png" alt="BrainKB" style="height:56px">'
        '<div><div style="font-size:20px;font-weight:600">BrainKB service status</div>'
        '<div style="opacity:.75">Live health of BrainKB services. '
        '<b style="color:#6a4ce2">Maintenance</b> is planned work (upgrades, instance changes) and is not counted as '
        'downtime. Drag across any chart to zoom; use the time picker for minutes to 90 days.</div></div>'
        '<a href="/manage/" target="_self" style="margin-left:auto;border:1px solid #257de0;color:#257de0;border-radius:4px;'
        'padding:6px 14px;text-decoration:none;font-weight:500;white-space:nowrap">Manage services</a></div>')},
          transparent=True),
]
y += 3
status.append(stat("Current status", 0, y, 24, 4,
                   [q(f'brainkb:service_state{{{SEL}}} {NAMED}', "{{name}}", instant=True)],
                   mappings=STATE_MAP, color_mode="background", text_mode="value_and_name", text={"titleSize": 18, "valueSize": 28},
                   orientation="horizontal",
                   desc="From the health check run every 30 s by the monitoring stack. Maintenance means planned work."))
y += 4
status.append(table("Maintenance in progress", 0, y, 12, 4,
                    [q(f'brainkb_maintenance_info{{{SEL}}}', instant=True, fmt="table")],
                    no_value="No maintenance in progress", hide=["Time", "Value", "__name__", "job", "instance"],
                    rename={"service": "Service", "message": "What is happening", "expected_end": "Expected back (UTC)"}))
status.append(table("Planned maintenance (next 7 days)", 12, y, 12, 4,
                    [q(f'brainkb_maintenance_scheduled{{{SEL}}}', instant=True, fmt="table")],
                    no_value="Nothing scheduled", hide=["Time", "Value", "__name__", "job", "instance"],
                    rename={"service": "Service", "message": "What", "start": "Starts (UTC)",
                            "expected_end": "Expected end (UTC)"}))
y += 4
UPT = [{"color": DOWN, "value": None}, {"color": WARN, "value": 99}, {"color": UP, "value": 99.9}]
for i, (label, rng) in enumerate([("24 hours", "24h"), ("7 days", "7d"), ("30 days", "30d"), ("90 days", "90d")]):
    status.append(stat(f"Uptime, {label}", i * 6, y, 6, 4,
                       [q(f'avg_over_time(brainkb:service_up_counted{{{SEL}}}[{rng}]) * 100', "{{service}}", instant=True)],
                       unit="percent", decimals=2, thresholds=UPT, text_mode="value_and_name",
                       desc="Share of health checks that passed. Maintenance windows are left out."))
y += 4
status.append(panel("state-timeline", "Availability", 0, y, 24, 6,
                    [q(f'brainkb:service_state{{{SEL}}}', "{{service}}", interval="1m")],
                    "Green up, red down, violet maintenance, empty no data. Drag to zoom into a period.",
                    fieldConfig={"defaults": {"mappings": STATE_MAP, "color": {"mode": "thresholds"},
                                              "thresholds": {"mode": "absolute", "steps": [{"color": NODATA, "value": None}]},
                                              "custom": {"fillOpacity": 85, "lineWidth": 0}, "noValue": "No data yet"},
                                 "overrides": []},
                    options={"mergeValues": True, "showValue": "never", "alignValue": "left", "rowHeight": 0.8,
                             "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                             "tooltip": {"mode": "single"}}))
y += 6
status += [
    stat("Requests (selected range)", 0, y, 6, 4,
         [q(f'sum(increase(http_requests_total{{{SEL}}}[$__range]))', instant=True)], decimals=0, no_value="0"),
    stat("Server error rate (selected range)", 6, y, 6, 4,
         [q(f'100 * sum(increase(http_requests_total{{{SEL},status=~"5.."}}[$__range])) / '
            f'clamp_min(sum(increase(http_requests_total{{{SEL}}}[$__range])), 1)', instant=True)],
         unit="percent", decimals=2, no_value="0",
         thresholds=[{"color": UP, "value": None}, {"color": WARN, "value": 1}, {"color": DOWN, "value": 5}]),
    stat("p95 response time (selected range)", 12, y, 6, 4,
         [q(f'histogram_quantile(0.95, sum by (le) (increase(http_request_duration_seconds_bucket{{{SEL}}}[$__range])))',
            instant=True)], unit="s", decimals=2, no_value="–"),
    stat("Health check response time", 18, y, 6, 4,
         [q(f'avg(probe_duration_seconds{{job="probes",{SEL}}})', instant=True)], unit="s", decimals=3,
         graph=True, desc="Time for the monitoring stack to get an answer from the health URL."),
]
y += 4
status += [
    timeseries("Requests per minute", 0, y, 12, 8,
               [q(f'sum by (service) (rate(http_requests_total{{{SEL}}}[{RATE}])) * 60', "{{service}}")],
               label="requests / min", color=None),
    timeseries("Response time, p50 and p95", 12, y, 12, 8,
               [q(f'histogram_quantile(0.5, sum by (le, service) (rate(http_request_duration_seconds_bucket{{{SEL}}}[{RATE}])))',
                  "{{service}} p50"),
                q(f'histogram_quantile(0.95, sum by (le, service) (rate(http_request_duration_seconds_bucket{{{SEL}}}[{RATE}])))',
                  "{{service}} p95", ref="B")],
               unit="s", label="seconds", desc="Measured at the server; excludes network time.", color=None,
               overrides=[override_color("/p50$/", BLUE), override_color("/p95$/", ORANGE)]),
]
y += 8
status += [
    timeseries("Errors per minute", 0, y, 12, 8,
               [q(f'sum by (service) (rate(http_requests_total{{{SEL},status=~"5.."}}[{RATE}])) * 60', "{{service}} server errors (5xx)"),
                q(f'sum by (service, kind) (rate(query_failures_total{{{SEL}}}[{RATE}])) * 60', "{{service}} failed queries: {{kind}}", ref="B")],
               label="errors / min", color=None, desc="Server errors and failed queries (out of memory, timeout).",
               overrides=[override_color("/5xx/", DOWN), override_color("/out_of_memory/", ORANGE),
                          override_color("/timeout/", WARN), override_color("/qlever_error/", BLUE)]),
    stat("Self-test", 12, y, 4, 4, [q(f'brainkb_selftest_passed{{{SEL}}}', "{{service}}", instant=True)],
         mappings=[{"type": "value", "options": {"1": {"text": "Passed", "color": UP}, "0": {"text": "Failed", "color": DOWN}}}],
         color_mode="background", text_mode="value_and_name", text={"titleSize": 13, "valueSize": 22},
         desc="End-to-end check (query, write, read, delete, disk, backups) run by the service every 30 min."),
    stat("Last self-test", 16, y, 4, 4, [q(f'time() - brainkb_selftest_timestamp_seconds{{{SEL}}}', "{{service}}", instant=True)],
         unit="s", decimals=0, text_mode="value_and_name",
         thresholds=[{"color": "text", "value": None}, {"color": WARN, "value": 3600}, {"color": DOWN, "value": 7200}]),
    stat("Newest backup", 20, y, 4, 4, [q(f'brainkb_backup_age_hours{{{SEL}}}', "{{service}}", instant=True)],
         unit="h", decimals=0, text_mode="value_and_name",
         thresholds=[{"color": UP, "value": None}, {"color": WARN, "value": 30}, {"color": DOWN, "value": 36}]),
    stat("Registered services", 12, y + 4, 12, 4, [q("count(count by (service) (brainkb_service_info))", instant=True)], decimals=0,
         desc="Services that registered with the monitoring stack."),
]
y += 8
# Databases: PostgreSQL through postgres-exporter (the agent's postgres profile), graph stores through the
# textfile metrics their hosts write (brainkb_graph_records, brainkb_backup_age_hours). Empty until a service
# registers such an endpoint.
status += [
    row("Databases", y),
    stat("PostgreSQL", 0, y + 1, 6, 4, [q(f'pg_up{{{SEL}}}', "{{service}}", instant=True)],
         mappings=[{"type": "value", "options": {"1": {"text": "Up", "color": UP}, "0": {"text": "Down", "color": DOWN}}}],
         color_mode="background", text_mode="value_and_name", text={"titleSize": 13, "valueSize": 22}, no_value="No exporter",
         desc="Whether postgres-exporter can reach the database."),
    timeseries("PostgreSQL connections", 6, y + 1, 9, 8,
               [q(f'sum by (service, state) (pg_stat_activity_count{{{SEL}}})', "{{service}} {{state}}")],
               label="connections", color=None, desc="Open connections by state."),
    timeseries("PostgreSQL database size", 15, y + 1, 9, 8,
               [q(f'sum by (service, datname) (pg_database_size_bytes{{{SEL},datname!~"template.*"}})', "{{service}} {{datname}}")],
               unit="bytes", label="size", color=None),
    stat("Graph records", 0, y + 5, 6, 4, [q(f'brainkb_graph_records{{{SEL}}}', "{{service}}", instant=True)],
         decimals=0, text_mode="value_and_name", no_value="No data",
         desc="Records (quads) in the graph store, counted every 15 minutes on its server."),
]
STATUS = dashboard("brainkb-status", "BrainKB overview", status, [service_var(True)],
                   "All services: state, uptime, traffic, errors, checks.",
                   links=[{"title": "Service details", "type": "link", "url": "/d/brainkb-service?${service:queryparam}&${__url_time_range}",
                           "icon": "dashboard", "targetBlank": False}])

# ------------------------------------------------------------------ service details
_id = 0
S = 'service="$service"'
y = 0
detail = [row("Traffic", y)]
y += 1
detail += [
    timeseries("Requests per minute by route (top 10)", 0, y, 12, 8,
               [q(f'topk(10, sum by (route) (rate(http_requests_total{{{S}}}[{RATE}])) * 60)', "{{route}}")],
               label="requests / min", color=None),
    timeseries("Requests per minute by status", 12, y, 12, 8,
               [q(f'sum by (class) (label_replace(rate(http_requests_total{{{S}}}[{RATE}]), "class", "${{1}}xx", "status", "(.)..")) * 60',
                  "{{class}}")],
               label="requests / min", color=None,
               overrides=[override_color("2xx", UP), override_color("3xx", AQUA), override_color("4xx", WARN),
                          override_color("5xx", DOWN)]),
]
y += 8
detail += [
    timeseries("p95 response time by route (top 10)", 0, y, 12, 8,
               [q(f'topk(10, histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket{{{S}}}[{RATE}]))))',
                  "{{route}}")], unit="s", label="seconds", color=None),
    timeseries("Failed queries per minute", 12, y, 12, 8,
               [q(f'sum by (kind) (rate(query_failures_total{{{S}}}[{RATE}])) * 60', "{{kind}}")],
               label="failures / min", color=None, bars=True, stack=True,
               overrides=[override_color("out_of_memory", ORANGE), override_color("timeout", WARN),
                          override_color("qlever_error", BLUE)]),
]
y += 8
detail += [
    timeseries("Requests in progress", 0, y, 8, 7, [q(f'sum(http_requests_in_progress{{{S}}})', "in progress")],
               label="requests"),
    timeseries("Data sent", 8, y, 8, 7, [q(f'sum(rate(http_response_bytes_total{{{S}}}[{RATE}]))', "bytes / s")],
               unit="Bps", label="bytes / s"),
    timeseries("Health check response time", 16, y, 8, 7,
               [q(f'probe_duration_seconds{{job="probes",{S}}}', "health check")], unit="s", label="seconds"),
]
y += 7
detail.append(row("Host", y))
y += 1
FS = f'{S},component="node",fstype!~"tmpfs|overlay|squashfs|nsfs|ramfs"'
detail += [
    timeseries("CPU used", 0, y, 8, 8,
               [q(f'100 * (1 - avg(rate(node_cpu_seconds_total{{{S},mode="idle"}}[{RATE}])))', "CPU")],
               unit="percent", label="%", maxv=100),
    timeseries("Memory used", 8, y, 8, 8,
               [q(f'100 * (1 - node_memory_MemAvailable_bytes{{{S}}} / node_memory_MemTotal_bytes{{{S}}})', "memory")],
               unit="percent", label="%", maxv=100),
    timeseries("Disk used by mount", 16, y, 8, 8,
               [q(f'100 * (1 - node_filesystem_avail_bytes{{{FS}}} / node_filesystem_size_bytes{{{FS}}})', "{{mountpoint}}")],
               unit="percent", label="%", maxv=100, color=None),
]
y += 8
detail += [
    timeseries("Load (1 min)", 0, y, 8, 7, [q(f'node_load1{{{S}}}', "load")], label="load"),
    timeseries("Network received", 8, y, 8, 7,
               [q(f'sum(rate(node_network_receive_bytes_total{{{S},device!~"lo|veth.*|docker.*|br-.*"}}[{RATE}]))', "received")],
               unit="Bps", label="bytes / s"),
    timeseries("Network sent", 16, y, 8, 7,
               [q(f'sum(rate(node_network_transmit_bytes_total{{{S},device!~"lo|veth.*|docker.*|br-.*"}}[{RATE}]))', "sent")],
               unit="Bps", label="bytes / s", color=ORANGE),
]
y += 7
detail.append(row("Containers", y))
y += 1
detail += [
    timeseries("Memory by container", 0, y, 12, 8,
               [q(f'sum by (name) (container_memory_working_set_bytes{{{S},name!=""}})', "{{name}}")],
               unit="bytes", label="bytes", color=None),
    timeseries("CPU by container", 12, y, 12, 8,
               [q(f'sum by (name) (rate(container_cpu_usage_seconds_total{{{S},name!=""}}[{RATE}]))', "{{name}}")],
               unit="short", label="CPU cores", color=None),
]
y += 8
detail.append(row("Checks", y))
y += 1
detail += [
    table("Self-test checks", 0, y, 12, 7, [q(f'brainkb_selftest_check_passed{{{S}}}', instant=True, fmt="table")],
          no_value="No self-test results yet", hide=["Time", "__name__", "job", "instance", "service", "component"],
          rename={"check": "Check", "Value": "Passed (1) / failed (0)"}),
    timeseries("Health check result", 12, y, 12, 7, [q(f'brainkb:service_state{{{S}}}', "state")],
               label="0 down, 1 up, 2 maint.", maxv=2, desc="0 down, 1 up, 2 maintenance."),
]
DETAIL = dashboard("brainkb-service", "BrainKB service details", detail, [service_var(False)],
                   "One service in depth: traffic, host, containers and checks.",
                   links=[{"title": "Status overview", "type": "link", "url": "/d/brainkb-status?${__url_time_range}",
                           "icon": "dashboard", "targetBlank": False}])

# ------------------------------------------------------------------ public status page
# Shared as a Grafana public dashboard (access token in public.json): visitors see only these panels and cannot
# run their own queries. Public dashboards don't support template variables, so this one has none.
_id = 0
ALL = 'service=~".+"'
STATE = f'brainkb:service_state{{{ALL}}}'
y = 0
# Only services an admin marked public (on /manage) reach the public page, even in its queries
# (@ end(): today's visibility and names apply to the whole time range, so history shows for every public service)
PUB_INFO = latest_info('{public="true"} @ end()')
PUB_NAMED = f'* on (service) group_left (name) {PUB_INFO}'
public = [
    panel("text", "", 0, y, 24, 3, [], options={"mode": "html", "content": (
        '<div style="display:flex;flex-direction:column;justify-content:center;height:100%">'
        '<div style="font-size:22px;font-weight:600">Service status</div>'
        '<div style="opacity:.75">Whether BrainKB services are up right now, and how reliable they have been. '
        '<b style="color:#6a4ce2">Maintenance</b> is planned work, not a failure, and is not counted as downtime.</div></div>')}, transparent=True),
]
y += 3
# One line for the whole site: anything down beats maintenance beats all up
public.append(stat("", 0, y, 24, 2, [q(
    f'(clamp_max(count(({STATE} {PUB_NAMED}) == 0), 1)) or (clamp_max(count(({STATE} {PUB_NAMED}) == 2), 1) * 2) '
    f'or (count({STATE} {PUB_NAMED}) * 0)', instant=True)],
    mappings=[{"type": "value", "options": {
        "0": {"text": "All services are operational", "color": UP, "index": 0},
        "1": {"text": "Some services are down", "color": DOWN, "index": 1},
        "2": {"text": "Planned maintenance in progress", "color": MAINT, "index": 2}}}],
    color_mode="background", text_mode="value", text={"valueSize": 20}, no_value="Checking..."))
y += 2
# One row per service. Every query keeps only the name label so the table can join them.
def per_service(expr, ref):
    return q(f'max by (name) ({expr} {PUB_NAMED})', ref=ref, instant=True, fmt="table")
COUNTED = f'brainkb:service_up_counted{{{ALL}}}'
SINCE = (f'((time() - max_over_time(timestamp(changes({STATE}[2m]) > 0)[30d:1m])) '
         f'or (time() - min_over_time(timestamp({STATE})[30d:1m])))')
def col(name, *props):
    return {"matcher": {"id": "byName", "options": name}, "properties": list(props)}
public.append(panel(
    "table", "Services", 0, y, 24, 13,      # tall enough for 10 services without scrolling
    [per_service(STATE, "A"), per_service(f'avg_over_time({COUNTED}[30d]) * 100', "B"),
     per_service(f'sum_over_time((1 - {COUNTED})[30d:1m]) * 60', "C"), per_service(SINCE, "D")],
    "Checked every 30 seconds. Uptime and downtime cover the last 30 days and leave out planned maintenance.",
    fieldConfig={"defaults": {"noValue": "–", "custom": {"align": "left", "cellOptions": {"type": "auto"}}},
                 "overrides": [
                     col("Status", {"id": "mappings", "value": STATE_MAP},
                         {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                         {"id": "color", "value": {"mode": "thresholds"}},
                         {"id": "thresholds", "value": {"mode": "absolute", "steps": [{"color": NODATA, "value": None}]}},
                         {"id": "custom.width", "value": 180}),
                     col("Uptime (30 days)", {"id": "unit", "value": "percent"}, {"id": "decimals", "value": 2},
                         {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                         {"id": "color", "value": {"mode": "thresholds"}},
                         {"id": "thresholds", "value": {"mode": "absolute", "steps": UPT}}),
                     col("Downtime (30 days)", {"id": "unit", "value": "dtdurations"}, {"id": "noValue", "value": "None"}),
                     col("In this state for", {"id": "unit", "value": "dtdurations"}),
                 ]},
    options={"showHeader": True, "cellHeight": "md", "footer": {"show": False},
             "sortBy": [{"displayName": "Service", "desc": False}]},
    transformations=[{"id": "merge", "options": {}},
                     {"id": "organize", "options": {
                         "excludeByName": {"Time": True},
                         "indexByName": {"name": 0, "Value #A": 1, "Value #B": 2, "Value #C": 3, "Value #D": 4},
                         "renameByName": {"name": "Service", "Value #A": "Status", "Value #B": "Uptime (30 days)",
                                          "Value #C": "Downtime (30 days)", "Value #D": "In this state for"}}}]))
y += 13
public.append(panel("state-timeline", "Availability, last 30 days", 0, y, 24, 12,
                    [q(f'{STATE} {PUB_NAMED}', "{{name}}", interval="5m")],
                    "Green up, red down, violet maintenance, gray no data.",
                    fieldConfig={"defaults": {"mappings": STATE_MAP, "color": {"mode": "thresholds"},
                                              "thresholds": {"mode": "absolute", "steps": [{"color": NODATA, "value": None}]},
                                              "custom": {"fillOpacity": 85, "lineWidth": 0}, "noValue": "No data yet"},
                                 "overrides": []},
                    options={"mergeValues": True, "showValue": "never", "alignValue": "left", "rowHeight": 0.7,
                             "legend": {"showLegend": False},
                             "tooltip": {"mode": "single"}}))
PUBLIC = dashboard("brainkb-public", "BrainKB status", public, [], "Public status of BrainKB services.")
PUBLIC["refresh"] = "1m"
PUBLIC["time"] = {"from": "now-30d", "to": "now"}
PUBLIC["annotations"]["list"][1]["expr"] = f'brainkb:service_maintenance == 1 and on (service) {PUB_INFO}'

if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for name, d in (("brainkb-status.json", STATUS), ("brainkb-service.json", DETAIL), ("brainkb-public.json", PUBLIC)):
        (OUT / name).write_text(json.dumps(d, indent=1) + "\n")
        print("wrote", OUT / name)

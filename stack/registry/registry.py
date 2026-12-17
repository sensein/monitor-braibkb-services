"""Service registry for the BrainKB monitoring stack.

Every REFRESH_SECONDS:
  1. reads the registered services: SSM parameters under REGISTRY_SSM_PATH (one JSON document per service,
     written by each service's deploy) plus any *.json files in REGISTRY_DIR (for services outside AWS);
  2. writes Prometheus file_sd target files to TARGETS_DIR: scrape.json (exporters) and probes.json (health URLs);
  3. reads each service's maintenance windows (SSM parameter or inline) and serves them on :9105/metrics:

  brainkb_service_info{service,name,description,public}  1 per registered service (public="true": on the public page)
  brainkb_maintenance{service}                    1 while a maintenance window is open, else 0
  brainkb_maintenance_info{service,message,expected_end}       1 per open window
  brainkb_maintenance_scheduled{service,message,start,expected_end}  1 per window starting in the next 7 days
  brainkb_registry_last_success_timestamp_seconds / brainkb_registry_errors_total

A service document:
  {"id": "graph-database", "name": "Graph database", "description": "Monitoring BrainKB",
   "health_url": "http://10.0.1.5/health", "probe_module": "http_2xx",
   "targets": {"node": "10.0.1.5:9100", "app": "10.0.1.5:9101", "containers": "10.0.1.5:9102"},
   "maintenance_parameter": "/qlever/qlever-ec2/maintenance"}
Maintenance JSON (SSM or inline "maintenance"): {"windows": [{"start", "end"?, "expected_end"?, "message", "planned"?}]}
A service is on the public status page unless it says "public": false.

Admins also manage services, visibility and maintenance on the /manage page (manage.py, port 9106): those live in
MANAGED_FILE and are merged in here.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import manage

SSM_PATH = os.environ.get("REGISTRY_SSM_PATH", "/brainkb/monitoring/services").rstrip("/")
USE_SSM = os.environ.get("REGISTRY_SSM", "auto").lower()          # auto | true | false
REG_DIR = os.environ.get("REGISTRY_DIR", "/registry.d")
OUT = os.environ.get("TARGETS_DIR", "/targets")
EVERY = int(os.environ.get("REFRESH_SECONDS", "30"))
PORT = int(os.environ.get("REGISTRY_PORT", "9105"))
MANAGE_PORT = int(os.environ.get("MANAGE_PORT", "9106"))
UTC = dt.timezone.utc

state = {"text": "", "errors": 0, "last_ok": 0.0, "services": []}
_refresh_lock = threading.Lock()
_ssm = None


def ssm():
    global _ssm
    if _ssm is None:
        import boto3
        _ssm = boto3.client("ssm")
    return _ssm


def log(msg):
    print(f"{dt.datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def load_services() -> list[dict]:
    found = {}
    for f in sorted(glob.glob(os.path.join(REG_DIR, "*.json"))):
        try:
            d = json.load(open(f))
            for s in (d if isinstance(d, list) else [d]):
                found[s["id"]] = s
        except Exception as e:                      # one bad file must not hide the others
            state["errors"] += 1
            log(f"skip {f}: {e}")
    if USE_SSM in ("true", "auto"):
        try:
            pages = ssm().get_paginator("get_parameters_by_path").paginate(Path=SSM_PATH, Recursive=True)
            for page in pages:
                for p in page["Parameters"]:
                    try:
                        s = json.loads(p["Value"])
                        found[s["id"]] = s
                    except Exception as e:
                        state["errors"] += 1
                        log(f"skip {p['Name']}: {e}")
        except Exception as e:
            if USE_SSM == "true":
                raise
            if not found:
                log(f"SSM registry not readable ({type(e).__name__}); using {REG_DIR} only")
    try:
        found.update(manage.load()["services"])     # added by admins on /manage
    except Exception as e:
        state["errors"] += 1
        log(f"managed services: {e}")
    return list(found.values())


def windows_for(s: dict, managed: dict) -> list[dict]:
    windows = list(managed["maintenance"].get(s["id"], []))     # set by admins on /manage
    if "maintenance" in s:
        return windows + (s["maintenance"] or {}).get("windows", [])
    name = s.get("maintenance_parameter")
    if not name:
        return windows
    try:
        return windows + json.loads(ssm().get_parameter(Name=name)["Parameter"]["Value"]).get("windows", [])
    except Exception as e:
        if "ParameterNotFound" not in type(e).__name__ and "ParameterNotFound" not in str(e):
            state["errors"] += 1
            log(f"maintenance {name}: {e}")
        return windows


def parse(t: str) -> dt.datetime:
    return dt.datetime.fromisoformat(t.replace("Z", "+00:00"))


def esc(v) -> str:
    return str(v or "").replace("\\", "\\\\").replace("\n", " ").replace('"', '\\"')


def write_json(name: str, data) -> None:
    os.makedirs(OUT, exist_ok=True)
    tmp = os.path.join(OUT, f".{name}.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, os.path.join(OUT, name))      # atomic: Prometheus never reads half a file


def refresh() -> None:
    with _refresh_lock:
        _refresh()


def _refresh() -> None:
    services = load_services()
    managed = manage.load()
    now = dt.datetime.now(UTC)
    scrape, probes = [], []
    lines = ["# TYPE brainkb_service_info gauge", "# TYPE brainkb_maintenance gauge",
             "# TYPE brainkb_maintenance_info gauge", "# TYPE brainkb_maintenance_scheduled gauge"]
    for s in services:
        sid = s["id"]
        for component, target in (s.get("targets") or {}).items():
            labels = {"service": sid, "component": component}
            if component == "app" and s.get("app_metrics_path"):
                labels["__metrics_path__"] = s["app_metrics_path"]
            scrape.append({"targets": [target], "labels": labels})
        if s.get("health_url"):
            probes.append({"targets": [s["health_url"]],
                           "labels": {"service": sid, "__param_module": s.get("probe_module", "http_2xx")}})
        public = "true" if manage.is_public(s, managed) else "false"
        lines.append(f'brainkb_service_info{{service="{esc(sid)}",name="{esc(manage.display_name(s, managed))}",'
                     f'description="{esc(s.get("description"))}",public="{public}"}} 1')
        active = 0
        for w in windows_for(s, managed):
            try:
                start = parse(w["start"])
                end = parse(w["end"]) if w.get("end") else None
            except Exception:
                continue
            if start <= now and (end is None or end > now):
                active = 1
                lines.append(f'brainkb_maintenance_info{{service="{esc(sid)}",message="{esc(w.get("message"))}",'
                             f'expected_end="{esc(w.get("expected_end"))}"}} 1')
            elif now < start <= now + dt.timedelta(days=7):
                lines.append(f'brainkb_maintenance_scheduled{{service="{esc(sid)}",message="{esc(w.get("message"))}",'
                             f'start="{esc(w["start"])}",expected_end="{esc(w.get("expected_end"))}"}} 1')
        lines.append(f'brainkb_maintenance{{service="{esc(sid)}"}} {active}')
    write_json("scrape.json", scrape)
    write_json("probes.json", probes)
    state["last_ok"] = time.time()
    state["services"] = services
    lines += ["# TYPE brainkb_registry_services gauge", f"brainkb_registry_services {len(services)}"]
    state["text"] = "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] not in ("/metrics", "/"):
            self.send_error(404)
            return
        body = (state["text"] +
                "# TYPE brainkb_registry_last_success_timestamp_seconds gauge\n"
                f"brainkb_registry_last_success_timestamp_seconds {state['last_ok']}\n"
                "# TYPE brainkb_registry_errors_total counter\n"
                f"brainkb_registry_errors_total {state['errors']}\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class ManageHandler(BaseHTTPRequestHandler):
    def _go(self):
        try:
            manage.handle(self, lambda: state["services"], refresh)
        except Exception as e:
            log(f"manage: {type(e).__name__}: {e}")
            try:
                self.send_error(500)
            except Exception:
                pass

    do_GET = do_POST = _go

    def log_message(self, *a):
        pass


def main():
    threading.Thread(target=ThreadingHTTPServer(("", PORT), Handler).serve_forever, daemon=True).start()
    threading.Thread(target=ThreadingHTTPServer(("", MANAGE_PORT), ManageHandler).serve_forever, daemon=True).start()
    log(f"registry: SSM {SSM_PATH} ({USE_SSM}), files {REG_DIR}, every {EVERY}s, metrics on :{PORT}")
    last = None
    while True:
        try:
            refresh()
            n = state["text"].count("brainkb_service_info{")
            if n != last:
                log(f"{n} service(s) registered")
                last = n
        except Exception as e:
            state["errors"] += 1
            log(f"refresh failed: {e}")
        time.sleep(EVERY)


if __name__ == "__main__":
    main()

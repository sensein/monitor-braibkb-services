"""Service management page for BrainKB monitoring admins, served at /manage/ (through the gateway).

Admins (Grafana org Admin or Grafana server admin, checked by asking Grafana about the visitor's own session)
can:
  - add, edit and remove services: name, health or API endpoint, check type, optional metrics endpoints;
  - choose which services appear on the public status page;
  - schedule maintenance for any service, including self-registered ones such as the graph database;
  - add and remove the people who may sign in (People). Super admins come from the deploy config
    (SUPER_ADMINS = GRAFANA_USERS) and cannot be removed here.

Sign-in through BrainKB (sso.py): BrainKB SuperAdmins and Admins get in with that role; anyone else needs an
account added on People.

Everything is kept in one JSON file on the data volume (MANAGED_FILE):
  {"services":    {"<id>": {service document, as in registry.py}},
   "overrides":   {"<id>": {"public": true|false, "name": "..."}},          # for services registered by their own deploy
   "maintenance": {"<id>": [{"start", "end"?, "message"}]}}
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import base64
import re
import secrets
import threading
import urllib.parse
import urllib.request

import sso

MANAGED_FILE = os.environ.get("MANAGED_FILE", "/managed/services.json")
GRAFANA_URL = os.environ.get("GRAFANA_URL", "http://grafana:3000").rstrip("/")
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://prometheus:9090").rstrip("/")
ADMIN_AUTH = "Basic " + base64.b64encode(f"admin:{os.environ.get('GRAFANA_ADMIN_PASSWORD', '')}".encode()).decode()
SUPER = {i.split(":")[0].strip().lower() for i in re.split(r"[,;\s]+", os.environ.get("SUPER_ADMINS", "")) if "@" in i}
ROLES = ("Admin", "Editor", "Viewer")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
UTC = dt.timezone.utc
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
TARGET_RE = re.compile(r"^[A-Za-z0-9.\-]+:[0-9]{1,5}$")
CHECKS = {"http_2xx": "Answers with HTTP 2xx",
          "storage_ok": "Answers 2xx and reports \"storage\": \"ok\" (BrainKB graph API /health)",
          "reachable": "Answers at all, also with a login request (401/403): services behind a login",
          "postgres_up": "PostgreSQL answers (postgres-exporter's /metrics reports pg_up 1)"}
_lock = threading.Lock()


# ---------- storage ----------

def load() -> dict:
    try:
        with open(MANAGED_FILE) as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {}
    for k in ("services", "overrides", "maintenance", "sso_granted"):
        d.setdefault(k, {})
    return d


def save(d: dict) -> None:
    os.makedirs(os.path.dirname(MANAGED_FILE), exist_ok=True)
    tmp = MANAGED_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, MANAGED_FILE)


# ---------- auth: ask Grafana who the visitor is ----------

def grafana_get(path: str, cookie: str):
    req = urllib.request.Request(GRAFANA_URL + path, headers={"Cookie": cookie, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def grafana_admin(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(GRAFANA_URL + path, data=data, method=method,
                                 headers={"Authorization": ADMIN_AUTH, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def admin_user(headers) -> dict | None:
    """The signed-in user if they are an admin, else None: by their BrainKB sign-in, or their Grafana session."""
    email = sso.read_session(sso.cookies(headers).get(sso.COOKIE, ""))
    if email:
        try:
            user = grafana_admin("GET", "/api/users/lookup?loginOrEmail=" + urllib.parse.quote(email))
            if user.get("isGrafanaAdmin"):
                return user
            orgs = grafana_admin("GET", f"/api/users/{user['id']}/orgs")
            if any(o.get("role") == "Admin" for o in orgs):
                return user
        except Exception:
            pass
        return None
    cookie = headers.get("Cookie", "")
    if "grafana_session" not in cookie:
        return None
    try:
        user = grafana_get("/api/user", cookie)
        if user.get("isGrafanaAdmin"):
            return user
        orgs = grafana_get("/api/user/orgs", cookie)
        if any(o.get("role") == "Admin" for o in orgs):
            return user
    except Exception:
        return None
    return None


def signed_in(headers) -> bool:
    if sso.read_session(sso.cookies(headers).get(sso.COOKIE, "")):
        return True
    try:
        grafana_get("/api/user", headers.get("Cookie", ""))
        return True
    except Exception:
        return False


# ---------- helpers ----------

def current_states() -> dict:
    try:
        q = urllib.parse.urlencode({"query": "brainkb:service_state"})
        with urllib.request.urlopen(f"{PROMETHEUS_URL}/api/v1/query?{q}", timeout=5) as r:
            res = json.load(r)["data"]["result"]
        return {x["metric"].get("service"): int(float(x["value"][1])) for x in res}
    except Exception:
        return {}


def check_now(url: str, module: str) -> str:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "brainkb-monitoring"})
        with urllib.request.urlopen(req, timeout=8) as r:
            body = r.read(65536).decode("utf-8", "replace")
            if module == "storage_ok" and not re.search(r'"storage": ?"ok"', body):
                return f"reachable (HTTP {r.status}) but the response does not report \"storage\": \"ok\""
            return f"OK, HTTP {r.status}"
    except urllib.error.HTTPError as e:
        if module == "reachable" and e.code in (401, 403):
            return f"OK, asks for a login (HTTP {e.code})"
        return f"answered HTTP {e.code}"
    except Exception as e:
        return f"not reachable from the monitoring server ({type(e).__name__})"


def parse_local(v: str) -> str | None:
    """'YYYY-MM-DDTHH:MM' from a datetime-local field, taken as UTC -> ISO string."""
    v = (v or "").strip()
    if not v:
        return None
    return dt.datetime.fromisoformat(v).replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")


e = html.escape
STATE_TXT = {0: ("Down", "#dc3c3d"), 1: ("Up", "#0aac23"), 2: ("Maintenance", "#6a4ce2")}

CSS = """
*{box-sizing:border-box}body{margin:0;font:15px/1.5 Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
color:#24292e;background:#f4f5f5}header{display:flex;align-items:center;justify-content:space-between;
padding:16px 24px}header img{height:56px;display:block}header nav{display:flex;align-items:center;gap:4px}
header nav a{padding:6px 12px;border-radius:2px;color:#24292e;text-decoration:none;font-weight:500}
header nav a:hover{background:rgba(36,41,46,.08)}header nav a.out{margin-left:12px;border:1px solid #1f62e0;color:#1f62e0}
header nav a.out:hover{background:rgba(31,98,224,.08)}main{max-width:1280px;margin:20px auto 40px;padding:0 24px}
h1{font-size:22px;font-weight:600;margin:0 0 4px}p.lead{margin:0 0 20px;color:#57606a}
.card{background:#fff;border:1px solid rgba(36,41,46,.12);border-radius:2px;padding:16px 20px;margin-bottom:20px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px 8px;border-bottom:1px solid #eef0f2;
vertical-align:top}th{font-size:13px;color:#57606a;font-weight:600}td small{color:#57606a}
.pill{display:inline-block;padding:1px 9px;border-radius:10px;font-size:13px;font-weight:600;color:#fff}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#eef0f2;color:#57606a}
.tag.pub{background:#e3effc;color:#1b5fae}a.btn,button{display:inline-block;padding:4px 12px;border-radius:2px;font-size:14px;
border:1px solid #257de0;background:#257de0;color:#fff;font:inherit;font-weight:500;text-decoration:none;cursor:pointer}
a.btn.sec,button.sec{background:#fff;color:#257de0}button.danger{background:#fff;color:#dc3c3d;border-color:#dc3c3d}
form.inline{display:inline}label{display:block;font-weight:600;margin:14px 0 4px}label small{font-weight:400;color:#57606a}
input[type=text],input[type=url],input[type=datetime-local],select,textarea{width:100%;padding:8px 10px;
border:1px solid rgba(36,41,46,.3);border-radius:2px;font:inherit;background:#fff}.row{display:grid;
grid-template-columns:1fr 1fr 1fr;gap:14px}.check{display:flex;gap:8px;align-items:center;margin-top:16px;
font-weight:600}.msg{padding:10px 14px;border-radius:6px;margin-bottom:16px;background:#e3effc;color:#1b5fae}
.msg.err{background:#fde8e8;color:#a32222}form.rename{display:flex;gap:6px}form.rename input{width:170px;padding:3px 8px}.actions{display:flex;gap:8px;flex-wrap:wrap}
"""


# Grafana's sign-out, which also ends the BrainKB sign-in (GF_AUTH_SIGNOUT_REDIRECT_URL -> /manage/sso/logout)
SIGN_OUT = '<a class="out" href="/logout">Sign out</a>'
ADMIN_NAV = '<a href="/manage/">Services</a><a href="/manage/people">People</a><a href="/d/brainkb-status">Dashboards</a>'


def page(title: str, body: str, msg: str = "", err: bool = False, admin: bool = True) -> str:
    """admin=False: a page anyone may reach (sign-in errors, not allowed): only the link to the public status page."""
    note = f'<div class="msg{" err" if err else ""}">{e(msg)}</div>' if msg else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)} · BrainKB monitoring</title>
<link rel="icon" href="/public/img/fav32.png"><style>{CSS}</style></head><body>
<header><a href="{"/manage/" if admin else "/"}"><img src="/public/img/brainkb/logo-light.png" alt="BrainKB"></a>
<nav>{ADMIN_NAV if admin else ""}<a href="/">Public status page</a>{SIGN_OUT if admin else ""}</nav></header>
<main>{note}{body}</main></body></html>"""


# ---------- views ----------

def all_services(registered: list[dict], d: dict) -> list[dict]:
    """Every service the registry knows, marked with where it comes from and whether it is public."""
    out = []
    for s in registered:
        s = dict(s)
        sid = s["id"]
        s["_managed"] = sid in d["services"]
        s["_public"] = is_public(s, d)
        s["_deploy_name"] = s.get("name", sid)
        s["name"] = display_name(s, d)
        out.append(s)
    return sorted(out, key=lambda s: s.get("name", s["id"]).lower())


def display_name(s: dict, d: dict) -> str:
    """The name shown everywhere: an admin's rename on /manage wins over the name its deploy registered."""
    return d["overrides"].get(s["id"], {}).get("name") or s.get("name") or s["id"]


def is_public(s: dict, d: dict) -> bool:
    ov = d["overrides"].get(s["id"], {})
    if "public" in ov:
        return bool(ov["public"])
    return bool(s.get("public", True))      # self-registered services are public unless switched off here


def view_list(registered: list[dict], msg="", err=False) -> str:
    d = load()
    states = current_states()
    rows = []
    for s in all_services(registered, d):
        sid = s["id"]
        st = states.get(sid)
        pill = (f'<span class="pill" style="background:{STATE_TXT[st][1]}">{STATE_TXT[st][0]}</span>'
                if st in STATE_TXT else '<span class="tag">No data yet</span>')
        src = '<span class="tag">Added here</span>' if s["_managed"] else '<span class="tag">Registered by its deploy</span>'
        pub = '<span class="tag pub">Public</span>' if s["_public"] else '<span class="tag">Team only</span>'
        windows = d["maintenance"].get(sid, [])
        maint = f"<br><small>{len(windows)} maintenance window(s) set here</small>" if windows else ""
        edit = (f'<a class="btn sec" href="/manage/edit?id={urllib.parse.quote(sid)}">Edit</a>' if s["_managed"] else
                f'<form class="inline" method="post" action="/manage/public"><input type="hidden" name="id" value="{e(sid)}">'
                f'<input type="hidden" name="public" value="{"0" if s["_public"] else "1"}">'
                f'<button class="sec">{"Hide from public page" if s["_public"] else "Show on public page"}</button></form>'
                f'<form class="inline rename" method="post" action="/manage/rename"><input type="hidden" name="id" value="{e(sid)}">'
                f'<input type="text" name="name" value="{e(s["name"])}" aria-label="Name" placeholder="{e(s["_deploy_name"])}">'
                f'<button class="sec">Rename</button></form>')
        rows.append(f"""<tr><td><b>{e(s.get("name", sid))}</b><br><small>{e(sid)}</small></td>
<td>{pill}{maint}</td><td><small>{e(s.get("health_url", "-"))}</small><br><small>{e(CHECKS.get(s.get("probe_module", "http_2xx"), ""))}</small></td>
<td>{pub}<br>{src}</td><td><div class="actions">{edit}
<a class="btn sec" href="/manage/maintenance?id={urllib.parse.quote(sid)}">Maintenance</a></div></td></tr>""")
    table = ("<table><tr><th>Service</th><th>Now</th><th>Checked endpoint</th><th>Visibility</th><th></th></tr>"
             + "".join(rows) + "</table>") if rows else "<p>No services yet.</p>"
    return page("Services", f"""<h1>Monitored services</h1>
<p class="lead">Add a service by its health or API endpoint; it appears on the dashboards within a minute.
Only services marked <b>Public</b> are shown on the public status page.</p>
<div class="card">{table}</div><a class="btn" href="/manage/edit">Add a service</a>""", msg, err)


def view_edit(s: dict | None, msg="", err=False) -> str:
    s = s or {}
    t = s.get("targets") or {}
    new = not s.get("id")
    opts = "".join(f'<option value="{k}"{" selected" if s.get("probe_module", "http_2xx") == k else ""}>{e(v)}</option>'
                   for k, v in CHECKS.items())
    idfield = (f'<input type="text" name="id" required pattern="[a-z0-9][a-z0-9-]{{0,47}}" placeholder="e.g. ingest-api" value="{e(s.get("id", ""))}">'
               if new else f'<input type="text" value="{e(s["id"])}" disabled><input type="hidden" name="id" value="{e(s["id"])}">')
    delete = "" if new else f"""<form method="post" action="/manage/delete" onsubmit="return confirm('Stop monitoring this service?')">
<input type="hidden" name="id" value="{e(s["id"])}"><button class="danger">Remove service</button></form>"""
    return page("Edit service", f"""<h1>{"Add a service" if new else "Edit " + e(s.get("name", s["id"]))}</h1>
<p class="lead">The health or API endpoint is checked every 30 seconds from the monitoring server.</p>
<div class="card"><form method="post" action="/manage/save">
<div class="row"><div><label>Display name</label><input type="text" name="name" required value="{e(s.get("name", ""))}" placeholder="e.g. Ingest API"></div>
<div><label>ID <small>lowercase letters, digits, dashes</small></label>{idfield}</div>
<div><label>Description <small>optional</small></label><input type="text" name="description" value="{e(s.get("description", ""))}"></div></div>
<label>Health or API endpoint <small>full URL, e.g. https://api.brainkb.org/health</small></label>
<input type="url" name="health_url" required value="{e(s.get("health_url", ""))}">
<label>Counts as up when it</label><select name="probe_module">{opts}</select>
<div class="check"><input type="checkbox" id="pub" name="public" value="1"{" checked" if s.get("public") else ""}>
<label for="pub" style="margin:0">Show on the public status page</label></div>
<details style="margin-top:18px"{" open" if t else ""}><summary><b>Metrics endpoints</b> <small>optional: request rates, latency, CPU and memory on the dashboards</small></summary>
<div class="row"><div><label>App metrics <small>host:port (Prometheus format)</small></label><input type="text" name="t_app" value="{e(t.get("app", ""))}" placeholder="10.0.1.5:9101"></div>
<div><label>Host metrics <small>node-exporter host:port</small></label><input type="text" name="t_node" value="{e(t.get("node", ""))}" placeholder="10.0.1.5:9100"></div>
<div><label>Container metrics <small>cAdvisor host:port</small></label><input type="text" name="t_containers" value="{e(t.get("containers", ""))}" placeholder="10.0.1.5:9102"></div></div>
<label>Database metrics <small>exporter host:port, e.g. postgres-exporter :9187</small></label><input type="text" name="t_database" value="{e(t.get("database", ""))}" placeholder="10.0.1.5:9187">
<label>App metrics path <small>default /metrics</small></label><input type="text" name="app_metrics_path" value="{e(s.get("app_metrics_path", ""))}" placeholder="/metrics"></details>
<div class="actions" style="margin-top:20px"><button>Save and check now</button><a class="btn sec" href="/manage/">Cancel</a></div>
</form></div>{delete}""", msg, err)


def view_maintenance(sid: str, registered: list[dict], msg="", err=False) -> str:
    d = load()
    s = next((x for x in registered if x["id"] == sid), {"id": sid, "name": sid})
    rows = "".join(f"""<tr><td>{e(w.get("message", ""))}</td><td>{e(w["start"])}</td><td>{e(w.get("end") or "until removed")}</td>
<td><form class="inline" method="post" action="/manage/maintenance/delete"><input type="hidden" name="id" value="{e(sid)}">
<input type="hidden" name="index" value="{i}"><button class="danger">Remove</button></form></td></tr>"""
                   for i, w in enumerate(d["maintenance"].get(sid, [])))
    table = (f"<table><tr><th>Message</th><th>Start (UTC)</th><th>End (UTC)</th><th></th></tr>{rows}</table>"
             if rows else "<p>No maintenance windows set here.</p>")
    extra = ("<p><small>This service's own deploy can also schedule maintenance; both kinds count.</small></p>"
             if s.get("maintenance_parameter") else "")
    return page("Maintenance", f"""<h1>Maintenance: {e(s.get("name", sid))}</h1>
<p class="lead">While a window is open the service shows <b style="color:#6a4ce2">Maintenance</b> instead of down,
and the time does not count against its uptime.</p>{extra}
<div class="card">{table}</div>
<div class="card"><form method="post" action="/manage/maintenance/add"><input type="hidden" name="id" value="{e(sid)}">
<label>Message <small>shown on the dashboards</small></label><input type="text" name="message" required placeholder="Upgrading the database">
<div class="row"><div><label>Start (UTC) <small>empty: now</small></label><input type="datetime-local" name="start"></div>
<div><label>End (UTC) <small>empty: until removed</small></label><input type="datetime-local" name="end"></div><div></div></div>
<div class="actions" style="margin-top:18px"><button>Add maintenance window</button><a class="btn sec" href="/manage/">Back</a></div>
</form></div>""", msg, err)


def view_people(me: dict, msg="", err=False) -> str:
    try:
        users = grafana_admin("GET", "/api/org/users")
    except Exception as ex:
        return page("People", f"<h1>People</h1><p>Could not read accounts from Grafana ({e(type(ex).__name__)}).</p>")
    rows = []
    for u in sorted(users, key=lambda u: (u.get("email") or u.get("login") or "").lower()):
        login = (u.get("login") or "").lower()
        email = (u.get("email") or login).lower()
        if login == "admin":
            continue                          # the built-in break-glass account
        fixed = email in SUPER or login in SUPER
        granted = load()["sso_granted"].get(email)
        if fixed or granted == "SuperAdmin":
            why = "set in the deploy config" if fixed else "BrainKB SuperAdmin"
            role = f'<span class="tag pub">Super admin</span><br><small>{why}</small>'
            act = ""
        elif granted:
            role = f'<span class="tag pub">{e(granted)}</span><br><small>from their BrainKB role</small>'
            act = ""
        else:
            opts = "".join(f'<option{" selected" if u.get("role") == r else ""}>{r}</option>' for r in ROLES)
            role = (f'<form class="inline" method="post" action="/manage/people/role"><input type="hidden" name="uid" value="{u["userId"]}">'
                    f'<select name="role" onchange="this.form.submit()" style="width:auto">{opts}</select></form>')
            act = ("" if u["userId"] == me.get("id") else
                   f'<form class="inline" method="post" action="/manage/people/remove" onsubmit="return confirm(\'Remove {e(email)}?\')">'
                   f'<input type="hidden" name="uid" value="{u["userId"]}"><button class="danger">Remove</button></form>')
        age = u.get("lastSeenAtAge") or ""
        seen = "never signed in" if not age or age.startswith("10 years") else f"last seen {e(age)} ago"
        rows.append(f"<tr><td><b>{e(email)}</b><br><small>{seen}</small></td><td>{role}</td><td>{act}</td></tr>")
    how = ("People sign in with their BrainKB account (Globus). BrainKB SuperAdmins and Admins get in "
           "automatically; anyone else needs to be listed here, with the email of their BrainKB account."
           if sso.ENABLED else "People sign in with this email address and a password generated when you add them.")
    return page("People", f"""<h1>People</h1>
<p class="lead">Who may sign in. {how} <b>Admin</b>: manage services and people. <b>Editor</b>: edit dashboards.
<b>Viewer</b>: view dashboards.</p>
<div class="card"><table><tr><th>Email</th><th>Role</th><th></th></tr>{"".join(rows)}</table></div>
<div class="card"><form method="post" action="/manage/people/add"><div class="row">
<div><label>Email <small>{"of their BrainKB account" if sso.ENABLED else "used to sign in"}</small></label>
<input type="text" name="email" required placeholder="name@example.org"></div>
<div><label>Role</label><select name="role">{"".join(f"<option>{r}</option>" for r in ROLES)}</select></div>
<div style="display:flex;align-items:flex-end"><button>Add person</button></div></div></form></div>""", msg, err)


def do_people_add(f: dict) -> tuple[str, bool]:
    email = f.get("email", "").strip().lower()
    role = f.get("role") if f.get("role") in ROLES else "Viewer"
    if not EMAIL_RE.match(email):
        return "Enter an email address.", True
    try:
        grafana_admin("GET", "/api/users/lookup?loginOrEmail=" + urllib.parse.quote(email))
        return f"{email} already has an account.", True
    except urllib.error.HTTPError as ex:
        if ex.code != 404:
            raise
    pw = secrets.token_urlsafe(18)
    uid = grafana_admin("POST", "/api/admin/users",
                        {"name": email.split("@")[0], "email": email, "login": email, "password": pw, "OrgId": 1})["id"]
    grafana_admin("PATCH", f"/api/org/users/{uid}", {"role": role})
    _forget_sso_grant(email)
    if sso.ENABLED:
        return f"Added {email} as {role}. They can now sign in with their BrainKB account.", False
    return f"Added {email} as {role}. Their password (shown once, send it privately): {pw}", False


def _not_fixed(uid: str) -> dict:
    u = grafana_admin("GET", f"/api/users/{int(uid)}")
    if (u.get("email") or "").lower() in SUPER or (u.get("login") or "").lower() in SUPER or u.get("login") == "admin":
        raise PermissionError("super admins are set in the deploy config")
    return u


def do_people_role(f: dict, me: dict) -> tuple[str, bool]:
    role = f.get("role")
    if role not in ROLES:
        return "Unknown role.", True
    try:
        u = _not_fixed(f.get("uid", "0"))
    except PermissionError as ex:
        return str(ex).capitalize() + ".", True
    if u.get("id") == me.get("id") and role != "Admin":
        return "You can't remove your own Admin role; ask another admin.", True
    grafana_admin("PATCH", f"/api/org/users/{u['id']}", {"role": role})
    _forget_sso_grant(u.get("email"))      # set by an admin now, not by a BrainKB role
    return f"{u.get('email')} is now {role}.", False


def do_people_remove(f: dict, me: dict) -> tuple[str, bool]:
    try:
        u = _not_fixed(f.get("uid", "0"))
    except PermissionError as ex:
        return str(ex).capitalize() + ".", True
    if u.get("id") == me.get("id"):
        return "You can't remove yourself.", True
    grafana_admin("DELETE", f"/api/admin/users/{u['id']}")
    return f"Removed {u.get('email')}. They can no longer sign in.", False


def _forget_sso_grant(email: str | None) -> None:
    if not email:
        return
    with _lock:
        d = load()
        if d["sso_granted"].pop(email.lower(), None):
            save(d)


def sso_admit(claims: dict) -> tuple[str | None, str]:
    """Decide whether the person BrainKB signed in may use monitoring, and give their Grafana account the
    matching role. Returns (email or None, message for a refusal)."""
    email = str(claims.get("sub", "")).strip().lower()
    roles = set(claims.get("roles") or [])
    grant = "SuperAdmin" if ("SuperAdmin" in roles or email in SUPER) else "Admin" if "Admin" in roles else None
    try:
        user = grafana_admin("GET", "/api/users/lookup?loginOrEmail=" + urllib.parse.quote(email))
    except urllib.error.HTTPError as ex:
        if ex.code != 404:
            raise
        user = None
    with _lock:
        d = load()
        before = d["sso_granted"].get(email)
        if grant:
            if not user:
                uid = grafana_admin("POST", "/api/admin/users", {
                    "name": claims.get("name") or email.split("@")[0], "email": email, "login": email,
                    "password": secrets.token_urlsafe(24), "OrgId": 1})["id"]
            else:
                uid = user["id"]
            grafana_admin("PATCH", f"/api/org/users/{uid}", {"role": "Admin"})
            grafana_admin("PUT", f"/api/admin/users/{uid}/permissions", {"isGrafanaAdmin": grant == "SuperAdmin"})
            if before != grant:
                d["sso_granted"][email] = grant
                save(d)
            return email, ""
        if before and user:
            # Their access came from a BrainKB role they no longer have.
            grafana_admin("DELETE", f"/api/admin/users/{user['id']}")
            d["sso_granted"].pop(email, None)
            save(d)
            user = None
    if user:
        return email, ""
    return None, (f"{email} has no access to BrainKB monitoring. BrainKB SuperAdmins and Admins get in "
                  "automatically; ask an admin to add you on the People page.")


def handle_sso(h, path: str, qs: dict) -> None:
    secure = sso.PUBLIC_URL.startswith("https://")

    def respond(code: int, headers: list, body: str = ""):
        b = body.encode()
        h.send_response(code)
        for k, v in headers:
            h.send_header(k, v)
        h.send_header("Cache-Control", "no-store")
        h.send_header("Content-Length", str(len(b)))
        h.end_headers()
        if b:
            h.wfile.write(b)

    def html(code: int, title: str, text: str, extra=()):
        respond(code, [("Content-Type", "text/html; charset=utf-8"), *extra],
                page(title, f"<h1>{e(title)}</h1><p>{e(text)}</p><p><a class=\"btn\" href=\"/\">Status page</a> "
                            f"<a class=\"btn sec\" href=\"/manage/sso/start\">Try again</a></p>", admin=False))

    if path == "/manage/sso/check":          # asked by the gateway on every signed-in request
        email = sso.read_session(sso.cookies(h.headers).get(sso.COOKIE, ""))
        respond(200, [("X-BrainKB-User", email)] if email else [])
        return
    if path == "/manage/sso/logout":
        respond(303, [("Location", "/"),
                      ("Set-Cookie", sso.cookie_header(sso.COOKIE, "", 0, secure)),
                      ("Set-Cookie", sso.cookie_header("grafana_session", "", 0, secure))])
        return
    if not sso.ENABLED:
        respond(303, [("Location", "/login?local=1")])
        return
    if path == "/manage/sso/start":
        try:
            url = sso.start()
        except Exception as ex:
            html(502, "Sign-in is unavailable", f"Could not reach BrainKB's sign-in ({ex}).")
            return
        respond(303, [("Location", url),
                      ("Set-Cookie", sso.cookie_header(sso.PENDING, sso.new_pending(), 900, secure))])
        return
    if path == "/manage/sso/callback":
        if not sso.cookies(h.headers).get(sso.PENDING):
            html(400, "Sign-in expired", "This sign-in didn't start in this browser, or took too long.")
            return
        try:
            claims = sso.finish(qs.get("code", ""))
            email, refusal = sso_admit(claims)
        except Exception as ex:
            html(502, "Sign-in failed", str(ex), [("Set-Cookie", sso.cookie_header(sso.PENDING, "", 0, secure))])
            return
        if not email:
            html(403, "No access", refusal, [("Set-Cookie", sso.cookie_header(sso.PENDING, "", 0, secure))])
            return
        # Back to where they were headed (Grafana's redirect_to cookie, a local path), else the overview.
        to = urllib.parse.unquote(sso.cookies(h.headers).get("redirect_to", ""))
        if not to.startswith("/") or to.startswith("//") or to.startswith("/login"):
            to = "/d/brainkb-status"
        respond(303, [("Location", to),
                      ("Set-Cookie", sso.cookie_header(sso.COOKIE, sso.make_session(email), sso.SESSION_SECONDS, secure)),
                      ("Set-Cookie", sso.cookie_header(sso.PENDING, "", 0, secure))])
        return
    respond(404, [])


# ---------- actions ----------

def do_save(f: dict) -> tuple[dict, str, bool]:
    sid = f.get("id", "").strip()
    if not ID_RE.match(sid):
        return {}, "The ID may use lowercase letters, digits and dashes.", True
    url = f.get("health_url", "").strip()
    if not re.match(r"^https?://", url):
        return {}, "The endpoint must start with http:// or https://", True
    module = f.get("probe_module", "http_2xx")
    if module not in CHECKS:
        module = "http_2xx"
    targets = {}
    for k in ("app", "node", "containers", "database"):
        v = f.get(f"t_{k}", "").strip()
        if v:
            if not TARGET_RE.match(v):
                return {}, f"Metrics endpoint '{v}' must be host:port.", True
            targets[k] = v
    s = {"id": sid, "name": f.get("name", "").strip() or sid, "description": f.get("description", "").strip(),
         "health_url": url, "probe_module": module, "public": f.get("public") == "1", "source": "manage"}
    if targets:
        s["targets"] = targets
    if f.get("app_metrics_path", "").strip():
        s["app_metrics_path"] = f["app_metrics_path"].strip()
    with _lock:
        d = load()
        d["services"][sid] = s
        save(d)
    return s, f"Saved {s['name']}. Check now: {check_now(url, module)}.", False


def do_delete(sid: str) -> str:
    with _lock:
        d = load()
        d["services"].pop(sid, None)
        d["maintenance"].pop(sid, None)
        d["overrides"].pop(sid, None)
        save(d)
    return f"Stopped monitoring {sid}. Its history stays in Prometheus until it ages out."


def do_rename(sid: str, name: str) -> str:
    """Rename a service its deploy registered; an empty name goes back to the deploy's."""
    name = name.strip()[:80]
    with _lock:
        d = load()
        ov = d["overrides"].setdefault(sid, {})
        if name:
            ov["name"] = name
        else:
            ov.pop("name", None)
        save(d)
    return f"Renamed {sid} to {name}." if name else f"{sid} uses the name its deploy registered again."


def do_public(sid: str, public: bool) -> str:
    with _lock:
        d = load()
        d["overrides"].setdefault(sid, {})["public"] = public
        save(d)
    return f"{sid} is now {'shown on' if public else 'hidden from'} the public status page."


def do_maint_add(f: dict) -> tuple[str, bool]:
    sid = f.get("id", "")
    try:
        start = parse_local(f.get("start")) or dt.datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        end = parse_local(f.get("end"))
    except ValueError:
        return "Dates must look like 2026-12-31T14:00.", True
    if end and end <= start:
        return "The end must be after the start.", True
    w = {"start": start, "message": f.get("message", "").strip() or "Maintenance"}
    if end:
        w["end"] = w["expected_end"] = end
    with _lock:
        d = load()
        d["maintenance"].setdefault(sid, []).append(w)
        save(d)
    return "Maintenance window added.", False


def do_maint_delete(sid: str, index: str) -> str:
    with _lock:
        d = load()
        ws = d["maintenance"].get(sid, [])
        try:
            ws.pop(int(index))
        except (ValueError, IndexError):
            pass
        if not ws:
            d["maintenance"].pop(sid, None)
        save(d)
    return "Maintenance window removed."


# ---------- HTTP ----------

def handle(h, registered_fn, refresh_fn) -> None:
    """Serve one /manage request on BaseHTTPRequestHandler h."""
    path, _, query = h.path.partition("?")
    qs = dict(urllib.parse.parse_qsl(query))
    if path.startswith("/manage/sso/"):
        handle_sso(h, path, qs)
        return

    def send(body: str, code: int = 200):
        b = body.encode()
        h.send_response(code)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Frame-Options", "DENY")
        h.send_header("Content-Length", str(len(b)))
        h.end_headers()
        h.wfile.write(b)

    def redirect(to: str):
        h.send_response(303)
        h.send_header("Location", to)
        h.send_header("Content-Length", "0")
        h.end_headers()

    me = admin_user(h.headers)
    if not me:
        if signed_in(h.headers):
            send(page("Not allowed", "<h1>Admins only</h1><p>Managing services and people needs the Admin role. "
                      "Ask an admin to give you that role.</p>", admin=False), 403)
        else:
            h.send_response(303)
            h.send_header("Location", "/login")
            h.send_header("Set-Cookie", "redirect_to=%2Fmanage%2F; Path=/; HttpOnly; SameSite=Lax")  # Grafana returns here
            h.send_header("Content-Length", "0")
            h.end_headers()
        return

    if h.command == "POST":
        # same-site check: a form on another site must not act with an admin's cookie
        origin = h.headers.get("Origin") or h.headers.get("Referer") or ""
        host = h.headers.get("X-Forwarded-Host") or h.headers.get("Host", "")
        if origin and urllib.parse.urlparse(origin).netloc != host:
            send(page("Refused", "<h1>Refused</h1><p>Cross-site request.</p>"), 403)
            return
        n = min(int(h.headers.get("Content-Length") or 0), 65536)
        f = dict(urllib.parse.parse_qsl(h.rfile.read(n).decode("utf-8", "replace")))
        if path == "/manage/save":
            s, msg, err = do_save(f)
            if err:
                send(view_edit(f | {"targets": {k: f.get(f"t_{k}", "") for k in ("app", "node", "containers", "database")}}, msg, True), 400)
                return
            refresh_fn()
            send(view_list(registered_fn(), msg))
        elif path == "/manage/delete":
            msg = do_delete(f.get("id", ""))
            refresh_fn()
            send(view_list(registered_fn(), msg))
        elif path == "/manage/rename":
            msg = do_rename(f.get("id", ""), f.get("name", ""))
            refresh_fn()
            send(view_list(registered_fn(), msg))
        elif path == "/manage/public":
            msg = do_public(f.get("id", ""), f.get("public") == "1")
            refresh_fn()
            send(view_list(registered_fn(), msg))
        elif path.startswith("/manage/people/"):
            action = {"/manage/people/add": lambda: do_people_add(f),
                      "/manage/people/role": lambda: do_people_role(f, me),
                      "/manage/people/remove": lambda: do_people_remove(f, me)}.get(path)
            if not action:
                send(page("Not found", "<h1>Not found</h1>"), 404)
                return
            try:
                msg, err = action()
            except Exception as ex:
                msg, err = f"Grafana refused the change ({type(ex).__name__}).", True
            send(view_people(me, msg, err), 400 if err else 200)
        elif path == "/manage/maintenance/add":
            msg, err = do_maint_add(f)
            refresh_fn()
            send(view_maintenance(f.get("id", ""), registered_fn(), msg, err), 400 if err else 200)
        elif path == "/manage/maintenance/delete":
            msg = do_maint_delete(f.get("id", ""), f.get("index", ""))
            refresh_fn()
            send(view_maintenance(f.get("id", ""), registered_fn(), msg))
        else:
            send(page("Not found", "<h1>Not found</h1>"), 404)
        return

    if path in ("/manage", "/manage/"):
        send(view_list(registered_fn()))
    elif path == "/manage/edit":
        sid = qs.get("id")
        s = load()["services"].get(sid) if sid else None
        if sid and not s:
            send(view_list(registered_fn(), "Services registered by their own deploy are edited there; "
                                             "here you can set visibility and maintenance.", True), 400)
            return
        send(view_edit(s))
    elif path == "/manage/maintenance":
        send(view_maintenance(qs.get("id", ""), registered_fn()))
    elif path == "/manage/people":
        send(view_people(me))
    else:
        send(page("Not found", "<h1>Not found</h1>"), 404)

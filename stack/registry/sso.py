"""Sign-in through BrainKB's user-management (its Globus sign-in), for Grafana and the admin page.

Flow (BRAINKB_AUTH_URL set):
  /login                   the gateway sends Grafana's sign-in page here: /manage/sso/start
  /manage/sso/start        asks BrainKB for a sign-in URL (POST /api/auth/cli/start, provider globus, return_to
                           = PUBLIC_URL/manage/sso/callback) and sends the browser there
  /manage/sso/callback     BrainKB sends the browser back with ?code=. The code becomes a refresh token
                           (POST /api/auth/cli/exchange) and that an access token for "monitoring"
                           (POST /api/auth/exchange), which says who the person is and their BrainKB roles.
                           Who gets in:
                             - BrainKB SuperAdmin, or listed in SUPER_ADMINS: monitoring super admin
                             - BrainKB Admin: monitoring Admin
                             - anyone else: only with an account an admin added on /manage -> People
                           Then a signed cookie (bkb_monitoring) is set for 12 hours.
  /manage/sso/check        the gateway asks this on each request carrying the cookie; it answers with the
                           person's email in X-BrainKB-User, which Grafana's auth proxy trusts
  /manage/sso/logout       Grafana's sign-out ends here: the cookie is cleared

BrainKB needs, in its user-management settings: PUBLIC_URL/manage/sso/callback in
USERMANAGEMENT_CLI_RETURN_URLS and "monitoring" in USERMANAGEMENT_TOKEN_AUDIENCES.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

AUTH_URL = os.environ.get("BRAINKB_AUTH_URL", "").rstrip("/")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
PROVIDER = os.environ.get("BRAINKB_AUTH_PROVIDER", "globus")
AUDIENCE = os.environ.get("BRAINKB_AUTH_AUDIENCE", "monitoring")
ENABLED = bool(AUTH_URL)
COOKIE = "bkb_monitoring"
PENDING = "bkb_monitoring_pending"
SESSION_SECONDS = 12 * 3600
# Signs the session cookie. Derived from the Grafana admin password, so it stays the same across restarts
# without another secret to manage, and changes (signing everyone out) when that password changes.
_KEY = hashlib.sha256(b"brainkb-monitoring-sso:" + os.environ.get("GRAFANA_ADMIN_PASSWORD", "").encode()).digest()


def callback_url() -> str:
    return f"{PUBLIC_URL}/manage/sso/callback"


# ---------- session cookie ----------

def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_session(email: str) -> str:
    body = _b64(json.dumps({"e": email, "x": int(time.time()) + SESSION_SECONDS}).encode())
    return body + "." + _b64(hmac.new(_KEY, body.encode(), hashlib.sha256).digest())


def read_session(value: str) -> str | None:
    """The email in a valid, unexpired session cookie, else None."""
    try:
        body, sig = value.split(".", 1)
        if not hmac.compare_digest(_unb64(sig), hmac.new(_KEY, body.encode(), hashlib.sha256).digest()):
            return None
        d = json.loads(_unb64(body))
        return d["e"] if d["x"] > time.time() else None
    except Exception:
        return None


def cookies(headers) -> dict:
    out = {}
    for part in (headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k:
            out[k] = v
    return out


def cookie_header(name: str, value: str, max_age: int, secure: bool) -> str:
    return (f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
            + ("; Secure" if secure else ""))


# ---------- BrainKB user-management ----------

def _post(path: str, body: dict, bearer: str | None = None) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(AUTH_URL + path, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail")
        except Exception:
            detail = None
        raise RuntimeError(f"BrainKB answered {e.code} to {path}" + (f": {detail}" if detail else "")) from None


def start() -> str:
    """BrainKB's sign-in URL for this browser."""
    return _post("/api/auth/cli/start", {"provider": PROVIDER, "return_to": callback_url()})["authorize_url"]


def finish(code: str) -> dict:
    """The claims of a 'monitoring' access token for the person who signed in: sub (email), roles, ..."""
    refresh = _post("/api/auth/cli/exchange", {"code": code})["refresh_token"]
    access = _post("/api/auth/exchange", {"audience": AUDIENCE}, bearer=refresh)["access_token"]
    # Fetched directly from BrainKB over HTTPS just now, so its claims are trusted as they are; still checked.
    claims = json.loads(_unb64(access.split(".")[1]))
    aud = claims.get("aud")
    if AUDIENCE not in (aud if isinstance(aud, list) else [aud]):
        raise RuntimeError(f"BrainKB issued a token for {aud!r}, not {AUDIENCE!r}")
    if claims.get("exp", 0) < time.time() or not claims.get("sub"):
        raise RuntimeError("BrainKB issued an expired or anonymous token")
    return claims


def new_pending() -> str:
    return secrets.token_urlsafe(16)

"""REST + dashboard session + CSRF + OAuth (consent binds a token to one agent profile)."""
import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from taskos import auth, config
from tests.conftest import TOKENS, write_config
from tests.server import Server

PW = "owner password for tests"


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("rest")
    cfg = tmp / "agents.yaml"
    write_config(cfg)
    config.set_paths(tmp / "data", cfg)
    auth.set_owner_password(PW)
    s = Server(tmp, cfg).start()
    yield s
    s.stop()


def login(srv):
    c = httpx.Client(base_url=srv.base)
    r = c.post("/api/login", json={"password": PW})
    assert r.status_code == 200, r.text
    return c, r.json()["csrf_token"]


def test_login_csrf_and_crud(srv):
    bad = httpx.post(srv.base + "/api/login", json={"password": "wrong"})
    assert bad.status_code == 401
    cookie = httpx.post(srv.base + "/api/login", json={"password": PW}).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    c, csrf = login(srv)
    r = c.post("/api/tasks", json={"title": "from dashboard", "project": "task-os"})
    assert r.status_code == 403 and r.json()["error"] == "PERMISSION_DENIED"      # no CSRF header
    r = c.post("/api/tasks", json={"title": "from dashboard", "project": "task-os"}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 201
    tid = r.json()["id"]
    g = c.get(f"/api/tasks/{tid}").json()
    assert g["created_by"] == "owner" and "approve" not in g["available_actions"]
    r = c.patch(f"/api/tasks/{tid}", json={"expected_version": 9, "changes": {"priority": "P0"}},
                headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409 and r.json()["error"] == "VERSION_CONFLICT"
    r = c.post(f"/api/tasks/{tid}/claim", json={"expected_version": 1}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200   # owner has every role, incl. worker
    assert c.get("/api/dashboard").json()["totals"]["executing"] == 1
    assert len(c.get("/api/agents").json()) == len(config.load_settings().agents)
    assert c.get(f"/api/tasks/{tid}/history").json()["events"][0]["action"] == "create"
    assert c.post("/api/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert c.get("/api/tasks").status_code == 401


def test_bearer_rest_and_error_codes(srv):
    h = {"Authorization": f"Bearer {TOKENS['chatgpt']}"}
    r = httpx.post(srv.base + "/api/tasks", headers=h, json={"title": "via rest", "project": "task-os"})
    assert r.status_code == 201
    tid = r.json()["id"]
    assert httpx.get(srv.base + f"/api/tasks/{tid}", headers={"Authorization": f"Bearer {TOKENS['outsider']}"}
                     ).status_code == 403
    assert httpx.get(srv.base + "/api/tasks/T20990101-000000", headers=h).status_code == 404
    r = httpx.post(srv.base + f"/api/tasks/{tid}/approve", headers=h, json={"expected_version": 1})
    assert r.status_code in (403, 409)
    assert httpx.post(srv.base + "/api/tasks", headers=h, json={"title": "x", "priority": "P7"}).status_code == 422


def _pkce():
    v = secrets.token_urlsafe(48)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def test_oauth_consent_binds_agent_and_ui_fixes(srv):
    redirect = "https://claude.ai/api/mcp/auth_callback"
    reg = httpx.post(srv.base + "/register", json={"client_name": "Claude", "redirect_uris": [redirect],
                                                   "token_endpoint_auth_method": "none",
                                                   "grant_types": ["authorization_code", "refresh_token"]}).json()
    ver, ch = _pkce()
    r = httpx.get(srv.base + "/authorize", params={"response_type": "code", "client_id": reg["client_id"],
                                                   "redirect_uri": redirect, "code_challenge": ch,
                                                   "code_challenge_method": "S256", "state": "s",
                                                   "resource": srv.base + "/mcp"})
    req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
    page = httpx.get(srv.base + "/oauth/consent", params={"req": req}).text
    assert 'value="" selected disabled' in page                         # no default profile
    assert page.index('value="allow"') < page.index('value="deny"')      # Enter submits "allow"
    assert '<option value="chatgpt">' in page and '<option value="owner">' not in page  # owner never offered
    r = httpx.post(srv.base + "/oauth/consent", data={"req": req, "agent": "owner", "password": PW, "action": "allow"})
    assert r.status_code == 400                                          # can't pick owner via OAuth
    r = httpx.post(srv.base + "/oauth/consent", data={"req": req, "agent": "chatgpt", "password": PW,
                                                      "action": "allow"})
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    tok = httpx.post(srv.base + "/token", data={"grant_type": "authorization_code", "code": code,
                                                "redirect_uri": redirect, "client_id": reg["client_id"],
                                                "code_verifier": ver, "resource": srv.base + "/mcp"}).json()
    me = httpx.get(srv.base + "/api/me/tasks", headers={"Authorization": f"Bearer {tok['access_token']}"}).json()
    assert me["agent"] == "chatgpt" and me["roles"] == ["requester"]

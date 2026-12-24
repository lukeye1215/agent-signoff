"""OAuth 2.1 flow as a web connector (Claude.ai / ChatGPT) would run it, against a real server."""
import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from tests.test_two_agents_http import call, client, server  # noqa: F401  (reuse the server fixture)

PW = "correct horse battery"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def pkce():
    v = secrets.token_urlsafe(48)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def register(base, redirect=REDIRECT):
    return httpx.post(base + "/register", json={"client_name": "Test Web Connector", "redirect_uris": [redirect],
                                                "grant_types": ["authorization_code", "refresh_token"],
                                                "response_types": ["code"], "token_endpoint_auth_method": "none"})


def authorize(base, cid, challenge):
    r = httpx.get(base + "/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                                               "code_challenge": challenge, "code_challenge_method": "S256",
                                               "state": "xyz", "scope": "memory", "resource": base + "/mcp"})
    assert r.status_code in (302, 307), r.text
    loc = r.headers["location"]
    assert "/oauth/consent?req=" in loc
    return parse_qs(urlparse(loc).query)["req"][0]


def full_flow(base, agent="web", password=PW):
    reg = register(base).json()
    verifier, challenge = pkce()
    req = authorize(base, reg["client_id"], challenge)
    page = httpx.get(base + "/oauth/consent", params={"req": req})
    assert "Test Web Connector" in page.text and "claude.ai" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    r = httpx.post(base + "/oauth/consent", data={"req": req, "agent": agent, "password": password, "action": "allow"})
    return reg, verifier, r


def test_metadata_discovery(server):
    base = server["base"]
    prm = httpx.get(base + "/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"].rstrip("/") == base + "/mcp"
    asm = httpx.get(base + "/.well-known/oauth-authorization-server").json()
    assert "S256" in asm["code_challenge_methods_supported"] and asm["registration_endpoint"]


def test_register_rejects_foreign_redirect(server):
    assert register(server["base"], "https://evil.example/cb").status_code == 400


async def test_full_oauth_flow_and_acl(server):
    base = server["base"]
    reg, verifier, r = full_flow(base)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(REDIRECT) and q["state"] == ["xyz"]
    issuer = httpx.get(base + "/.well-known/oauth-authorization-server").json()["issuer"]
    assert q["iss"] == [issuer]  # RFC 9207: exact match
    tok = httpx.post(base + "/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                            "redirect_uri": REDIRECT, "client_id": reg["client_id"],
                                            "code_verifier": verifier, "resource": base + "/mcp"})
    assert tok.status_code == 200, tok.text
    t = tok.json()
    # code is single-use
    again = httpx.post(base + "/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                              "redirect_uri": REDIRECT, "client_id": reg["client_id"],
                                              "code_verifier": verifier})
    assert again.status_code in (400, 401)

    async with Client(server["url"], auth=t["access_token"]) as c:
        ids = [m["id"] for m in await call(c, "list_memory")]
        assert "global/profile" not in ids
        w = await call(c, "update_memory", memory_id="projects/oauth-demo", content="- written via OAuth")
        assert w["version"] >= 1
        with pytest.raises(ToolError, match="no read access"):
            await call(c, "read_memory", memory_id="global/profile")
    async with client(server, "claude-code") as cc:  # another agent sees the OAuth agent's write
        doc = await call(cc, "read_memory", memory_id="projects/oauth-demo")
        assert doc["meta"]["author_agent"] == "web"

    # refresh rotates: new pair works, old refresh token is dead
    rr = httpx.post(base + "/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                           "client_id": reg["client_id"]})
    assert rr.status_code == 200, rr.text
    new = rr.json()["access_token"]
    assert httpx.post(server["url"], json={}, headers={"Authorization": f"Bearer {t['access_token']}"}).status_code == 401
    assert httpx.post(server["url"], json={}, headers={"Authorization": f"Bearer {new}"}).status_code != 401
    # replaying the rotated refresh token = theft signal -> whole grant revoked, incl. the NEW tokens
    old = httpx.post(base + "/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                            "client_id": reg["client_id"]})
    assert old.status_code in (400, 401)
    assert httpx.post(server["url"], json={}, headers={"Authorization": f"Bearer {new}"}).status_code == 401
    newr = httpx.post(base + "/token", data={"grant_type": "refresh_token", "refresh_token": rr.json()["refresh_token"],
                                             "client_id": reg["client_id"]})
    assert newr.status_code in (400, 401)


def test_wrong_password_and_non_oauth_agent(server):
    base = server["base"]
    _, _, r = full_flow(base, password="wrong-password-123")
    assert r.status_code == 401 and "Wrong password" in r.text
    _, _, r = full_flow(base, agent="claude-code")  # static-token agent is not offered for OAuth
    assert r.status_code == 400


# ---------------------------------------------------------------- conformance checks
def _consented_code(base, challenge, reg=None):
    reg = reg or register(base).json()
    req = authorize(base, reg["client_id"], challenge)
    r = httpx.post(base + "/oauth/consent", data={"req": req, "agent": "web", "password": PW, "action": "allow"})
    return reg, parse_qs(urlparse(r.headers["location"]).query)["code"][0]


def _token(base, reg, code, verifier, **extra):
    return httpx.post(base + "/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                             "client_id": reg["client_id"], "code_verifier": verifier, **extra})


def _authz(base, cid, **over):
    params = {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "code_challenge": "x" * 43,
              "code_challenge_method": "S256", "state": "s"}
    params.update(over)
    return httpx.get(base + "/authorize", params={k: v for k, v in params.items() if v is not None})


def _is_error(r):
    loc = r.headers.get("location", "")
    return r.status_code >= 400 or "error=" in loc


def test_pkce_required_s256_only_and_verified(server):
    base = server["base"]
    cid = register(base).json()["client_id"]
    assert _is_error(_authz(base, cid, code_challenge=None))                 # no PKCE
    assert _is_error(_authz(base, cid, code_challenge_method="plain"))       # plain not allowed
    verifier, challenge = pkce()
    reg, code = _consented_code(base, challenge)
    assert _token(base, reg, code, "wrong-" + verifier).status_code in (400, 401)   # wrong verifier


def test_redirect_uri_exact_match(server):
    base = server["base"]
    cid = register(base).json()["client_id"]
    r = _authz(base, cid, redirect_uri="https://claude.ai/other/callback")   # allowed host but not registered
    assert r.status_code == 400 and "location" not in r.headers           # no redirect to unregistered URI
    verifier, challenge = pkce()
    reg, code = _consented_code(base, challenge)
    bad = httpx.post(base + "/token", data={"grant_type": "authorization_code", "code": code,
                                            "redirect_uri": "https://claude.ai/x", "client_id": reg["client_id"],
                                            "code_verifier": verifier})
    assert bad.status_code in (400, 401)


def test_code_bound_to_client(server):
    base = server["base"]
    verifier, challenge = pkce()
    reg, code = _consented_code(base, challenge)
    other = register(base).json()
    assert _token(base, other, code, verifier).status_code in (400, 401)


def test_scope_and_audience(server):
    base = server["base"]
    cid = register(base).json()["client_id"]
    assert _is_error(_authz(base, cid, scope="admin"))                               # unknown scope
    assert _is_error(_authz(base, cid, resource="https://evil.example/mcp"))        # foreign audience
    prm = httpx.get(base + "/.well-known/oauth-protected-resource/mcp").json()
    assert prm["scopes_supported"] == ["memory"]


def test_revocation_endpoint(server):
    base = server["base"]
    verifier, challenge = pkce()
    reg, code = _consented_code(base, challenge)
    t = _token(base, reg, code, verifier).json()
    hdr = {"Authorization": f"Bearer {t['access_token']}"}
    assert httpx.post(server["url"], json={}, headers=hdr).status_code != 401
    r = httpx.post(base + "/revoke", data={"token": t["access_token"], "client_id": reg["client_id"], "client_secret": ""})
    assert r.status_code == 200
    assert httpx.post(server["url"], json={}, headers=hdr).status_code == 401


def test_owner_password_storage_and_throttle(server, tmp_path):
    import json as _j
    from app import config, oauth
    d = _j.loads((config.STATE_DIR / "owner.json").read_text())
    assert d["n"] >= 2 ** 17 and "correct" not in str(d)
    assert oauth.check_owner_password(PW) and not oauth.check_owner_password("nope")
    t = oauth._Throttle(limit=3, window=60)
    for _ in range(3):
        t.fail()
    assert t.blocked()

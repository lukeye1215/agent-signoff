"""Task OS authentication (adapted from Memory OS v0.2.1; fully separate state, issuer and owner password).

- static per-agent bearer tokens (CLI agents, future Agent Runner)
- OAuth 2.1 authorization server for web clients (DCR, PKCE S256, owner consent, hashed tokens bound to ONE
  agent profile, audience check, refresh rotation with reuse detection)
- owner dashboard sessions (HttpOnly cookie + CSRF token)
A Memory OS token is never valid here: different token database, different issuer and audience.

Original Memory OS notes:

Why OAuth: ChatGPT and Claude.ai web connectors cannot send custom headers; they support
OAuth (DCR, PKCE S256) or no auth. Tokens in URLs leak into logs, so OAuth is the default
path for web clients, static bearer headers for CLI clients (Claude Code, Codex).

Flow for a web client:
  client --DCR--> /register   (redirect URI host must be on the allowlist)
  client -------> /authorize  -> we park the request -> 302 /oauth/consent?req=...
  owner  -------> consent page: sees client name + redirect host, picks an agent profile
                  (only agents with `oauth: true`), types the owner password
  server -------> 302 redirect_uri?code=...&state=...&iss=...
  client -------> /token (PKCE verified by the SDK) -> access token (1h) + refresh token (30d, rotated)
Every token is stored only as a SHA-256 hash and is bound to exactly one agent profile.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlparse

from mcp.server.auth.provider import (AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken,
                                      RegistrationError, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from fastmcp.server.auth.auth import AccessToken, ClientRegistrationOptions, OAuthProvider, RevocationOptions

from taskos import config

CODE_TTL = 300
PENDING_TTL = 600


def _env(name: str, default: str) -> str:
    return os.environ.get("TASKOS_" + name) or os.environ.get("MEMORY_" + name) or default  # MEMORY_: older name


ACCESS_TTL = int(_env("ACCESS_TTL", "3600"))
REFRESH_TTL = int(_env("REFRESH_TTL", str(30 * 86400)))
SCRYPT_N = int(_env("SCRYPT_N", str(2 ** 17)))  # OWASP: N=2^17, r=8, p=1
SCRYPT_MAXMEM = 256 * 1024 * 1024
MAX_CLIENTS = 100
DEFAULT_REDIRECT_HOSTS = ["claude.ai", "claude.com", "chatgpt.com", "localhost", "127.0.0.1"]
SCOPE = "tasks"

_lock = threading.Lock()


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _state_dir():
    d = config.DATA_DIR / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _db() -> sqlite3.Connection:
    c = sqlite3.connect(_state_dir() / "oauth.sqlite3", check_same_thread=False)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, info TEXT, created_at REAL);
    CREATE TABLE IF NOT EXISTS pending (req TEXT PRIMARY KEY, client_id TEXT, params TEXT, expires_at REAL);
    CREATE TABLE IF NOT EXISTS codes (code_hash TEXT PRIMARY KEY, client_id TEXT, agent TEXT, data TEXT, expires_at REAL);
    CREATE TABLE IF NOT EXISTS tokens (token_hash TEXT PRIMARY KEY, kind TEXT, client_id TEXT, agent TEXT,
        scopes TEXT, resource TEXT, expires_at REAL, pair_hash TEXT, created_at REAL);
    """)
    return c


# ---------------------------------------------------------------- owner password
def _owner_file():
    return _state_dir() / "owner.json"


def set_owner_password(pw: str) -> None:
    if len(pw) < 12:
        raise ValueError("owner password must be at least 12 characters")
    salt = secrets.token_bytes(16)
    n = SCRYPT_N
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=8, p=1, maxmem=SCRYPT_MAXMEM)
    p = _owner_file()
    p.write_text(json.dumps({"salt": salt.hex(), "scrypt": dk.hex(), "n": n, "r": 8, "p": 1}))
    os.chmod(p, 0o600)


def check_owner_password(pw: str) -> bool:
    try:
        d = json.loads(_owner_file().read_text())
    except FileNotFoundError:
        return False
    dk = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(d["salt"]), n=d["n"], r=d["r"], p=d["p"],
                        maxmem=SCRYPT_MAXMEM)
    return hmac.compare_digest(dk.hex(), d["scrypt"])


class _Throttle:
    """At most 5 wrong passwords per 15 minutes (single owner => global counter)."""

    def __init__(self, limit=5, window=900):
        self.limit, self.window, self.fails = limit, window, []

    def blocked(self) -> bool:
        now = time.time()
        self.fails = [t for t in self.fails if now - t < self.window]
        return len(self.fails) >= self.limit

    def fail(self):
        self.fails.append(time.time())


throttle = _Throttle()


# ---------------------------------------------------------------- provider
class MemoryAuth(OAuthProvider):
    def __init__(self, base_url: str):
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE],
                                                                  default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
        )
        self.public_base = base_url.rstrip("/")
        self.resource_url = self.public_base + "/mcp"

    def resource_ok(self, resource) -> bool:
        """RFC 8707: tokens are only for this MCP endpoint (absent = default audience)."""
        return resource is None or str(resource).rstrip("/") == self.resource_url

    # ---- redirect allowlist
    @staticmethod
    def redirect_allowed(uri: str) -> bool:
        hosts = config.load_settings().oauth_redirect_hosts or DEFAULT_REDIRECT_HOSTS
        u = urlparse(str(uri))
        host = (u.hostname or "").lower()
        if host in ("localhost", "127.0.0.1"):
            return host in hosts and u.scheme in ("http", "https")
        return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in hosts)

    # ---- clients (DCR)
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with _lock, _db() as c:
            row = c.execute("SELECT info FROM clients WHERE client_id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row[0]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        bad = [str(u) for u in (client_info.redirect_uris or []) if not self.redirect_allowed(str(u))]
        if not client_info.redirect_uris or bad:
            raise RegistrationError(error="invalid_redirect_uri",
                                    error_description=f"redirect URI host not on allowlist: {bad}")
        with _lock, _db() as c:
            now = time.time()
            if c.execute("SELECT COUNT(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                # anyone may register, so make room: drop the oldest client that no one has connected
                c.execute("""DELETE FROM clients WHERE client_id = (SELECT client_id FROM clients WHERE created_at < ?
                    AND client_id NOT IN (SELECT client_id FROM tokens WHERE expires_at > ?)
                    AND client_id NOT IN (SELECT client_id FROM codes WHERE expires_at > ?)
                    AND client_id NOT IN (SELECT client_id FROM pending WHERE expires_at > ?)
                    ORDER BY created_at LIMIT 1)""", (now - PENDING_TTL, now, now, now))
            if c.execute("SELECT COUNT(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                raise RegistrationError(error="invalid_client_metadata",
                                        error_description="client registration limit reached")
            c.execute("INSERT OR REPLACE INTO clients VALUES (?,?,?)",
                      (client_info.client_id, client_info.model_dump_json(), time.time()))

    # ---- authorize: park the request, send the owner to the consent page
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self.redirect_allowed(str(params.redirect_uri)):
            raise AuthorizeError(error="invalid_request", error_description="redirect URI not allowed")
        if not self.resource_ok(params.resource):
            raise AuthorizeError(error="invalid_request", error_description="unknown resource (audience)")
        req = secrets.token_urlsafe(24)
        with _lock, _db() as c:
            c.execute("DELETE FROM pending WHERE expires_at < ?", (time.time(),))
            c.execute("DELETE FROM codes WHERE expires_at < ?", (time.time(),))
            c.execute("DELETE FROM tokens WHERE expires_at < ?", (time.time(),))
            c.execute("INSERT INTO pending VALUES (?,?,?,?)",
                      (req, client.client_id, params.model_dump_json(), time.time() + PENDING_TTL))
        return f"{self.public_base}/oauth/consent?req={req}"

    def complete_consent(self, req: str, agent: str) -> str:
        with _lock, _db() as c:
            row = c.execute("SELECT client_id, params, expires_at FROM pending WHERE req=?", (req,)).fetchone()
            c.execute("DELETE FROM pending WHERE req=?", (req,))
            if not row or row[2] < time.time():
                raise ValueError("authorization request expired; start again from the client")
            params = AuthorizationParams.model_validate_json(row[1])
            code = secrets.token_urlsafe(32)
            ac = AuthorizationCode(code=code, scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
                                   client_id=row[0], code_challenge=params.code_challenge,
                                   redirect_uri=params.redirect_uri,
                                   redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                                   resource=params.resource)
            c.execute("INSERT INTO codes VALUES (?,?,?,?,?)",
                      (_h(code), row[0], agent, ac.model_dump_json(), ac.expires_at))
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state,
                                      iss=str(self.issuer_url))

    def deny_consent(self, req: str) -> str | None:
        with _lock, _db() as c:
            row = c.execute("SELECT params FROM pending WHERE req=?", (req,)).fetchone()
            c.execute("DELETE FROM pending WHERE req=?", (req,))
        if not row:
            return None
        params = AuthorizationParams.model_validate_json(row[0])
        return construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state)

    def pending_info(self, req: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        with _lock, _db() as c:
            row = c.execute("SELECT client_id, params, expires_at FROM pending WHERE req=?", (req,)).fetchone()
            if not row or row[2] < time.time():
                return None
            info = c.execute("SELECT info FROM clients WHERE client_id=?", (row[0],)).fetchone()
        if not info:
            return None
        return (OAuthClientInformationFull.model_validate_json(info[0]),
                AuthorizationParams.model_validate_json(row[1]))

    # ---- codes & tokens
    async def load_authorization_code(self, client, authorization_code: str):
        with _lock, _db() as c:
            row = c.execute("SELECT client_id, data, expires_at FROM codes WHERE code_hash=?",
                            (_h(authorization_code),)).fetchone()
        if not row or row[0] != client.client_id or row[2] < time.time():
            return None
        return AuthorizationCode.model_validate_json(row[1])

    def _issue(self, c, client_id: str, agent: str, scopes: list[str], resource: str | None) -> OAuthToken:
        at, rt = "mat_" + secrets.token_urlsafe(32), "mrt_" + secrets.token_urlsafe(32)
        now = time.time()
        c.execute("INSERT INTO tokens VALUES (?,?,?,?,?,?,?,?,?)",
                  (_h(at), "access", client_id, agent, " ".join(scopes), resource, now + ACCESS_TTL, _h(rt), now))
        c.execute("INSERT INTO tokens VALUES (?,?,?,?,?,?,?,?,?)",
                  (_h(rt), "refresh", client_id, agent, " ".join(scopes), resource, now + REFRESH_TTL, _h(at), now))
        return OAuthToken(access_token=at, token_type="Bearer", expires_in=ACCESS_TTL, refresh_token=rt,
                          scope=" ".join(scopes))

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        with _lock, _db() as c:
            row = c.execute("SELECT agent FROM codes WHERE code_hash=? AND client_id=?",
                            (_h(authorization_code.code), client.client_id)).fetchone()
            c.execute("DELETE FROM codes WHERE code_hash=?", (_h(authorization_code.code),))  # single use
            if not row:
                raise TokenError("invalid_grant", "authorization code already used or unknown")
            return self._issue(c, client.client_id, row[0], authorization_code.scopes,
                               str(authorization_code.resource) if authorization_code.resource else None)

    async def load_refresh_token(self, client, refresh_token: str):
        with _lock, _db() as c:
            row = c.execute("SELECT client_id, scopes, expires_at, kind, agent FROM tokens "
                            "WHERE token_hash=? AND kind IN ('refresh','rotated')", (_h(refresh_token),)).fetchone()
            if row and row[3] == "rotated":
                # OAuth 2.1 §4.3.1: a rotated refresh token came back -> assume theft, kill the whole grant
                c.execute("DELETE FROM tokens WHERE client_id=? AND agent=?", (row[0], row[4]))
                _audit("system", "oauth_refresh_reuse", False, f"agent={row[4]} client={row[0]} grant revoked", row[0])
                return None
        if not row or row[0] != client.client_id or row[2] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=row[0], scopes=row[1].split(), expires_at=int(row[2]))

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        if not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "scope exceeds original grant")
        with _lock, _db() as c:
            row = c.execute("SELECT agent, resource, pair_hash FROM tokens WHERE token_hash=? AND kind='refresh'",
                            (_h(refresh_token.token),)).fetchone()
            if not row or row[0] not in _oauth_agents():
                raise TokenError("invalid_grant", "refresh token revoked")
            # rotate: old access token dies, old refresh token is kept as 'rotated' to detect reuse
            c.execute("DELETE FROM tokens WHERE token_hash=?", (row[2],))
            c.execute("UPDATE tokens SET kind='rotated' WHERE token_hash=?", (_h(refresh_token.token),))
            return self._issue(c, client.client_id, row[0], scopes or refresh_token.scopes, row[1])

    async def load_access_token(self, token: str) -> AccessToken | None:
        # 1) static per-agent token (CLI clients, Authorization header)
        agent = config.load_settings().agent_for_token(token)
        if agent:
            return AccessToken(token=token, client_id=f"static:{agent.name}", scopes=[SCOPE],
                               expires_at=None, claims={"agent": agent.name})
        # 2) OAuth access token
        with _lock, _db() as c:
            row = c.execute("SELECT client_id, agent, scopes, resource, expires_at FROM tokens "
                            "WHERE token_hash=? AND kind='access'", (_h(token),)).fetchone()
        if not row or row[4] < time.time() or not self.resource_ok(row[3]):
            return None
        if row[1] not in _oauth_agents():  # `oauth: true` was removed (or the agent became an owner) after consent
            return None
        return AccessToken(token=token, client_id=row[0], scopes=row[2].split(), expires_at=int(row[4]),
                           resource=row[3], claims={"agent": row[1]})

    async def verify_token(self, token: str) -> AccessToken | None:
        return await self.load_access_token(token)

    async def revoke_token(self, token) -> None:
        with _lock, _db() as c:
            row = c.execute("SELECT pair_hash FROM tokens WHERE token_hash=?", (_h(token.token),)).fetchone()
            c.execute("DELETE FROM tokens WHERE token_hash=?", (_h(token.token),))
            if row:
                c.execute("DELETE FROM tokens WHERE token_hash=?", (row[0],))


# ---------------------------------------------------------------- admin helpers (CLI)
def list_grants() -> list[dict]:
    with _lock, _db() as c:
        clients = {r[0]: json.loads(r[1]) for r in c.execute("SELECT client_id, info FROM clients")}
        rows = c.execute("SELECT client_id, agent, kind, expires_at, created_at FROM tokens "
                         "WHERE expires_at > ? AND kind IN ('access','refresh') ORDER BY created_at", (time.time(),)).fetchall()
    out = []
    for cid, agent, kind, exp, created in rows:
        out.append({"client_id": cid, "client_name": clients.get(cid, {}).get("client_name"), "agent": agent,
                    "kind": kind, "expires": time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))})
    return out


def revoke(client_id: str | None = None, agent: str | None = None) -> int:
    with _lock, _db() as c:
        if client_id:
            n = c.execute("DELETE FROM tokens WHERE client_id=?", (client_id,)).rowcount
            c.execute("DELETE FROM clients WHERE client_id=?", (client_id,))
        else:
            n = c.execute("DELETE FROM tokens WHERE agent=?", (agent,)).rowcount
    return n


def _audit(actor, operation, ok, detail, client=None):
    from taskos import database, repository
    try:
        with database.write_tx() as c:
            repository.audit(c, actor, client, "auth", operation, None, ok, None if ok else "AUTH", detail)
    except Exception:
        pass


# ---------------------------------------------------------------- dashboard sessions (owner)
SESSION_TTL = 12 * 3600
SESSION_COOKIE = "taskos_session"


def create_session(actor: str) -> tuple[str, str]:
    from taskos import database
    sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    with database.write_tx() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (database.now_iso(),))
        c.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                  (_h(sid), actor, csrf, database.now_iso(), database.plus(SESSION_TTL)))
    return sid, csrf


def load_session(sid: str | None) -> tuple[str, str] | None:
    from taskos import database
    if not sid:
        return None
    with database.read() as c:
        r = c.execute("SELECT actor, csrf_token, expires_at FROM sessions WHERE session_hash=?", (_h(sid),)).fetchone()
    if not r or r["expires_at"] < database.now_iso():
        return None
    return r["actor"], r["csrf_token"]


def delete_session(sid: str | None) -> None:
    from taskos import database
    if sid:
        with database.write_tx() as c:
            c.execute("DELETE FROM sessions WHERE session_hash=?", (_h(sid),))


# ---------------------------------------------------------------- consent page
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Approve access · Task OS</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:460px;margin:40px auto;padding:0 16px;color:#222;background:#fafafa}}
.card{{background:#fff;border:1px solid #ddd;border-radius:10px;padding:20px}}code{{background:#f0f0f0;padding:1px 4px;border-radius:4px}}
label{{display:block;margin:12px 0 4px;font-weight:600}}select,input{{width:100%;padding:8px;box-sizing:border-box;font-size:15px}}
.row{{display:flex;flex-direction:row-reverse;gap:8px;margin-top:16px}}button{{flex:1;padding:10px;font-size:15px;border-radius:6px;border:1px solid #888;cursor:pointer}}
.ok{{background:#1f6feb;color:#fff;border-color:#1f6feb}}.err{{color:#b00020}}</style></head><body><div class="card">
<h2>Approve access to Task OS</h2>
<p><b>{client}</b> is asking for access.<br>After approval you go to: <code>{host}</code></p>
<p class="err">{error}</p>
<form method="post" action="/oauth/consent">
<input type="hidden" name="req" value="{req}">
<label>Connect as which agent? (sets its permissions)</label>
<select name="agent" required><option value="" selected disabled>— choose —</option>{options}</select>
<label>Owner password</label><input type="password" name="password" autocomplete="current-password" required>
<div class="row"><button class="ok" name="action" value="allow">Approve</button><button name="action" value="deny" formnovalidate>Deny</button></div>
</form></div></body></html>"""

SEC_HEADERS = {"X-Frame-Options": "DENY", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
               "form-action 'self' https:; frame-ancestors 'none'", "Referrer-Policy": "no-referrer",
               "Cache-Control": "no-store"}


def _oauth_agents() -> list[str]:
    # owner-role profiles are never offered via OAuth: an agent can't obtain owner rights through consent
    return [a.name for a in config.load_settings().agents.values() if a.oauth and not a.is_owner]


def consent_routes(provider: MemoryAuth, mcp):
    def render(req: str, error: str = "", status: int = 200) -> Response:
        info = provider.pending_info(req)
        if not info:
            return HTMLResponse("<p>This request has expired or does not exist. Go back to the client and connect again.</p>", status_code=400, headers=SEC_HEADERS)
        client, params = info
        agents = _oauth_agents()
        if not agents:
            return HTMLResponse("<p>No agent allows OAuth (set oauth: true in agents.yaml).</p>", status_code=400,
                                headers=SEC_HEADERS)
        opts = "".join(f'<option value="{html.escape(a)}">{html.escape(a)}</option>' for a in agents)
        page = PAGE.format(client=html.escape(client.client_name or client.client_id or "?"),
                           host=html.escape(urlparse(str(params.redirect_uri)).netloc), error=html.escape(error),
                           req=html.escape(req), options=opts)
        return HTMLResponse(page, status_code=status, headers=SEC_HEADERS)

    @mcp.custom_route("/oauth/consent", methods=["GET"])
    async def consent_get(request: Request) -> Response:
        return render(request.query_params.get("req", ""))

    @mcp.custom_route("/oauth/consent", methods=["POST"])
    async def consent_post(request: Request) -> Response:
        form = await request.form()
        req, agent = str(form.get("req", "")), str(form.get("agent", ""))
        if form.get("action") == "deny":
            url = provider.deny_consent(req)
            _audit("owner", "oauth_consent", False, f"denied by owner (agent={agent})")
            return RedirectResponse(url, 302) if url else HTMLResponse("expired", 400)
        if throttle.blocked():
            return render(req, "Too many wrong passwords. Try again in 15 minutes.", 429)
        if not check_owner_password(str(form.get("password", ""))):
            throttle.fail()
            _audit("owner", "oauth_consent", False, f"wrong owner password (agent={agent})")
            return render(req, "Wrong password.", 401)
        if agent not in _oauth_agents():
            return render(req, "Unknown agent.", 400)
        info = provider.pending_info(req)
        try:
            url = provider.complete_consent(req, agent)
        except ValueError as e:
            return HTMLResponse(html.escape(str(e)), 400, headers=SEC_HEADERS)
        _audit("owner", "oauth_consent", True,
               f"agent={agent} client={info[0].client_name if info else '?'} redirect={urlparse(url).netloc}")
        return RedirectResponse(url, 302, headers={"Cache-Control": "no-store"})

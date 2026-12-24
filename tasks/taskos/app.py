"""Assembly: one ASGI app = MCP (/mcp) + OAuth (/authorize, /token, /register, /.well-known/...) +
REST (/api) + dashboard (/) + /health, /ready."""
from __future__ import annotations

import os
from pathlib import Path

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.staticfiles import StaticFiles

from taskos import api, auth, database, mcp_tools, service

PUBLIC_URL = os.environ.get("TASKOS_PUBLIC_URL", "http://127.0.0.1:8781").rstrip("/")
WEB_DIR = Path(os.environ.get("TASKOS_WEB_DIR", Path(__file__).resolve().parent.parent / "web"))

provider = auth.MemoryAuth(base_url=PUBLIC_URL)
mcp = FastMCP("signoff-tasks", instructions=mcp_tools.INSTRUCTIONS, auth=provider)
mcp_tools.register(mcp)
auth.consent_routes(provider, mcp)

DASHBOARD_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
                 "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


@mcp.custom_route("/ready", methods=["GET"])
async def ready(_: Request) -> JSONResponse:
    try:
        with database.read() as c:
            c.execute("SELECT 1 FROM tasks LIMIT 1").fetchall()
            n = c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        return JSONResponse({"ok": True, "migrations": n})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": type(e).__name__}, status_code=503)


class SecurityHeaders:
    """Adds security headers to non-MCP responses (consent page sets its own CSP)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith("/mcp"):
            return await self.app(scope, receive, send)

        async def send2(msg):
            if msg["type"] == "http.response.start":
                headers = list(msg.get("headers", []))
                names = {k.lower() for k, _ in headers}
                for k, v in ((b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                             (b"referrer-policy", b"no-referrer"),
                             (b"content-security-policy", DASHBOARD_CSP.encode())):
                    if k not in names:
                        headers.append((k, v))
                if scope["path"].startswith("/api"):
                    headers.append((b"cache-control", b"no-store"))
                msg = {**msg, "headers": headers}
            await send(msg)
        await self.app(scope, receive, send2)


def create_app():
    service.init()
    app = mcp.http_app(path="/mcp", stateless_http=True, host_origin_protection=False)
    app.mount("/api", api.build(provider))
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
    return SecurityHeaders(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8781")),
                workers=1, log_level="info", access_log=False, proxy_headers=True, forwarded_allow_ips="*")

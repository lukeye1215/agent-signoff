"""MCP server (FastMCP, Streamable HTTP). Thin wrapper: auth -> service -> audit.

Auth (see app/oauth.py): every MCP request needs `Authorization: Bearer <token>` where the token is
  - a static per-agent token (Claude Code, Codex, scripts), or
  - an OAuth access token issued after owner consent (ChatGPT, Claude.ai, ...).
`?key=<token>` in the URL is DISABLED unless MEMORY_ALLOW_QUERY_TOKEN=1 (tokens in URLs leak into logs).
"""
from __future__ import annotations

import json
import os
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.middleware import Middleware

from app import config, oauth, service
from app.files import MemoryError_, audit

INSTRUCTIONS = """Personal shared memory (Markdown + git), shared by several AI clients.
Workflow:
1. Start of a task: call get_context(task=...) — it routes via MEMORY.md and returns only the relevant files.
2. Need more: search_memory / read_memory. Every file has a `version`.
3. Ordinary progress: update_memory (mode='append' for logs; mode='replace' needs expected_version from read_memory).
   On CONFLICT: re-read, merge, retry. Never blindly overwrite.
4. Long-term rules (global/*, MEMORY) are human-approved: use propose_memory.
5. End of session: wrap_up_session with summary, progress, decisions, next actions, rule proposals.
Never store passwords, API keys, or company-confidential material."""

PUBLIC_URL = os.environ.get("MEMORY_PUBLIC_URL", "http://127.0.0.1:8780").rstrip("/")
auth = oauth.MemoryAuth(base_url=PUBLIC_URL)
mcp = FastMCP("signoff-memory", instructions=INSTRUCTIONS, auth=auth)
oauth.consent_routes(auth, mcp)
RO = {"readOnlyHint": True, "openWorldHint": False}
RW = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}


def _client() -> str | None:
    tok = get_access_token()
    return tok.client_id if tok else None


def _agent():
    tok = get_access_token()
    name = (tok.claims or {}).get("agent") if tok else None
    agent = config.load_settings().agents.get(name or "")
    if agent is None:  # token valid but agent removed from agents.yaml -> access revoked
        raise ToolError("unauthenticated")
    return agent


def _run(tool: str, target: str | None, fn, *args, **kwargs):
    agent = _agent()
    try:
        result = fn(agent, *args, **kwargs)
    except MemoryError_ as e:
        audit(agent.name, tool, target, False, str(e), _client())
        raise ToolError(str(e)) from None
    except Exception as e:  # unexpected: log, hide internals
        audit(agent.name, tool, target, False, f"internal: {e!r}", _client())
        raise ToolError("internal error (see server audit log)") from None
    if tool not in ("get_context", "list_memory", "read_memory", "search_memory", "get_memory_history") \
            or os.environ.get("MEMORY_AUDIT_READS", "1") == "1":
        audit(agent.name, tool, target, True, _brief(result), _client())
    return result


def _brief(result) -> str:
    if isinstance(result, dict):
        keys = {k: result[k] for k in ("id", "version", "commit", "proposal_id", "tokens_used") if k in result}
        if "loaded" in result:
            keys["loaded"] = [x["id"] for x in result["loaded"]]
        return json.dumps(keys, ensure_ascii=False)
    if isinstance(result, list):
        return f"{len(result)} items"
    return ""


MemoryId = Annotated[str, Field(description="e.g. 'MEMORY', 'global/rules', 'domains/cooking', 'projects/demo-app'")]


@mcp.tool(annotations=RO)
def get_context(task: Annotated[str, Field(description="What you are about to work on, in natural language")],
                token_budget: Annotated[int, Field(ge=500, le=50000)] = 4000,
                project: Annotated[str | None, Field(description="Project slug if known, e.g. 'demo-app'")] = None) -> dict:
    """Load only the memory relevant to this task (routing via MEMORY.md + file keywords + full-text), within a token budget. Call this first."""
    return _run("get_context", project, service.get_context, task, token_budget, project)


@mcp.tool(annotations=RO)
def list_memory(scope: Literal["index", "global", "domain", "project", "event"] | None = None,
                domain: str | None = None,
                status: Literal["active", "archived"] | None = "active") -> list[dict]:
    """List memory files (metadata only) you are allowed to read."""
    return _run("list_memory", scope, service.list_memory, scope, domain, status)


@mcp.tool(annotations=RO)
def read_memory(memory_id: MemoryId,
                at_commit: Annotated[str | None, Field(description="Commit hash from get_memory_history to read an old version")] = None) -> dict:
    """Read one memory file (content + metadata incl. version, needed for update_memory)."""
    return _run("read_memory", memory_id, service.read_memory, memory_id, at_commit)


@mcp.tool(annotations=RO)
def search_memory(query: str, limit: Annotated[int, Field(ge=1, le=50)] = 10,
                  scope: Literal["index", "global", "domain", "project", "event"] | None = None) -> list[dict]:
    """Full-text search (SQLite FTS5, works for Chinese/Japanese). Returns ids, versions and snippets.

    Entries with `possibly_related` did not match any word; they are only close in meaning. Ignore them if they do not help."""
    return _run("search_memory", query[:80], service.search_memory, query, limit, scope)


@mcp.tool(annotations=RW)
def update_memory(memory_id: MemoryId,
                  content: Annotated[str, Field(description="Markdown body (no front matter)")],
                  expected_version: Annotated[int | None, Field(description="Version you read. 0 = create new. Required for mode=replace on existing files.")] = None,
                  mode: Literal["replace", "append"] = "append",
                  title: str | None = None, summary: str | None = None,
                  keywords: Annotated[list[str] | None, Field(description="Routing keywords for get_context")] = None,
                  domain: str | None = None,
                  status: Literal["active", "archived"] | None = None) -> dict:
    """Write domain/project/event memory with optimistic locking. Returns new version. Cannot touch global/* or MEMORY (use propose_memory). No delete: archive instead."""
    return _run("update_memory", memory_id, service.update_memory, memory_id, content, expected_version,
                mode, title, summary, keywords, domain, status)


@mcp.tool(annotations=RW)
def propose_memory(memory_id: MemoryId, content: str,
                   reason: Annotated[str, Field(description="Why this should become a long-term rule/fact")],
                   mode: Literal["replace", "append"] = "append") -> dict:
    """Queue a change (typically to global rules or the MEMORY.md index) for human approval."""
    return _run("propose_memory", memory_id, service.propose_memory, memory_id, content, reason, mode)


class RuleProposal(BaseModel):
    target: str = Field(description="memory id, e.g. 'global/rules'")
    content: str
    reason: str
    mode: Literal["replace", "append"] = "append"


@mcp.tool(annotations=RW)
def wrap_up_session(summary: str,
                    project: Annotated[str | None, Field(description="Project slug; progress is appended to projects/<slug>")] = None,
                    progress: str | None = None,
                    decisions: list[str] | None = None,
                    next_actions: list[str] | None = None,
                    rule_proposals: list[RuleProposal] | None = None,
                    title: str | None = None) -> dict:
    """End-of-session: writes an event record, appends progress to the project log, queues rule proposals for approval."""
    return _run("wrap_up_session", project, service.wrap_up_session, summary, project, progress, decisions,
                next_actions, [r.model_dump() for r in (rule_proposals or [])], title)


@mcp.tool(annotations=RO)
def get_memory_history(memory_id: MemoryId, limit: Annotated[int, Field(ge=1, le=100)] = 20) -> dict:
    """Git history of a memory file (who changed what, when). Use read_memory(at_commit=...) to see an old version."""
    return _run("get_memory_history", memory_id, service.get_memory_history, memory_id, limit)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


class QueryTokenMiddleware:
    """Legacy fallback, OFF by default: copy ?key=<token> into the Authorization header."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            key = Request(scope).query_params.get("key")
            if key and not any(k == b"authorization" for k, _ in scope["headers"]):
                scope = dict(scope, headers=[*scope["headers"], (b"authorization", f"Bearer {key}".encode())])
        await self.app(scope, receive, send)


def create_app():
    service.init_storage()
    mw = [Middleware(QueryTokenMiddleware)] if os.environ.get("MEMORY_ALLOW_QUERY_TOKEN") == "1" else []
    return mcp.http_app(path="/mcp", stateless_http=True, host_origin_protection=False, middleware=mw)


if __name__ == "__main__":
    import uvicorn

    # access_log off: request lines may contain query strings; the audit log records every tool call instead
    uvicorn.run(create_app(), host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8780")),
                workers=1, log_level="info", access_log=False, proxy_headers=True, forwarded_allow_ips="*")

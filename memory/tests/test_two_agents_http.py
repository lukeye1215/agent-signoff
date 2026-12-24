"""End-to-end: a real server process over Streamable HTTP, two independent MCP clients
(claude-code and codex) with their own tokens. Covers read, write, conflict, approval, auth."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from tests.conftest import TOKENS, write_agents

ROOT = Path(__file__).resolve().parents[1]


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("srv")
    cfg = tmp / "agents.yaml"
    write_agents(cfg)
    port = _free_port()
    env = {**os.environ, "MEMORY_DATA_DIR": str(tmp / "data"), "MEMORY_CONFIG": str(cfg),
           "HOST": "127.0.0.1", "PORT": str(port), "MEMORY_PUBLIC_URL": f"http://127.0.0.1:{port}"}
    from app import config as _c, oauth as _o
    _c.set_paths(tmp / "data", cfg)
    _o.set_owner_password("correct horse battery")
    proc = subprocess.Popen([sys.executable, "-m", "app.server"], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/health").status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError(proc.stdout.read().decode())
    yield {"url": base + "/mcp", "base": base, "data": tmp / "data", "cfg": cfg, "env": env}
    proc.terminate()
    proc.wait(5)


def client(server, agent):
    return Client(server["url"], auth=TOKENS[agent])


async def call(c, tool, **kw):
    r = await c.call_tool(tool, kw)
    return r.structured_content.get("result", r.structured_content) if r.structured_content else r.data


def test_unauthenticated_rejected(server):
    assert httpx.post(server["url"], json={}).status_code == 401
    assert httpx.post(server["url"], json={}, headers={"Authorization": "Bearer nope"}).status_code == 401


async def test_tools_listed(server):
    async with client(server, "codex") as c:
        names = {t.name for t in await c.list_tools()}
    assert names == {"get_context", "list_memory", "read_memory", "search_memory", "update_memory",
                     "propose_memory", "wrap_up_session", "get_memory_history"}


def test_query_param_token_disabled_by_default(server):
    r = httpx.post(server["url"] + f"?key={TOKENS['chatgpt']}", json={})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")  # OAuth discovery hint for web clients


async def test_static_token_deny_read(server):
    async with client(server, "chatgpt") as c:
        ids = [m["id"] for m in await call(c, "list_memory")]
    assert "global/rules" in ids and "global/profile" not in ids


async def test_two_agents_share_write_conflict_approve(server):
    async with client(server, "claude-code") as a, client(server, "codex") as b:
        # A writes, B reads it
        r = await call(a, "update_memory", memory_id="projects/shared", content="# Shared\nstatus: started by A",
                       expected_version=0, mode="replace", keywords=["shared", "共享"])
        assert r["version"] == 1
        got = await call(b, "read_memory", memory_id="projects/shared")
        assert "started by A" in got["content"] and got["meta"]["author_agent"] == "claude-code"

        # both read v1, B writes first, A's stale write is rejected
        await call(b, "update_memory", memory_id="projects/shared", content="# Shared\nstatus: B edited",
                   expected_version=1, mode="replace")
        with pytest.raises(ToolError, match="CONFLICT"):
            await call(a, "update_memory", memory_id="projects/shared", content="# Shared\nstatus: A stale",
                       expected_version=1, mode="replace")
        # A re-reads, merges, retries
        cur = await call(a, "read_memory", memory_id="projects/shared")
        await call(a, "update_memory", memory_id="projects/shared",
                   content=cur["content"] + "\nA's addition after merge", expected_version=cur["version"],
                   mode="replace")
        final = await call(b, "read_memory", memory_id="projects/shared")
        assert final["version"] == 3 and "B edited" in final["content"] and "A's addition" in final["content"]

        # history shows both agents
        hist = await call(b, "get_memory_history", memory_id="projects/shared")
        assert [h["author"] for h in hist["history"]] == ["claude-code", "codex", "claude-code"]

        # permissions enforced server-side
        with pytest.raises(ToolError, match="no write access"):
            await call(b, "update_memory", memory_id="domains/x", content="x", expected_version=0)
        with pytest.raises(ToolError, match="propose_memory"):
            await call(a, "update_memory", memory_id="global/rules", content="x", expected_version=1, mode="replace")
        with pytest.raises(ToolError, match="invalid memory id"):
            await call(a, "read_memory", memory_id="../../etc/passwd")

        # approval flow: B proposes a long-term rule; human approves via CLI; A sees it
        p = await call(b, "propose_memory", memory_id="global/rules", content="- 回答时先给结论。",
                       reason="user repeated this in 3 sessions")
        before = await call(a, "read_memory", memory_id="global/rules")
        assert "先给结论" not in before["content"]
        out = subprocess.run([sys.executable, "-m", "app.cli", "proposals", "approve", p["proposal_id"]],
                             cwd=ROOT, env=server["env"], capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        after = await call(a, "read_memory", memory_id="global/rules")
        assert "先给结论" in after["content"] and after["version"] == before["version"] + 1

        # get_context from A picks up the shared project and the approved rule
        ctx = await call(a, "get_context", task="继续推进共享项目", token_budget=2000)
        ids = [x["id"] for x in ctx["loaded"]]
        assert ids[0] == "global/rules" and "projects/shared" in ids
        assert "先给结论" in ctx["loaded"][0]["content"]

        # wrap-up by B, visible to A via search
        w = await call(b, "wrap_up_session", summary="Wired memory into codex.", project="shared",
                       progress="codex integration done", decisions=["tokens per agent"],
                       next_actions=["test ChatGPT connector"])
        assert not w["errors"]
        hits = await call(a, "search_memory", query="ChatGPT connector")
        assert any(h["id"] == "projects/shared" for h in hits)

    audit = (server["data"] / "state" / "audit.jsonl").read_text()
    assert '"agent": "codex"' in audit and '"tool": "propose_memory"' in audit and '"ok": false' in audit

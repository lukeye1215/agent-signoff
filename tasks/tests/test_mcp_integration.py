"""MCP end-to-end over Streamable HTTP with several authenticated agents (static tokens) against a real server."""
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from taskos import config
from tests.conftest import TOKENS, write_config
from tests.server import Server

EXPECTED_TOOLS = {"create_task", "get_task", "list_tasks", "get_my_tasks", "publish_task", "claim_task", "start_task",
                  "update_task", "report_progress", "renew_lease", "submit_result", "review_task", "approve_task",
                  "cancel_task", "reassign_task", "get_task_history", "get_task_summary", "get_dashboard_summary"}


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("srv")
    cfg = tmp / "agents.yaml"
    write_config(cfg)
    s = Server(tmp, cfg).start()
    yield s
    s.stop()


def cl(srv, who):
    return Client(srv.url, auth=TOKENS[who])


async def call(c, tool, **kw):
    r = await c.call_tool(tool, kw)
    sc = r.structured_content
    return sc["result"] if set(sc) == {"result"} else sc


async def test_tools_and_identity(srv):
    async with cl(srv, "worker") as c:
        assert {t.name for t in await c.list_tools()} == EXPECTED_TOOLS
        mine = await call(c, "get_my_tasks")
        assert mine["agent"] == "worker"          # identity comes from the token, not from arguments


async def test_full_lifecycle_and_denials(srv):
    async with cl(srv, "chatgpt") as req, cl(srv, "duet") as mgr, cl(srv, "worker") as w, \
            cl(srv, "codex") as rev, cl(srv, "owner") as own, cl(srv, "outsider") as out:
        # requester creates a structured task for the manager
        t = await call(req, "create_task", task={
            "title": "Snowboard drill tracker MVP", "description": "track daily drills", "project": "demo-app",
            "priority": "P1", "owner_agent": "duet", "reviewer_agent": "codex", "requires_human_approval": True,
            "acceptance_criteria": [{"id": "AC1", "description": "unit tests pass"},
                                    {"id": "AC2", "description": "README updated"}],
            "memory_refs": ["domains/snowboard", "projects/demo-app"], "idempotency_key": "req-1"})
        tid = t["id"]
        again = await call(req, "create_task", task={"title": "Snowboard drill tracker MVP",
                                                     "description": "track daily drills",
                                                     "project": "demo-app", "idempotency_key": "req-1"})
        assert again["id"] == tid and again["idempotent_replay"]

        # manager assigns the executor
        g = await call(mgr, "get_task", task_id=tid)
        r = await call(mgr, "reassign_task", task_id=tid, expected_version=g["version"], reason="worker owns this repo",
                       assigned_to="worker")
        v = r["version"]

        # outsider / wrong agents are refused
        with pytest.raises(ToolError, match="PERMISSION_DENIED"):
            await call(out, "claim_task", task_id=tid, expected_version=v)
        with pytest.raises(ToolError, match="PERMISSION_DENIED"):
            await call(rev, "claim_task", task_id=tid, expected_version=v)     # reserved for worker
        with pytest.raises(ToolError, match="PERMISSION_DENIED"):
            await call(req, "approve_task", task_id=tid, expected_version=v)   # requester can't approve
        with pytest.raises(ToolError):                                        # no status field: can't jump states
            await call(req, "update_task", task_id=tid, expected_version=v, changes={"status": "completed"})

        # worker: claim -> start -> progress -> submit
        r = await call(w, "claim_task", task_id=tid, expected_version=v)
        r = await call(w, "start_task", task_id=tid, expected_version=r["version"])
        with pytest.raises(ToolError, match="PERMISSION_DENIED"):              # others can't touch the execution
            await call(rev, "report_progress", task_id=tid, summary="hijack")
        await call(w, "report_progress", task_id=tid, summary="data model done", next_action="UI")
        g = await call(w, "get_task", task_id=tid)
        with pytest.raises(ToolError, match="VALIDATION_ERROR"):              # evidence for AC1 required
            await call(w, "submit_result", task_id=tid, expected_version=g["version"],
                       result={"result_summary": "done", "evidence": [
                           {"criterion_id": "AC2", "kind": "note", "description": "README"}]})
        with pytest.raises(ToolError, match="VERSION_CONFLICT"):
            await call(w, "submit_result", task_id=tid, expected_version=1, result={
                "result_summary": "x", "evidence": [{"criterion_id": "AC1", "kind": "test", "description": "x"}]})
        ev = [{"criterion_id": "AC1", "kind": "test", "description": "pytest: 14 passed", "ref": "tests/"},
              {"criterion_id": "AC2", "kind": "commit", "description": "README section", "ref": "a1b2c3d"}]
        r = await call(w, "submit_result", task_id=tid, expected_version=g["version"], result={
            "result_summary": "MVP implemented", "commits": ["a1b2c3d"], "test_report": "14 passed", "evidence": ev})
        assert r["status"] == "review"

        # executor can't self-review; reviewer requests revision
        with pytest.raises(ToolError, match="PERMISSION_DENIED"):
            await call(w, "review_task", task_id=tid, expected_version=r["version"], verdict="pass", notes="lgtm")
        r = await call(rev, "review_task", task_id=tid, expected_version=r["version"], verdict="request_revision",
                       notes="AC1: missing edge-case test for empty drill list",
                       criteria_results=[{"criterion_id": "AC1", "met": False, "note": "no empty-list test"}])
        assert r["status"] == "revision_required"

        # rework: claim again -> start -> submit
        r = await call(w, "claim_task", task_id=tid, expected_version=r["version"])
        r = await call(w, "start_task", task_id=tid, expected_version=r["version"])
        r = await call(w, "submit_result", task_id=tid, expected_version=r["version"], result={
            "result_summary": "added empty-list test", "commits": ["d4e5f6a"], "evidence": ev})
        with pytest.raises(ToolError, match="VALIDATION_ERROR"):              # pass without confirming AC1
            await call(rev, "review_task", task_id=tid, expected_version=r["version"], verdict="pass", notes="ok")
        r = await call(rev, "review_task", task_id=tid, expected_version=r["version"], verdict="pass",
                       notes="all good", criteria_results=[{"criterion_id": "AC1", "met": True},
                                                           {"criterion_id": "AC2", "met": True}])
        assert r["status"] == "awaiting_approval"

        # human approval: manager/reviewer cannot, owner can
        with pytest.raises(ToolError, match="PERMISSION_DENIED"):
            await call(mgr, "approve_task", task_id=tid, expected_version=r["version"])
        r = await call(own, "approve_task", task_id=tid, expected_version=r["version"], notes="accepted")
        assert r["status"] == "completed"

        hist = await call(own, "get_task_history", task_id=tid)
        actions = [(e["actor"], e["action"]) for e in hist["events"]]
        assert actions == [("chatgpt", "create"), ("duet", "reassign"), ("worker", "claim"), ("worker", "start"),
                           ("worker", "progress"), ("worker", "submit"), ("codex", "review"), ("worker", "claim"),
                           ("worker", "start"), ("worker", "submit"), ("codex", "review"), ("owner", "approve")]
        summ = await call(req, "get_task_summary", task_id=tid)
        assert summ["status"] == "completed" and summ["memory_refs"] == ["domains/snowboard", "projects/demo-app"]
        dash = await call(own, "get_dashboard_summary")
        assert dash["totals"]["completed"] >= 1
        with pytest.raises(ToolError, match="PERMISSION_DENIED"):              # outsider can't read it
            await call(out, "get_task", task_id=tid)


async def test_concurrent_claim_over_mcp(srv):
    import asyncio
    async with cl(srv, "chatgpt") as req, cl(srv, "worker") as w, cl(srv, "codex") as c2:
        t = await call(req, "create_task", task={"title": "race", "project": "task-os"})

        async def claim(c):
            try:
                await call(c, "claim_task", task_id=t["id"], expected_version=1); return "ok"
            except ToolError as e:
                return str(e).split(":")[0]
        res = await asyncio.gather(claim(w), claim(c2))
        assert res.count("ok") == 1, res


async def test_unauthenticated(srv):
    import httpx
    assert httpx.post(srv.url, json={}).status_code == 401
    assert httpx.post(srv.url, json={}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert httpx.get(srv.base + "/api/tasks").status_code == 401


async def test_restart_keeps_data(tmp_path):
    cfg = tmp_path / "agents.yaml"
    write_config(cfg)
    s = Server(tmp_path, cfg).start()
    async with Client(s.url, auth=TOKENS["chatgpt"]) as c:
        t = await call(c, "create_task", task={"title": "persist me", "project": "task-os"})
    async with Client(s.url, auth=TOKENS["worker"]) as c:
        await call(c, "claim_task", task_id=t["id"], expected_version=1)
    s.stop()
    s2 = Server(tmp_path, cfg, port=s.port).start()
    try:
        async with Client(s2.url, auth=TOKENS["owner"]) as c:
            g = await call(c, "get_task", task_id=t["id"])
        assert g["status"] == "claimed" and g["claimed_by"] == "worker" and g["version"] == 2
    finally:
        s2.stop()

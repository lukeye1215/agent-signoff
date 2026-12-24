"""Two independent agents against a DEPLOYED server: shared read/write, conflict, proposal.

  python scripts/two_agent_check.py https://memory.example.com/mcp $TOKEN_A $TOKEN_B

Leaves projects/two-agent-check and one pending proposal behind (approve or reject it with the CLI
to finish the approval check: `python -m app.cli proposals list`).
"""
import asyncio
import sys
import uuid

from fastmcp import Client
from fastmcp.exceptions import ToolError


async def call(c, tool, **kw):
    r = await c.call_tool(tool, kw)
    sc = r.structured_content
    return sc.get("result", sc)


async def main(url, ta, tb):
    mid = "projects/two-agent-check"
    tag = uuid.uuid4().hex[:6]
    async with Client(url, auth=ta) as a, Client(url, auth=tb) as b:
        try:
            cur = await call(a, "read_memory", memory_id=mid)
            v = cur["version"]
        except ToolError:
            v = 0
        r = await call(a, "update_memory", memory_id=mid, mode="replace", expected_version=v,
                       content=f"# two-agent-check\nrun {tag}: written by A")
        print("A wrote", r)
        got = await call(b, "read_memory", memory_id=mid)
        assert tag in got["content"], "B cannot see A's write"
        print("B read v%s by %s" % (got["version"], got["meta"]["author_agent"]))
        await call(b, "update_memory", memory_id=mid, mode="replace", expected_version=got["version"],
                   content=got["content"] + "\nB edit")
        try:
            await call(a, "update_memory", memory_id=mid, mode="replace", expected_version=got["version"],
                       content="stale overwrite")
            print("FAIL: stale write accepted")
            return 1
        except ToolError as e:
            print("A stale write rejected:", str(e)[:90])
        p = await call(b, "propose_memory", memory_id="global/rules", content=f"- (check {tag}) test rule",
                       reason="two_agent_check.py")
        print("B proposal queued:", p["proposal_id"], "-> approve/reject it with the CLI")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(*sys.argv[1:4])))

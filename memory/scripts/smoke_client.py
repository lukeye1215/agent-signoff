"""Smoke test a deployed server as one agent.

  python scripts/smoke_client.py https://memory.example.com/mcp  $TOKEN            # read-only checks
  python scripts/smoke_client.py https://memory.example.com/mcp  $TOKEN --write    # + write a scratch project

Exit code 0 = server reachable, auth OK, tools work. Useful before wiring a new AI client.
"""
import argparse
import asyncio
import json
import sys

from fastmcp import Client

EXPECTED = {"get_context", "list_memory", "read_memory", "search_memory", "update_memory",
            "propose_memory", "wrap_up_session", "get_memory_history"}


async def main(url: str, token: str, write: bool) -> int:
    async with Client(url, auth=token) as c:
        tools = {t.name for t in await c.list_tools()}
        print("tools:", sorted(tools))
        assert EXPECTED <= tools, f"missing tools: {EXPECTED - tools}"
        r = await c.call_tool("get_context", {"task": "smoke test", "token_budget": 1000})
        ctx = r.structured_content
        print("get_context loaded:", [x["id"] for x in ctx["loaded"]], "tokens:", ctx["tokens_used"])
        r = await c.call_tool("list_memory", {})
        print("list_memory:", [m["id"] for m in r.structured_content["result"]])
        if write:
            r = await c.call_tool("update_memory", {"memory_id": "projects/smoke-test", "mode": "append",
                                                    "content": "- smoke test ping"})
            print("update_memory:", json.dumps(r.structured_content, ensure_ascii=False))
    print("OK")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("token")
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.url, a.token, a.write)))

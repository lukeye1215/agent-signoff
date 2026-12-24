"""Scripted walk-through of one handoff: submit -> sent back -> fixed -> reviewed -> approved by a human.

It starts a real Task OS server on a free local port with throwaway data and calls the real REST API with one
credential per role. The agents are SCRIPTED: no AI model is called and no code is really written.

  python demo.py            run and exit
  python demo.py --serve    keep the server running so you can look at the dashboard
"""
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import yaml

from taskos import auth, config

ROOT = Path(__file__).resolve().parent
ROLES = {"planner": ["requester", "manager"], "agent-a": ["worker", "reviewer"],
         "agent-b": ["worker", "reviewer"]}
CRITERIA = [{"id": "AC1", "description": "Cuts line up with no gap or overlap"},
            {"id": "AC2", "description": "The test suite passes"}]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def running_server(roles: dict):
    """Yield (base url, tokens, owner password) of a temporary Task OS server."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        tokens = {name: secrets.token_urlsafe(24) for name in roles}
        cfg = tmp / "agents.yaml"
        agents = {n: {"roles": r, "projects": ["*"], "token_sha256": config.hash_token(tokens[n])}
                  for n, r in roles.items()}
        cfg.write_text(yaml.safe_dump({"agents": {"owner": {"roles": ["owner"]}, **agents}}))
        config.set_paths(tmp / "data", cfg)
        password = secrets.token_urlsafe(12)
        auth.set_owner_password(password)
        base = f"http://127.0.0.1:{free_port()}"
        env = {**os.environ, "TASKOS_DATA_DIR": str(tmp / "data"), "TASKOS_CONFIG": str(cfg), "HOST": "127.0.0.1",
               "PORT": base.rsplit(":", 1)[1], "TASKOS_PUBLIC_URL": base}
        server = subprocess.Popen([sys.executable, "-m", "taskos.app"], cwd=ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait_ready(base, server)
            yield base, tokens, password
        finally:
            server.terminate()
            server.wait(5)


def main(serve: bool) -> None:
    with running_server(ROLES) as (base, tokens, password):
        story(base, tokens, password)
        if serve:
            print(f"\nDashboard: {base}\nPassword:  {password}\nCtrl+C stops the server and deletes the demo data.")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass


def wait_ready(base: str, server: subprocess.Popen) -> None:
    for _ in range(100):
        if server.poll() is not None:
            raise SystemExit("the server did not start; run `python -m taskos.app` to see why")
        try:
            if httpx.get(base + "/ready").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise SystemExit("the server did not become ready")


def story(base: str, tokens: dict, password: str) -> None:
    def call(who, path, expect=(200, 201), **body):
        r = httpx.post(f"{base}/api/tasks{path}", json=body, headers={"Authorization": f"Bearer {tokens[who]}"})
        assert r.status_code in expect, r.text
        return r.json()

    def say(who, text):
        print(f"{who:<8} {text}")

    def result(summary):
        return {"result_summary": summary, "test_report": "scripted demo, no tests were run",
                "evidence": [{"criterion_id": c["id"], "kind": "note", "description": "demo evidence"} for c in CRITERIA]}

    t = call("planner", "", title="Export a frame-accurate timeline", project="demo-app", assigned_to="agent-a",
             reviewer_agent="agent-b", acceptance_criteria=CRITERIA, requires_human_approval=True)
    path = f"/{t['id']}"
    say("planner", "creates the task: agent-a does it, agent-b reviews it, a human must approve")
    t = call("agent-a", path + "/claim", expected_version=t["version"])
    denied = call("agent-b", path + "/claim", expect=(403, 409), expected_version=1)
    say("agent-b", f"also tries to claim it -> {denied['error']}")
    t = call("agent-a", path + "/start", expected_version=t["version"])
    t = call("agent-a", path + "/submit", expected_version=t["version"], result=result("Timeline exported"))
    say("agent-a", "submits a result with evidence for each criterion")
    ok = [{"criterion_id": c["id"], "met": True} for c in CRITERIA]
    denied = call("agent-a", path + "/review", expect=(403,), expected_version=t["version"],
                  review={"verdict": "pass", "notes": "looks good to me", "criteria_results": ok})
    say("agent-a", f"tries to pass its own work -> {denied['error']}")
    t = call("agent-b", path + "/review", expected_version=t["version"], review={
        "verdict": "request_revision", "notes": "Shots 8 and 9 overlap by one frame.",
        "criteria_results": [{"criterion_id": "AC1", "met": False}, {"criterion_id": "AC2", "met": True}]})
    say("agent-b", f"finds a one-frame overlap -> {t['status']}")
    t = call("agent-a", path + "/claim", expected_version=t["version"])
    t = call("agent-a", path + "/start", expected_version=t["version"])
    t = call("agent-a", path + "/submit", expected_version=t["version"], result=result("Overlap removed"))
    t = call("agent-b", path + "/review", expected_version=t["version"],
             review={"verdict": "pass", "notes": "Every cut lines up now.", "criteria_results": ok})
    say("agent-b", f"passes the fixed version -> {t['status']}")
    denied = call("agent-b", path + "/approve", expect=(403,), expected_version=t["version"], decision="approve")
    say("agent-b", f"tries to give the final approval -> {denied['error']}")
    with httpx.Client(base_url=base) as human:
        csrf = human.post("/api/login", json={"password": password}).json()["csrf_token"]
        r = human.post(f"/api/tasks{path}/approve", headers={"X-CSRF-Token": csrf},
                       json={"expected_version": t["version"], "decision": "approve"})
        assert r.status_code == 200, r.text
    say("human", f"signs in and approves -> {r.json()['status']}")


if __name__ == "__main__":
    main("--serve" in sys.argv[1:])

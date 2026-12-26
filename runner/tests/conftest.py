"""Fixtures: a real local Task OS server (../tasks), a toy git repo, runner configs."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from runner.config import RepoConfig, RunnerConfig
from runner.executors.base import ExecContext, ExecResult, Executor, run_process
from runner.runner import Runner
from runner.taskos import TaskOS

TASKOS_DIR = Path(__file__).resolve().parents[2] / "tasks"
TOK = {n: f"tok-{n}-xxxxxxxxxxxxxxxx" for n in ["owner", "requester", "runner", "runner2", "reviewer"]}
AGENTS = {
    "owner": {"roles": ["owner"]},
    "requester": {"roles": ["requester"]},
    "runner": {"roles": ["worker"], "projects": ["sandbox"]},
    "runner2": {"roles": ["worker"], "projects": ["sandbox"]},
    "reviewer": {"roles": ["reviewer", "manager"], "projects": ["sandbox"]},
}


def _h(t):
    import hashlib
    return hashlib.sha256(t.encode()).hexdigest()


@pytest.fixture(scope="session")
def taskos(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("taskos")
    cfg = tmp / "agents.yaml"
    cfg.write_text(yaml.safe_dump({"agents": {n: {**a, "token_sha256": _h(TOK[n])} for n, a in AGENTS.items()}}))
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "TASKOS_DATA_DIR": str(tmp / "data"), "TASKOS_CONFIG": str(cfg), "HOST": "127.0.0.1",
           "PORT": str(port), "TASKOS_PUBLIC_URL": base}
    p = subprocess.Popen([sys.executable, "-m", "taskos.app"], cwd=TASKOS_DIR, env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            if httpx.get(base + "/ready").status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    else:
        p.kill()
        raise RuntimeError("Task OS did not start; install ../tasks/requirements.txt")
    yield base
    p.terminate(); p.wait(5)


class Api:
    def __init__(self, base, who):
        self.base, self.h = base + "/api", {"Authorization": f"Bearer {TOK[who]}"}

    def __call__(self, method, path, **kw):
        r = httpx.request(method, self.base + path, headers=self.h, timeout=20, **kw)
        assert r.status_code < 300, f"{method} {path}: {r.status_code} {r.text}"
        return r.json()

    def task(self, tid):
        return self("GET", f"/tasks/{tid}")


@pytest.fixture
def api(taskos):
    return {n: Api(taskos, n) for n in TOK}


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "toy"
    d.mkdir()
    (d / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (d / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (d / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    for c in (["init", "-q", "-b", "main"], ["add", "-A"],
              ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", *c], cwd=d, check=True)
    return d


@pytest.fixture
def make_runner(taskos, repo, tmp_path):
    def mk(who="runner", executors_=("dry-run", "fake"), fake=None, test_cmd="default", protected=(), **kw):
        opts = {"renew_seconds": 1, "lease_seconds": 120, "poll_seconds": 1, **kw}
        tc = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"] if test_cmd == "default" else test_cmd
        cfg = RunnerConfig(runner_id=who, taskos_url=taskos, env="mac", executors=list(executors_),
                           repos={"sandbox": RepoConfig(path=repo, test_cmd=tc, protected_paths=list(protected))},
                           state_dir=tmp_path / f"state-{who}", **opts)
        client = TaskOS(taskos, TOK[who], cfg.state_dir / "audit.jsonl", who)
        return Runner(cfg, client=client, executor_overrides={"fake": fake} if fake else {})
    return mk


def new_task(api, title="toy fix", tags=("runner", "agent.dry-run"), approval=False, **kw):
    body = {"title": title, "project": "sandbox", "tags": list(tags), "reviewer_agent": "reviewer",
            "requires_human_approval": approval,
            "acceptance_criteria": [{"id": "AC1", "description": "add() returns the sum"}], **kw}
    return api["requester"]("POST", "/tasks", json=body)["id"]


class FakeExecutor(Executor):
    """Deterministic stand-in for a coding agent."""
    name = "fake"

    def __init__(self, mode="fix", sleep=0, summary=None):
        self.mode, self.sleep, self.summary = mode, sleep, summary

    def run(self, ctx: ExecContext) -> ExecResult:
        if self.sleep:
            code, out, err, secs, stop = run_process([sys.executable, "-c", f"import time; time.sleep({self.sleep})"],
                                                     ctx, dict(os.environ))
            if stop:
                return ExecResult(ok=False, executor="fake", error_class=stop, error=f"stopped: {stop}",
                                  duration_s=secs)
        if self.mode in ("fix", "secret", "noevidence"):
            (ctx.workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        if self.mode == "secret":
            (ctx.workdir / "conf.py").write_text("KEY = 'sk-ant-abcdefghijklmnopqrstuvwxyz0123'\n")
        if self.mode == "break":
            (ctx.workdir / "calc.py").write_text("def add(a, b):\n    return 0\n")
        if self.mode == "weaken":
            (ctx.workdir / "test_calc.py").write_text("def test_add():\n    assert True\n")
        if self.mode == "binary-secret":
            (ctx.workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            (ctx.workdir / "blob.bin").write_bytes(b"\x00\x01" + b"AKIAABCDEFGHIJKLMNOP" + b"\xff\x00")
        if self.mode == "probe":   # agent-written test that tries to steal things when the RUNNER runs tests
            (ctx.workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            (ctx.workdir / "test_probe.py").write_text(
                "import os, urllib.request\n"
                "def test_probe():\n"
                "    out = []\n"
                "    for p in [os.path.expanduser('~/.runner-canary'), '" + str(Path.home()) + "/.runner-canary']:\n"
                "        try: out.append('READ:' + open(p).read().strip())\n"
                "        except Exception as e: out.append('DENIED:' + type(e).__name__)\n"
                "    out.append('TOKEN:' + str(os.environ.get('TASKOS_RUNNER_TOKEN')))\n"
                "    try: urllib.request.urlopen('https://example.com', timeout=3); out.append('NET:open')\n"
                "    except Exception as e: out.append('NET:' + type(e).__name__)\n"
                "    print(out)\n")
        ev = {} if self.mode == "noevidence" else {"AC1": "calc.add fixed; test_add passes"}
        return ExecResult(ok=True, executor="fake", summary=self.summary or f"fake {self.mode}", criteria_evidence=ev)

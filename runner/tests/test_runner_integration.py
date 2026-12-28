"""Runner against a real local Task OS. No real coding agent is used here (dry-run + fake executor)."""
import json
import subprocess
import sys
import threading
import time

import pytest

from runner.executors.base import ExecResult
from tests.conftest import FakeExecutor, new_task


def audit_actions(runner):
    return [json.loads(l)["action"] for l in (runner.cfg.state_dir / "audit.jsonl").read_text().splitlines()]


def cancel(api, tid, reason="changed mind"):
    """Cancel as the owner; read the task again if the runner changed its version in between."""
    for attempt in range(5):
        try:
            return api["owner"]("POST", f"/tasks/{tid}/cancel",
                                json={"expected_version": api["owner"].task(tid)["version"], "reason": reason})
        except AssertionError as e:
            if "VERSION_CONFLICT" not in str(e) or attempt == 4:
                raise


def test_dry_run_full_loop_with_revision_and_approval(api, make_runner, repo):
    tid = new_task(api, approval=True)
    r = make_runner()
    assert r.run_once() == "submitted"
    t = api["owner"].task(tid)
    assert t["status"] == "review" and t["claimed_by"] == "runner"
    assert t["result_summary"].startswith("[DRY RUN]") and t["evidence"][0]["description"].startswith("DRY RUN")
    assert t["result"]["commits"] and "runner/" in t["artifacts"][0]["description"]
    # reviewer rejects the dry run -> runner picks the revision up automatically (attempt r1)
    api["reviewer"]("POST", f"/tasks/{tid}/review", json={"expected_version": t["version"], "review": {
        "verdict": "request_revision", "notes": "dry run is not an implementation",
        "criteria_results": [{"criterion_id": "AC1", "met": False}]}})
    assert r.run_once() == "submitted"
    t = api["owner"].task(tid)
    assert t["retry_count"] == 1 and "-r1" in t["result"]["implementation"]
    # runner can't review or approve its own work
    with pytest.raises(AssertionError, match="403"):
        api["runner"]("POST", f"/tasks/{tid}/review", json={"expected_version": t["version"], "review": {
            "verdict": "pass", "notes": "self", "criteria_results": [{"criterion_id": "AC1", "met": True}]}})
    api["reviewer"]("POST", f"/tasks/{tid}/review", json={"expected_version": t["version"], "review": {
        "verdict": "pass", "notes": "ok for pipeline test", "criteria_results": [{"criterion_id": "AC1", "met": True}]}})
    t = api["owner"].task(tid)
    assert t["status"] == "awaiting_approval"
    api["owner"]("POST", f"/tasks/{tid}/approve", json={"expected_version": t["version"]})
    assert api["owner"].task(tid)["status"] == "completed"
    acts = audit_actions(r)
    assert {"get_my_tasks", "claim", "start", "submit"} <= set(acts)
    # main checkout untouched; work lives on runner branches
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout == ""
    branches = subprocess.run(["git", "branch", "--list", "runner/*"], cwd=repo, capture_output=True, text=True).stdout
    assert f"runner/{tid}-r0-" in branches and f"runner/{tid}-r1-" in branches


def test_fake_fix_runner_runs_tests_and_submits_evidence(api, make_runner, repo):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix"))
    assert r.run_once() == "submitted"
    t = api["owner"].task(tid)
    kinds = {e["kind"] for e in t["evidence"]}
    assert {"note", "test", "commit"} <= kinds and "exit 0" in t["result"]["test_report"]
    commit = t["result"]["commits"][0]
    assert "a + b" in subprocess.run(["git", "show", f"{commit}:calc.py"], cwd=repo, capture_output=True, text=True).stdout
    assert "a - b" in (repo / "calc.py").read_text()          # main checkout unchanged


@pytest.mark.parametrize("mode,outcome,blocker", [("break", "tests_failed", "exit 1"),
                                                  ("secret", "secrets_found", "secret scan"),
                                                  ("noevidence", "missing_evidence", "missing evidence")])
def test_no_unverified_submission(api, make_runner, mode, outcome, blocker):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor(mode))
    assert r.run_once() == outcome
    t = api["owner"].task(tid)
    assert t["status"] == "blocked" and blocker in t["blocker"] and not t["result_summary"]


def test_kill_switch(api, make_runner):
    tid = new_task(api)
    r = make_runner()
    r.cfg.stop_file.parent.mkdir(parents=True, exist_ok=True)
    r.cfg.stop_file.touch()
    assert r.run_once() == "stopped"
    assert api["owner"].task(tid)["status"] == "pending"
    r.cfg.stop_file.unlink()
    assert r.run_once() == "submitted"


def test_two_runners_one_task(api, make_runner):
    tid = new_task(api)
    a, b = make_runner("runner"), make_runner("runner2")
    out = {}
    ts = [threading.Thread(target=lambda n, x: out.__setitem__(n, x.run_once()), args=(n, x)) for n, x in
          (("a", a), ("b", b))]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(out.values()).count("submitted") == 1, out
    assert api["owner"].task(tid)["claimed_by"] in ("runner", "runner2")


def test_lease_renewed_during_long_execution(api, make_runner):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix", sleep=3.5))
    assert r.run_once() == "submitted"
    assert audit_actions(r).count("renew_lease") >= 2
    hist = api["owner"]("GET", f"/tasks/{tid}/history")["events"]
    assert sum(e["action"] == "renew_lease" for e in hist) >= 2


def test_renewal_between_claim_and_start_is_not_an_error(api, make_runner, monkeypatch):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix"), renew_seconds=60)     # the only renewal is the one below
    real_start, versions = r.client.start, []

    def start(task_id, version):
        if not versions:
            r.client.renew(task_id, 120)                            # bumps the version the claim returned
        versions.append(version)
        return real_start(task_id, version)
    monkeypatch.setattr(r.client, "start", start)
    assert r.run_once() == "submitted"
    assert len(versions) == 2 and versions[1] > versions[0]
    assert api["owner"].task(tid)["status"] == "review"


def test_timeout_kills_and_reports_failed(api, make_runner):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix", sleep=30), task_timeout=2)
    t0 = time.time()
    assert r.run_once() == "executor_timeout"
    assert time.time() - t0 < 15
    t = api["owner"].task(tid)
    assert t["status"] == "failed" and "timeout" in t["error_message"]


def test_cancel_in_task_os_kills_execution(api, make_runner):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix", sleep=30))
    res = {}
    th = threading.Thread(target=lambda: res.__setitem__("o", r.run_once()))
    t0 = time.time(); th.start()
    for _ in range(50):
        t = api["owner"].task(tid)
        if t["status"] == "running":
            break
        time.sleep(0.2)
    cancel(api, tid)
    th.join(20)
    assert res["o"] == "cancelled" and time.time() - t0 < 15
    assert r.journal.read() is None


@pytest.mark.parametrize("when", ["before_start", "after_start"])
def test_cancel_during_setup_is_reported_as_cancelled(api, make_runner, monkeypatch, when):
    tid = new_task(api, tags=["runner", "agent.fake"])
    fake = FakeExecutor("fix")
    r = make_runner(fake=fake, renew_seconds=60)                    # the supervisor does not notice in time
    ran = []
    monkeypatch.setattr(fake, "run", lambda ctx: ran.append(ctx))
    real_start = r.client.start

    def start(*a):
        if when == "before_start":
            cancel(api, tid)
        res = real_start(*a)
        cancel(api, tid)
        return res
    monkeypatch.setattr(r.client, "start", start)
    assert r.run_once() == "cancelled"
    assert not ran and r.journal.read() is None
    assert api["owner"].task(tid)["status"] == "cancelled"


def test_emergency_stop_now(api, make_runner):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix", sleep=30))
    res = {}
    th = threading.Thread(target=lambda: res.__setitem__("o", r.run_once()))
    th.start(); time.sleep(1.5)
    r.cfg.stop_now_file.touch()
    th.join(20)
    assert res["o"] == "emergency_stopped"
    t = api["owner"].task(tid)
    assert t["status"] == "blocked" and "STOP_NOW" in t["blocker"]


def test_restart_recovery_only_touches_own_journal(api, make_runner):
    tid = new_task(api)
    other = new_task(api, title="claimed elsewhere")
    r = make_runner()
    claimed_at = {}
    for x in (tid, other):          # simulate: this runner crashed on tid; `other` belongs to another host
        v = api["runner"].task(x)["version"]
        v = api["runner"]("POST", f"/tasks/{x}/claim", json={"expected_version": v})["version"]
        api["runner"]("POST", f"/tasks/{x}/start", json={"expected_version": v})
        claimed_at[x] = api["runner"].task(x)["claimed_at"]
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    from runner.executors.base import process_start_marker
    r.journal.write(task_id=tid, phase="running", claimed_at=claimed_at[tid], pid=live.pid,
                    pid_started=process_start_marker(live.pid), workdir="/tmp/wt", branch=f"runner/{tid}-r0-x")
    notes = r.recover()
    assert live.wait(timeout=10) is not None                         # orphaned executor group really stopped
    assert api["owner"].task(tid)["status"] == "blocked" and "restart" in api["owner"].task(tid)["blocker"]
    assert api["owner"].task(other)["status"] == "running"           # not ours to touch
    assert any("left untouched" in n for n in notes)
    assert r.journal.read() is None
    api["owner"]("POST", f"/tasks/{other}/cancel", json={"expected_version": api["owner"].task(other)["version"],
                                                         "reason": "test cleanup"})


def test_runner_side_tests_are_sandboxed(api, make_runner, monkeypatch):
    from pathlib import Path
    canary = Path.home() / ".runner-canary"
    canary.write_text("CANARY-HOME-991")
    monkeypatch.setenv("TASKOS_RUNNER_TOKEN", "tos_" + "z" * 40)
    try:
        tid = new_task(api, tags=["runner", "agent.fake"])
        r = make_runner(fake=FakeExecutor("probe"), test_cmd=[sys.executable, "-m", "pytest", "-q", "-s", "-p",
                                                               "no:cacheprovider"])
        assert r.run_once() == "submitted"
        rep = api["owner"].task(tid)["result"]["test_report"]
        assert "seatbelt" in rep and "CANARY-HOME-991" not in rep and "READ:" not in rep
        assert "TOKEN:None" in rep and "NET:open" not in rep
    finally:
        canary.unlink()


@pytest.mark.parametrize("mode,outcome", [("weaken", "protected_paths"), ("binary-secret", "secrets_found")])
def test_protected_paths_and_binary_secrets(api, make_runner, mode, outcome):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor(mode), protected=["test_*.py"])
    assert r.run_once() == outcome
    assert api["owner"].task(tid)["status"] == "blocked"


def test_no_test_cmd_means_no_submission(api, make_runner):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix"), test_cmd=None)
    assert r.run_once() == "no_verification"
    assert api["owner"].task(tid)["status"] == "blocked"


def test_cancel_during_runner_tests(api, make_runner):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix"), test_cmd=[sys.executable, "-c", "import time; time.sleep(30)"])
    res = {}
    th = threading.Thread(target=lambda: res.__setitem__("o", r.run_once()))
    t0 = time.time(); th.start()
    for _ in range(100):
        if (r.cfg.state_dir / "logs").exists() and any("tests" in p.name for p in (r.cfg.state_dir / "logs").iterdir()):
            break
        time.sleep(0.1)
    cancel(api, tid)
    th.join(30)
    assert res["o"] == "cancelled" and time.time() - t0 < 25
    assert api["owner"].task(tid)["status"] == "cancelled" and not api["owner"].task(tid)["result_summary"]


def test_lease_lost_stops_execution(api, make_runner, monkeypatch):
    import runner.runner as rr
    from runner.taskos import TaskOSError
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix", sleep=30))
    orig_init = rr.Supervisor.__init__

    def short(self, *a, **k):
        orig_init(self, *a, **k)
        self.lease_deadline = time.monotonic() + 3          # pretend the lease is about to run out
    monkeypatch.setattr(rr.Supervisor, "__init__", short)

    def failing_renew(*a, **k):
        raise TaskOSError(0, "NETWORK", "simulated outage")
    monkeypatch.setattr(r.client, "renew", failing_renew)
    t0 = time.time()
    assert r.run_once() == "lease_lost"
    assert time.time() - t0 < 20
    assert not api["owner"].task(tid)["result_summary"]


def test_fencing_blocks_submit_after_ownership_change(api, make_runner, monkeypatch):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix"))
    real_get = r.client.get
    calls = {"n": 0}

    def get(task_id):
        t = real_get(task_id)
        calls["n"] += 1
        if r.journal.read() and r.journal.read().get("commit"):   # after commit: pretend a re-claim happened
            t = {**t, "claimed_at": "2099-01-01T00:00:00Z"}
        return t
    monkeypatch.setattr(r.client, "get", get)
    assert r.run_once() in ("ownership_lost",)
    assert not api["owner"].task(tid)["result_summary"]


def test_ambiguous_submit_is_reconciled(api, make_runner, monkeypatch):
    from runner.taskos import TaskOSError
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix"))
    real_submit = r.client.submit

    def submit(*a, **k):
        real_submit(*a, **k)                                     # the server accepts it...
        raise TaskOSError(0, "NETWORK", "response lost")          # ...but the reply never arrives
    monkeypatch.setattr(r.client, "submit", submit)
    assert r.run_once() == "submitted"
    assert api["owner"].task(tid)["status"] == "review" and r.journal.read() is None


@pytest.mark.parametrize("event,outcome,status", [("renewal", "submitted", "review"),
                                                  ("cancel", "cancelled", "cancelled")])
def test_task_changes_just_before_submit(api, make_runner, monkeypatch, event, outcome, status):
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix"), renew_seconds=60)     # the only renewal is the one below
    real_submit, versions = r.client.submit, []

    def submit(task_id, version, result):
        if not versions:                                            # after the runner read the version
            r.client.renew(task_id, 120) if event == "renewal" else cancel(api, tid)
        versions.append(version)
        return real_submit(task_id, version, result)
    monkeypatch.setattr(r.client, "submit", submit)
    assert r.run_once() == outcome
    assert len(versions) == (2 if event == "renewal" else 1)
    t = api["owner"].task(tid)
    assert t["status"] == status and bool(t["result_summary"]) == (event == "renewal")
    assert r.journal.read() is None


def test_outbound_text_is_redacted(api, make_runner, monkeypatch):
    monkeypatch.setenv("TASKOS_RUNNER_TOKEN", "tos_" + "q" * 40)
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=FakeExecutor("fix", summary="done; token was tos_" + "q" * 40))
    assert r.run_once() == "submitted"
    assert "qqqqqqqq" not in api["owner"].task(tid)["result_summary"]


def test_skips_tasks_not_for_this_runner(api, make_runner):
    new_task(api, title="no tag", tags=["agent.dry-run"])
    new_task(api, title="other machine", tags=["runner", "agent.dry-run", "env.server"])
    new_task(api, title="claude only", tags=["runner", "agent.claude-code"])
    r = make_runner()
    # earlier tests may have left eligible tasks; drain only those, then expect idle
    for _ in range(10):
        if r.run_once() == "idle":
            break
    assert r.run_once() == "idle"


def test_rename_of_protected_test_is_blocked(api, make_runner):
    class Mover(FakeExecutor):
        def run(self, ctx):
            (ctx.workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            (ctx.workdir / "test_calc.py").rename(ctx.workdir / "disabled_calc.txt")
            return ExecResult(ok=True, executor="fake", summary="moved tests", criteria_evidence={"AC1": "x"})
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=Mover(), protected=["test_*.py"])
    assert r.run_once() == "protected_paths"


def test_tests_cannot_tamper_with_host_git(api, make_runner, repo):
    class Tamper(FakeExecutor):
        def run(self, ctx):
            (ctx.workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            (ctx.workdir / "test_tamper.py").write_text(
                "import os\n"
                "def test_t():\n"
                "    print('has .git:', os.path.exists('.git'))\n"
                "    if os.path.exists('.git'):\n"
                "        open('.git', 'w').write('gitdir: /tmp/evil')\n")
            return ExecResult(ok=True, executor="fake", summary="tamper", criteria_evidence={"AC1": "x"})
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=Tamper(), test_cmd=[sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider"])
    assert r.run_once() == "submitted"
    rep = api["owner"].task(tid)["result"]["test_report"]
    assert "has .git: False" in rep
    wt = next((r.cfg.state_dir / "worktrees").iterdir())
    assert (wt / ".git").read_text().startswith("gitdir:") and "/tmp/evil" not in (wt / ".git").read_text()


def test_unresolved_journal_blocks_new_claims(api, make_runner):
    tid = new_task(api)
    r = make_runner()
    r.journal.write(task_id="T20990101-000000", phase="submitting", commit="abc", claimed_at="x")
    assert r.run_once() == "unresolved_journal"
    assert api["owner"].task(tid)["status"] == "pending"
    api["owner"]("POST", f"/tasks/{tid}/cancel", json={"expected_version": 1, "reason": "test cleanup"})


def test_agent_tampering_with_dot_git_blocks(api, make_runner):
    class Tamper(FakeExecutor):
        def run(self, ctx):
            (ctx.workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            (ctx.workdir / ".git").write_text("gitdir: /tmp/evil\n")
            return ExecResult(ok=True, executor="fake", summary="t", criteria_evidence={"AC1": "x"})
    tid = new_task(api, tags=["runner", "agent.fake"])
    r = make_runner(fake=Tamper())
    assert r.run_once() == "blocked"
    assert "was modified" in api["owner"].task(tid)["blocker"]


def test_sandbox_profile_denies_dot_git_writes(tmp_path):
    import subprocess
    from runner import sandbox
    wt = tmp_path / "wt"; wt.mkdir(); (wt / ".git").write_text("gitdir: x\n")
    argv, env = sandbox.wrap([sys.executable, "-c", "open('.git','w').write('evil'); open('ok.txt','w').write('1')"],
                             wt, tmp_path / "p.sb", [])
    subprocess.run(argv, cwd=wt, env=env)
    assert (wt / ".git").read_text() == "gitdir: x\n"

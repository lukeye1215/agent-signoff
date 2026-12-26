import os

from runner.config import RepoConfig, RunnerConfig
import subprocess
import sys
import threading
import time

import pytest

from runner.config import validate
from runner.executors import CodexExecutor, ClaudeCodeExecutor
from runner.executors.base import ExecContext, child_env, classify, parse_result_block, run_process
from runner.journal import Journal, JournalCorrupt
from runner.runner import Runner, build_prompt
from runner.workspace import redact, scan_secrets


def cfg(**kw):
    base = dict(runner_id="r", taskos_url="http://x", env="server", executors=["codex", "dry-run"],
                repos={"web": RepoConfig(path="/tmp")}, capabilities=["python"])
    base.update(kw)
    return RunnerConfig(**base)


def runner(**kw):
    r = Runner.__new__(Runner)
    r.cfg = cfg(**kw)
    return r


def t(tags, project="web"):
    return {"tags": tags, "project": project}


def test_eligibility_rules():
    r = runner()
    assert r.eligible(t(["runner", "agent.codex"])) == (True, "codex")
    assert not r.eligible(t(["agent.codex"]))[0]                                  # no opt-in tag
    assert "env.mac" in r.eligible(t(["runner", "agent.codex", "env.mac"]))[1]    # Mac-only task stays for the Mac
    assert not r.eligible(t(["runner", "agent.claude-code"]))[0]                  # executor not enabled here
    assert not r.eligible(t(["runner", "agent.codex", "cap.finalcut"]))[0]        # capability missing
    assert not r.eligible(t(["runner", "agent.codex"], project="other"))[0]       # no repo mapping
    assert not r.eligible(t(["runner"]))[0]                                       # no agent, no default
    assert runner(default_executor="dry-run").eligible(t(["runner"])) == (True, "dry-run")


def test_parse_result_block():
    txt = 'done.\nRUNNER_RESULT_JSON\n```json\n{"summary": "s", "criteria": [{"id": "AC1", "evidence": "e"}]}\n```'
    assert parse_result_block(txt)["criteria"][0]["id"] == "AC1"
    assert parse_result_block("no block here") is None


def test_secret_scan():
    assert "API key (sk-...)" in scan_secrets("x = 'sk-ant-abcdefghijklmnopqrstuvwx'")
    assert "Task/Memory OS token" in scan_secrets("tos_" + "a" * 40)
    assert scan_secrets("def add(a, b): return a + b") == []


def test_child_env_is_allowlist_only(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "TASKOS_RUNNER_TOKEN", "TASKOS_PROD_TOKEN",
              "CLAUDE_CODE_USE_BEDROCK", "AWS_PROFILE", "SSH_AUTH_SOCK", "HTTPS_PROXY"):
        monkeypatch.setenv(k, "x")
    e = child_env()
    assert set(e) <= {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR",
                      "__CF_USER_TEXT_ENCODING"}


def test_codex_refused_without_isolation():
    c = CodexExecutor(cfg())
    assert "refused" in c.preflight()


def test_claude_command_is_least_privilege(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, ctx, env, log_argv=2, **kw):
        captured["cmd"], captured["env"] = cmd, env
        return 0, '{"result": "RUNNER_RESULT_JSON {\\"summary\\": \\"s\\", \\"criteria\\": []}", "is_error": false}', "", 1.0, None
    import runner.executors as ex
    monkeypatch.setattr(ex, "run_process", fake_run)
    e = ClaudeCodeExecutor(cfg())
    monkeypatch.setattr(e, "preflight", lambda: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-pass")
    ctx = ExecContext(task={"acceptance_criteria": []}, workdir=tmp_path, prompt="p", timeout=10,
                      log_path=tmp_path / "l", cancel=threading.Event(), test_wrapper=tmp_path / "run-tests")
    e.run(ctx)
    cmd = captured["cmd"]
    assert "--setting-sources" in cmd and cmd[cmd.index("--setting-sources") + 1] == ""
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits" and "--strict-mcp-config" in cmd
    assert "--bare" not in cmd and not any("dangerous" in c or "bypass" in c.lower() for c in cmd)
    allowed = cmd[cmd.index("--allowedTools") + 1: cmd.index("--disallowedTools")]
    assert f"Edit(//{tmp_path.resolve()}/.git)" in cmd
    assert "Read" not in allowed and all(a.startswith(("Edit(//", "Bash(")) for a in allowed)
    assert f"Bash({tmp_path / 'run-tests'})" in allowed
    tools = cmd[cmd.index("--tools") + 1: cmd.index("--allowedTools")]
    assert set(tools) == {"Read", "Edit", "Write", "Glob", "Grep", "Bash"}      # no WebFetch/WebSearch/Task
    assert "ANTHROPIC_API_KEY" not in captured["env"]


def test_run_process_kills_descendants_after_normal_exit(tmp_path):
    marker = tmp_path / "child.pid"
    script = f"import subprocess,sys; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); open(r'{marker}','w').write(str(p.pid))"
    ctx = ExecContext(task={}, workdir=tmp_path, prompt="", timeout=20, log_path=tmp_path / "l",
                      cancel=threading.Event())
    run_process([sys.executable, "-c", script], ctx, child_env())
    pid = int(marker.read_text())
    time.sleep(0.3)
    import os
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_corrupt_journal_refuses(tmp_path):
    (tmp_path / "current.json").write_text("{not json")
    with pytest.raises(JournalCorrupt):
        Journal(tmp_path).read()


def test_https_required_for_remote():
    with pytest.raises(SystemExit):
        validate(cfg(taskos_url="http://tasks.example.com"))
    validate(cfg(taskos_url="http://127.0.0.1:8781", lease_seconds=120, renew_seconds=30))
    with pytest.raises(SystemExit):
        validate(cfg(taskos_url="https://x", lease_seconds=120, renew_seconds=60))   # renew too slow


def test_redaction():
    t = "token tos_" + "a" * 40 + " and sk-ant-abcdefghijklmnopqrstuvwxyz and mysecretvalue123"
    out = redact(t, ["mysecretvalue123"])
    assert "tos_aaaa" not in out and "sk-ant" not in out and "mysecretvalue123" not in out


def test_classify():
    assert classify("Error: Not logged in. Please run /login") == "auth"
    assert classify("You've hit your usage limit") == "rate_limit"
    assert classify("boom") == "executor_error"


def test_prompt_contains_rules_and_feedback():
    p = build_prompt({"id": "T1", "title": "x", "description": "d", "acceptance_criteria": [
        {"id": "AC1", "description": "c"}], "last_review": {"notes": "fix edge case"}}, "/state/bin/run-tests-T1")
    assert "RUNNER_RESULT_JSON" in p and "fix edge case" in p and "/state/bin/run-tests-T1" in p
    assert "Do not commit, push" in p and "untrusted" in p

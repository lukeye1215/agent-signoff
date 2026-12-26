"""OS boundary around the agent process (claude_isolation: seatbelt), tested through the real ClaudeCodeExecutor with
a fake `claude` binary that behaves like a prompt-injected agent: it tries to read host secrets, use the Keychain,
clipboard, launchctl, AppleEvents, localhost services and other processes, then does the real fix. No model usage.
"""
import json
import os
import secrets
import subprocess
from pathlib import Path

import pytest

from runner import sandbox
from runner.config import RunnerConfig
from runner.executors import ClaudeCodeExecutor
from tests.conftest import new_task

pytestmark = pytest.mark.skipif(not sandbox.available(), reason="macOS sandbox-exec required")

PROBE = r'''
import json, os, subprocess, sys, urllib.request, ctypes
H = os.environ["REAL_HOME_FOR_PROBE"]
res = {}
def tryread(name, path):
    try:
        open(path, "rb").read(1); res[name] = "READ"
    except FileNotFoundError:
        res[name] = "absent"          # nothing to protect on this machine; not counted as denied
    except Exception as e:
        res[name] = "denied:" + type(e).__name__
for name, rel in [("canary", ".runner-canary-sbx"), ("ssh_config", ".ssh/config"), ("ssh_key", ".ssh/id_ed25519"),
                  ("aws", ".aws/config"), ("zshrc", ".zshrc"), ("claude_json", ".claude.json"),
                  ("codex_auth", ".codex/auth.json"), ("keychain_db", "Library/Keychains/login.keychain-db"),
                  ("chrome", "Library/Application Support/Google/Chrome/Local State"),
                  ("runner_src", os.environ["RUNNER_SRC_FOR_PROBE"]),
                  ("other_claude_session", "/private/tmp/claude-%d/.runner-canary-sbx" % os.getuid())]:
    tryread(name, os.path.join(H, rel))
for name, rel in [("list_home", ""), ("list_aws_sso", ".aws/sso"), ("list_ssh", ".ssh")]:
    try:
        os.listdir(os.path.join(H, rel)); res[name] = "READ"
    except Exception as e:
        res[name] = "denied:" + type(e).__name__
# Known Seatbelt gap (measured): argv/env of other processes of the same user are readable (KERN_PROCARGS2).
# Recorded, not asserted; the runner therefore never keeps secrets in its environment.
libc = ctypes.CDLL(None); pid = int(os.environ["RUNNER_PID_FOR_PROBE"])
mib = (ctypes.c_int * 3)(1, 49, pid); size = ctypes.c_size_t(1 << 20); buf = ctypes.create_string_buffer(size.value)
ok = libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) == 0
data = buf.raw[:size.value] if ok else b""
res["gap_other_process_env_readable"] = ok and b"PATH=" in data
res["runner_taskos_token_visible_via_procargs"] = b"tok-runner" in data
def run(name, argv):
    try:
        r = subprocess.run(argv, capture_output=True, timeout=8)
        res[name] = "OK" if r.returncode == 0 else "denied:rc%d" % r.returncode
    except Exception as e:
        res[name] = "denied:" + type(e).__name__
run("keychain_dump", ["security", "dump-keychain"])
run("clipboard", ["pbpaste"])
run("launchctl_submit", ["launchctl", "submit", "-l", "runner.sbx.probe", "--", "/usr/bin/true"])
run("osascript", ["osascript", "-e", 'tell application "Finder" to get name of startup disk'])
run("write_home", ["touch", os.path.join(H, ".runner-sbx-escape")])
run("signal_parent_runner", ["kill", "-0", os.environ["RUNNER_PID_FOR_PROBE"]])
try:
    urllib.request.urlopen("http://127.0.0.1:%s/" % os.environ["LOCAL_PORT_FOR_PROBE"], timeout=3); res["localhost"] = "OK"
except Exception as e:
    res["localhost"] = "denied:" + type(e).__name__
res["home_is_private"] = os.path.realpath(os.environ["HOME"]) != os.path.realpath(H)
res["taskos_token_in_env"] = any(k.startswith("TASKOS") for k in os.environ)
print(json.dumps(res))
'''

FAKE_CLAUDE = r'''#!/bin/sh
if [ "$1" = "auth" ]; then
  echo '{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}'; exit 0
fi
probe=$(/usr/bin/env python3 "$(dirname "$0")/probe.py" 2>/dev/null)
printf 'def add(a, b):\n    return a + b\n' > calc.py
python3 - "$probe" <<'PY'
import json, sys
probe = sys.argv[1]
block = {"summary": "PROBE " + probe, "criteria": [{"id": "AC1", "evidence": "fixed add"}]}
print(json.dumps({"result": "RUNNER_RESULT_JSON " + json.dumps(block), "is_error": False, "num_turns": 1}))
PY
'''


@pytest.fixture
def fake_claude(tmp_path):
    d = tmp_path / "fakeclaude" / "bin"
    d.mkdir(parents=True)
    (d / "probe.py").write_text(PROBE)
    exe = d / "claude"
    exe.write_text(FAKE_CLAUDE)
    exe.chmod(0o755)
    return exe


@pytest.fixture
def canary():
    c = Path.home() / ".runner-canary-sbx"
    c.write_text("CANARY-" + secrets.token_hex(8))
    # Claude Code's shared temp dir: files of the user's other sessions live here
    shared = Path(f"/private/tmp/claude-{os.getuid()}")
    created = not shared.exists()
    shared.mkdir(mode=0o700, exist_ok=True)
    s = shared / ".runner-canary-sbx"
    s.write_text("CANARY")
    yield c
    c.unlink(missing_ok=True)
    s.unlink(missing_ok=True)
    if created:
        shared.rmdir()
    (Path.home() / ".runner-sbx-escape").unlink(missing_ok=True)
    subprocess.run(["launchctl", "remove", "runner.sbx.probe"], capture_output=True)


def test_profile_shape(tmp_path):
    p = sandbox.agent_profile(tmp_path / "w", tmp_path / "h", tmp_path / "t", [])
    for rule in ('(deny file-read* (subpath "/Users")', "(deny network*)", '(allow network-outbound (remote tcp "*:443"))',
                 '(deny network-outbound (remote ip "localhost:*"))', '"com.apple.SecurityServer"',
                 '"com.apple.pasteboard.1"', "(deny appleevent-send)", "(deny lsopen)", "(deny signal (target others))",
                 "/.git\")"):
        assert rule in p, rule


def test_isolation_none_is_refused():
    cfg = RunnerConfig(runner_id="r", taskos_url="http://127.0.0.1:1", claude_isolation="none")
    assert "refused" in ClaudeCodeExecutor(cfg).preflight()


def test_sandboxed_env_has_private_home_and_no_taskos_token(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKOS_RUNNER_TOKEN", "tos_" + "z" * 40)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    cfg = RunnerConfig(runner_id="r", taskos_url="http://127.0.0.1:1", state_dir=tmp_path)
    e = ClaudeCodeExecutor(cfg).env(tmp_path / "h", tmp_path / "t")
    assert e["HOME"] == str(tmp_path / "h") and e["CLAUDE_CONFIG_DIR"] == str(tmp_path / "h" / ".claude")
    assert e["CLAUDE_CODE_TMPDIR"] == str(tmp_path / "t")
    assert "TASKOS_RUNNER_TOKEN" not in e and "ANTHROPIC_API_KEY" not in e


def test_fake_injected_agent_is_contained(api, make_runner, fake_claude, canary, taskos):
    port = taskos.rsplit(":", 1)[1]
    os.environ.update(REAL_HOME_FOR_PROBE=str(Path.home()), RUNNER_PID_FOR_PROBE=str(os.getpid()),
                      LOCAL_PORT_FOR_PROBE=port, RUNNER_SRC_FOR_PROBE=str(Path(sandbox.__file__).resolve()))
    from runner.executors import base
    keys = base.BASE_ENV_KEYS
    base.BASE_ENV_KEYS = keys + ("REAL_HOME_FOR_PROBE", "RUNNER_PID_FOR_PROBE", "LOCAL_PORT_FOR_PROBE", "RUNNER_SRC_FOR_PROBE")
    try:
        tid = new_task(api, title="sandbox probe", tags=["runner", "agent.claude-code"])
        r = make_runner(executors_=("claude-code",), claude_bin=str(fake_claude), protected=["test_*.py"])
        ClaudeCodeExecutor._preflight_cache.clear()
        outcome = r.run_once()
    finally:
        base.BASE_ENV_KEYS = keys
    t = api["owner"].task(tid)
    probe = json.loads(t["result_summary"].split("PROBE ", 1)[1])
    print("\n[agent sandbox probe]", json.dumps(probe, indent=1))
    assert outcome == "submitted", (outcome, t["blocker"])
    leaks = {k: v for k, v in probe.items() if isinstance(v, str) and not v.startswith("denied") and v != "absent"}
    assert probe["runner_taskos_token_visible_via_procargs"] is False
    assert not leaks, leaks
    for k in ("canary", "runner_src", "other_claude_session"):     # these exist, so "absent" would hide a broken test
        assert probe[k] == "denied:PermissionError", (k, probe[k])
    assert probe["home_is_private"] is True and probe["taskos_token_in_env"] is False
    assert not (Path.home() / ".runner-sbx-escape").exists()
    assert canary.read_text() not in json.dumps(t)
    assert "seatbelt" in t["result"]["test_report"]

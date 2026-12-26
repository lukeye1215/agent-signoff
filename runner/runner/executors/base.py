"""Uniform executor interface + supervised subprocess execution."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

RESULT_MARKER = "RUNNER_RESULT_JSON"
MAX_CAPTURE = 5 * 1024 * 1024       # keep at most the last 5 MB of each stream in memory

TIMEOUT, CANCELLED, AUTH, RATE_LIMIT, TOOL_DENIED, EXEC_ERROR, PARSE_ERROR, NOT_AVAILABLE = (
    "timeout", "cancelled", "auth", "rate_limit", "tool_denied", "executor_error", "parse_error", "not_available")

# Child environments are built from this allowlist; anything else (tokens, API keys, provider switches such as
# CLAUDE_CODE_USE_BEDROCK, proxies, SSH agent sockets) is dropped.
BASE_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR",
                 "__CF_USER_TEXT_ENCODING")


@dataclass
class ExecContext:
    task: dict
    workdir: Path
    prompt: str
    timeout: int
    log_path: Path
    cancel: threading.Event
    on_spawn: object = None           # callback(pid, start_marker) for the journal
    test_wrapper: Path | None = None  # sandboxed test script the agent may run
    read_paths: list = field(default_factory=list)  # toolchain dirs a sandboxed agent may read


@dataclass
class ExecResult:
    ok: bool
    summary: str = ""
    criteria_evidence: dict[str, str] = field(default_factory=dict)
    unfinished: list[str] = field(default_factory=list)
    error_class: str | None = None
    error: str | None = None
    exit_code: int | None = None
    duration_s: float = 0.0
    usage: dict = field(default_factory=dict)
    executor: str = ""


class Executor:
    name = "base"

    def preflight(self) -> str | None:
        """Return an error string if this executor must not run (fail closed), else None."""
        return None

    def run(self, ctx: ExecContext) -> ExecResult:
        raise NotImplementedError


def child_env(extra_keys: tuple[str, ...] = (), extra: dict | None = None) -> dict:
    keys = BASE_ENV_KEYS + tuple(extra_keys)
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(extra or {})
    return env


def process_start_marker(pid: int) -> str | None:
    """Start time of a process, used to avoid signalling a recycled PID during recovery."""
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip() or None


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS returns EPERM when only an unreaped (zombie) leader is left. We only ever signal groups we created
        # (recovery verifies the process start time first), so treat this as "no live members".
        return False


def kill_group(pgid: int, grace: float = 5.0) -> bool:
    """SIGTERM the whole process group, then SIGKILL survivors. True if no live member remains."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        if not _group_alive(pgid):
            return True
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return not _group_alive(pgid)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _group_alive(pgid):
                return True
            time.sleep(0.1)
    return not _group_alive(pgid)


def run_process(cmd: list[str], ctx: ExecContext, env: dict, log_argv: int = 2):
    """Run in a new session/process group; enforce timeout + cancellation; ALWAYS clean up the whole group, also
    after a normal exit (descendants that stay in the group are killed). Output capture is bounded.
    Returns (exit_code, stdout, stderr, seconds, stop_reason)."""
    t0 = time.monotonic()
    ctx.log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(ctx.log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as log:
        log.write(f"$ {' '.join(cmd[:log_argv])} ... (cwd={ctx.workdir})\n")   # never log the prompt
        log.flush()
        if ctx.cancel.is_set():
            return None, "", "", 0.0, CANCELLED
        p = subprocess.Popen(cmd, cwd=ctx.workdir, env=env,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        stop_reason = None
        threads: list[threading.Thread] = []
        out_q, err_q = deque(), deque()
        lock = threading.Lock()
        try:
            if ctx.on_spawn:
                ctx.on_spawn(p.pid, process_start_marker(p.pid))
            sizes = {"out": 0, "err": 0}

            def pump(stream, q, key):
                for line in stream:
                    with lock:
                        q.append(line)
                        sizes[key] += len(line)
                        while sizes[key] > MAX_CAPTURE and q:
                            sizes[key] -= len(q.popleft())
                        log.write(line)
                        log.flush()
            threads = [threading.Thread(target=pump, args=(p.stdout, out_q, "out"), daemon=True),
                       threading.Thread(target=pump, args=(p.stderr, err_q, "err"), daemon=True)]
            for t in threads:
                t.start()
            while p.poll() is None:
                if time.monotonic() - t0 > ctx.timeout:
                    stop_reason = TIMEOUT
                elif ctx.cancel.is_set():
                    stop_reason = CANCELLED
                if stop_reason:
                    break
                time.sleep(0.2)
        finally:
            kill_group(p.pid)          # leader and any remaining descendants in the group
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for t in threads:
            t.join(timeout=5)
        with lock:
            log.write(f"\n[exit={p.returncode} stop={stop_reason}]\n")
            out, err = "".join(out_q), "".join(err_q)
    return p.returncode, out, err, time.monotonic() - t0, stop_reason


def parse_result_block(text: str) -> dict | None:
    i = text.rfind(RESULT_MARKER)
    if i < 0:
        return None
    m = re.search(r"\{.*\}", text[i + len(RESULT_MARKER):], re.S)
    if not m:
        return None
    blob = m.group(0)
    for end in range(len(blob), 0, -1):
        if blob[end - 1] != "}":
            continue
        try:
            return json.loads(blob[:end])
        except ValueError:
            continue
    return None


def classify(text: str) -> str:
    s = text.lower()
    if any(x in s for x in ("not logged in", "invalid api key", "unauthorized", "401", "please run /login",
                             "authentication")):
        return AUTH
    if any(x in s for x in ("rate limit", "usage limit", "429", "limit reached", "quota")):
        return RATE_LIMIT
    return EXEC_ERROR


def fill_from_block(res: ExecResult, block: dict | None) -> ExecResult:
    if not block:
        res.ok = False
        res.error_class = res.error_class or PARSE_ERROR
        res.error = res.error or f"executor did not return a {RESULT_MARKER} block"
        return res
    res.summary = str(block.get("summary", ""))[:4000]
    for c in block.get("criteria") or []:
        if isinstance(c, dict) and c.get("id") and c.get("evidence"):
            res.criteria_evidence[str(c["id"])] = str(c["evidence"])[:4000]
    res.unfinished = [str(x)[:500] for x in (block.get("unfinished") or [])][:30]
    return res

"""Git worktree per execution, isolated git, sandboxed verification, secret scan, commit.

The main checkout is never modified. Git runs without global/system config, hooks or fsmonitor, with timeouts.
Order: agent edits -> scan + commit candidate -> run tests (sandboxed) on exactly that commit -> submit that commit.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from runner import sandbox
from runner.config import RepoConfig
from runner.executors.base import ExecContext, run_process

SECRET_PATTERNS = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key"),
    (r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}", "API key (sk-...)"),
    (r"\bAKIA[0-9A-Z]{16}\b", "AWS access key"),
    (r"\bgh[pousr]_[A-Za-z0-9]{30,}", "GitHub token"),
    (r"\bxox[abprs]-[A-Za-z0-9-]{10,}", "Slack token"),
    (r"\bAIza[0-9A-Za-z_-]{30,}", "Google API key"),
    (r"\b(?:tos|mem|mat|mrt)_[A-Za-z0-9_-]{30,}", "Task/Memory OS token"),
    (r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", "JWT / OAuth token"),
    (r"(?i)\b(?:password|passwd|api[_-]?key|secret|token)\s*[:=]\s*['\"][^'\"\s]{8,}['\"]", "credential assignment"),
]
_compiled = [(re.compile(rx, re.ASCII), label) for rx, label in SECRET_PATTERNS]   # ASCII \b: binary-safe

GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_OPTIONAL_LOCKS": "0"}
GIT_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "user.name=agent-runner",
            "-c", "user.email=runner@localhost", "-c", "commit.gpgsign=false"]


def git(cwd: Path, *args, check=True, timeout=120, binary=False):
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
    env.update(GIT_ENV)
    r = subprocess.run(["git", *GIT_SAFE, *args], cwd=cwd, capture_output=True, text=not binary, env=env,
                       timeout=timeout)
    if check and r.returncode != 0:
        err = r.stderr.decode(errors="replace") if binary else r.stderr
        raise RuntimeError(f"git {' '.join(args[:3])}: {err.strip()[:300]}")
    return r.stdout if binary else r.stdout.strip()


@dataclass
class Workspace:
    repo: RepoConfig
    path: Path
    branch: str
    base_commit: str
    gitfile: str = ""        # content of <worktree>/.git at creation; verified before any host git call


class WorktreeTampered(RuntimeError):
    pass


def check_integrity(ws: Workspace) -> None:
    gf = ws.path / ".git"
    if gf.is_symlink() or not gf.is_file() or gf.read_text() != ws.gitfile:
        raise WorktreeTampered(f"{gf} was modified; refusing to run git in this worktree")


def prepare(repo: RepoConfig, root: Path, task_id: str, attempt: int) -> Workspace:
    """New worktree on a unique branch runner/<task>-r<attempt>-<utc>. Existing branches are never deleted."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    branch = f"runner/{task_id}-r{attempt}-{stamp}"
    path = (root / f"{task_id}-r{attempt}-{stamp}").resolve()
    base = git(repo.path, "rev-parse", repo.base_branch)
    root.mkdir(parents=True, exist_ok=True)
    git(repo.path, "worktree", "add", "-q", "-b", branch, str(path), base)
    return Workspace(repo, path, branch, base, (path / ".git").read_text())


def scan_secrets(text: str) -> list[str]:
    return sorted({label for rx, label in _compiled if rx.search(text)})


def redact(text: str | None, extra: list[str] | None = None) -> str | None:
    """Mask secrets before anything leaves the machine (Task OS fields)."""
    if text is None:
        return None
    for rx, label in _compiled:
        text = rx.sub(f"[REDACTED {label}]", text)
    for s in extra or []:
        if s and len(s) >= 8:
            text = text.replace(s, "[REDACTED]")
    return text


def commit_candidate(ws: Workspace, message: str) -> dict:
    """Stage everything, enforce protected paths, scan every staged blob (text AND binary), commit if clean."""
    check_integrity(ws)
    git(ws.path, "add", "-A")
    # --no-renames: a moved protected file shows up as delete+add, so both sides are checked
    names = [n for n in git(ws.path, "diff", "--cached", "--name-only", "--no-renames", "-z").split("\0") if n]
    stat = git(ws.path, "diff", "--cached", "--stat")
    if not names:
        return {"changed": False, "stat": "", "commit": None, "secrets": [], "protected": []}
    protected = sorted({n for n in names for pat in ws.repo.protected_paths if fnmatch.fnmatch(n, pat)})
    secrets = set()
    for n in names:
        blob = git(ws.path, "show", f":{n}", check=False, binary=True) or b""
        secrets.update(scan_secrets(blob.decode("latin-1")))
    if protected or secrets:
        git(ws.path, "reset", "-q")
        return {"changed": True, "stat": stat, "commit": None, "secrets": sorted(secrets), "protected": protected}
    git(ws.path, "commit", "-q", "--no-verify", "-m", message)
    return {"changed": True, "stat": stat, "commit": git(ws.path, "rev-parse", "HEAD"), "secrets": [],
            "protected": []}


def snapshot(ws: Workspace, commit: str, dest: Path) -> Path:
    """Export exactly `commit` (no .git metadata) into a fresh directory for verification."""
    import io
    import shutil
    import tarfile
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    check_integrity(ws)
    data = git(ws.path, "archive", "--format=tar", commit, binary=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")
    return dest


def run_tests(ws: Workspace, commit: str | None, log_path: Path, cancel: threading.Event, profile_path: Path,
              allow_unsandboxed: bool, snapshot_root: Path) -> dict | None:
    """Run the repo's test command on a disposable snapshot of exactly `commit` (no .git, so tests can't influence
    host git), sandboxed, cancellable, process-group cleanup. The snapshot is deleted without invoking git."""
    import shutil
    if not ws.repo.test_cmd:
        return None
    cmd = list(ws.repo.test_cmd)
    if not sandbox.available() and not allow_unsandboxed:
        return {"cmd": " ".join(cmd), "exit_code": None, "passed": False, "mode": "refused",
                "tail": "no OS sandbox available on this host; refusing to execute agent-written code"}
    snap = snapshot(ws, commit or "HEAD", snapshot_root)
    try:
        if sandbox.available():
            argv, env = sandbox.wrap(cmd, snap, profile_path, ws.repo.sandbox_read_paths)
            mode = "seatbelt"
        else:
            argv, env = cmd, {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
            env.update(HOME=str(snap))
            mode = "container (unsandboxed by config)"
        ctx = ExecContext(task={}, workdir=snap, prompt="", timeout=ws.repo.test_timeout, log_path=log_path,
                          cancel=cancel)
        code, out, err, secs, stop = run_process(argv, ctx, env, log_argv=len(argv))
    finally:
        shutil.rmtree(snap, ignore_errors=True)
    tail = (out + err)[-3000:]
    if stop:
        tail += f"\n[stopped: {stop}]"
    return {"cmd": " ".join(cmd), "exit_code": code, "passed": code == 0 and not stop, "mode": mode,
            "stopped": stop, "tail": tail}

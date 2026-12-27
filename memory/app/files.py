"""Memory ids, path safety, front matter, git, locking, audit. No business rules here."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

from app import config

# ---------------------------------------------------------------- ids & paths
SCOPE_DIRS = {"global": "global", "domains": "domain", "projects": "project", "events": "event"}
ID_RE = re.compile(r"(global|domains|projects|events)(/[a-z0-9][a-z0-9_.-]{0,63}){1,4}")  # use with fullmatch
ROOT_ID = "MEMORY"  # the routing index, MEMORY.md
PROPOSAL_DIR = "_proposals"


log = logging.getLogger("memory")


class MemoryError_(Exception):
    """Expected, user-facing error (bad id, permission, conflict...)."""


def _is_id(memory_id: str) -> bool:
    """True for the one canonical spelling of an id. `x.md` is not an id: it would be a second name for `x`."""
    return memory_id == ROOT_ID or bool(
        ID_RE.fullmatch(memory_id) and ".." not in memory_id and not memory_id.endswith((".", ".md")))


def validate_id(memory_id: str) -> str:
    """Return the canonical id. Permissions are checked on the result, so each note must have exactly one."""
    memory_id = (memory_id or "").strip().removesuffix(".md")
    if not _is_id(memory_id):
        raise MemoryError_(
            f"invalid memory id {memory_id!r}. Use e.g. 'MEMORY', 'global/rules', 'domains/cooking', "
            "'projects/demo-app', 'events/2026/12/2026-12-03-xxx' (lowercase a-z 0-9 . _ -)."
        )
    return memory_id


def id_to_path(memory_id: str) -> Path:
    memory_id = validate_id(memory_id)
    root = config.MEMORY_DIR.resolve()
    p = (root / f"{memory_id}.md").resolve()
    if root not in p.parents and p != root / "MEMORY.md":
        raise MemoryError_("path escapes memory root")
    return p


def scope_of(memory_id: str) -> str:
    if memory_id == ROOT_ID:
        return "index"
    return SCOPE_DIRS[memory_id.split("/", 1)[0]]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- front matter
META_KEYS = ["id", "title", "scope", "domain", "status", "version", "created_at", "updated_at",
             "source", "author_agent", "keywords", "summary"]


def parse(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            try:
                meta = yaml.safe_load(text[4:end]) or {}
            except (yaml.YAMLError, ValueError) as e:
                raise MemoryError_(f"the front matter is not valid YAML ({type(e).__name__})") from None
            body = text[end + 4:].lstrip("\n")
            return (meta if isinstance(meta, dict) else {}), body
    return {}, text


def dump(meta: dict, body: str) -> str:
    ordered = {k: meta[k] for k in META_KEYS if k in meta}
    ordered.update({k: v for k, v in meta.items() if k not in ordered})
    fm = yaml.safe_dump(ordered, allow_unicode=True, sort_keys=False, default_flow_style=None).strip()
    return f"---\n{fm}\n---\n\n{body.rstrip()}\n"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


@dataclass
class Doc:
    id: str
    meta: dict
    body: str
    path: Path = field(repr=False, default=None)

    @property
    def version(self) -> int:
        return int(self.meta.get("version", 0) or 0)


def load_doc(memory_id: str) -> Doc | None:
    """None if the note does not exist. MemoryError_ if it exists but cannot be read (a bad manual edit)."""
    p = id_to_path(memory_id)
    if not p.exists():
        return None
    try:
        meta, body = parse(p.read_text(encoding="utf-8"))
        doc = Doc(id=memory_id, meta=meta, body=body, path=p)
        doc.version  # must be a number: conflict checks depend on it
    except (MemoryError_, UnicodeDecodeError, ValueError, TypeError) as e:
        raise MemoryError_(f"{memory_id} cannot be read: {e}. Repair the file by hand; it was not changed.") from None
    if not isinstance(meta.get("keywords"), (list, type(None))):
        meta["keywords"] = [meta["keywords"]]
    return doc


def try_load_doc(memory_id: str) -> Doc | None:
    """For code that goes through many notes: one that cannot be read is logged and skipped."""
    try:
        return load_doc(memory_id)
    except MemoryError_ as e:
        log.warning("skipped: %s", e)
        return None


def iter_ids() -> list[str]:
    root = config.MEMORY_DIR
    out = []
    if (root / "MEMORY.md").exists():
        out.append(ROOT_ID)
    for d in SCOPE_DIRS:
        for p in sorted((root / d).rglob("*.md")):
            if p.is_symlink():
                continue
            mid = p.relative_to(root).with_suffix("").as_posix()
            if _is_id(mid):
                out.append(mid)
    return out


# ---------------------------------------------------------------- locking
_thread_lock = threading.RLock()


@contextmanager
def write_lock():
    """Serialise all writes: thread lock (one process) + flock (several processes/containers)."""
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with _thread_lock:
        with open(config.STATE_DIR / "write.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


# ---------------------------------------------------------------- git
HEX_RE = re.compile(r"^[0-9a-f]{7,40}$")


def git(*args: str, check: bool = True) -> str:
    env = {**os.environ, "GIT_COMMITTER_NAME": "signoff-memory", "GIT_COMMITTER_EMAIL": "server@memory.local"}
    r = subprocess.run(["git", "-C", str(config.MEMORY_DIR), *args], capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def ensure_repo() -> None:
    config.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    if not (config.MEMORY_DIR / ".git").exists():
        git("init", "-q", "-b", "main")
        git("config", "user.name", "signoff-memory")
        git("config", "user.email", "server@memory.local")


def commit(paths: list[Path], author: str, message: str) -> str:
    rels = [str(p.relative_to(config.MEMORY_DIR)) for p in paths]
    git("add", "-A", "--", *rels)
    if not git("status", "--porcelain", "--", *rels).strip():
        return git("rev-parse", "--short", "HEAD").strip()
    git("commit", "-q", f"--author={author} <{author}@memory.local>", "-m", message, "--", *rels)
    return git("rev-parse", "--short", "HEAD").strip()


def save(changes: dict[Path, str | None], author: str, message: str) -> str:
    """Write (or with None delete) files and commit them together. If git fails, put the old files back: an error must
    mean that nothing was saved, or a retry would add the same text twice. Call with write_lock held."""
    before = {p: p.read_bytes() if p.exists() else None for p in changes}
    try:
        for p, text in changes.items():
            if text is None:
                p.unlink()
            else:
                atomic_write(p, text)
        return commit(list(changes), author, message)
    except (RuntimeError, OSError) as e:
        for p, old in before.items():
            if old is None:
                p.unlink(missing_ok=True)
            else:
                p.write_bytes(old)
        try:
            git("reset", "-q", "--", *(str(p.relative_to(config.MEMORY_DIR)) for p in changes), check=False)
        except OSError:
            pass
        log.error("not saved: %s", e)
        raise MemoryError_("not saved: git could not record the change. Nothing was changed; try again later.") from None


def uncommitted() -> list[str]:
    """Ids of notes that were changed outside this program and not committed."""
    out = git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    ids = [e[3:-3] for e in out.split("\0") if e.endswith(".md")]
    return [i for i in ids if _is_id(i) and id_to_path(i).exists()]


def committed_version(path: Path) -> int:
    """Version of the note in the last commit; 0 if it is new or was unreadable."""
    try:
        return int(parse(show_at(path, git("rev-parse", "HEAD").strip()))[0].get("version") or 0)
    except (MemoryError_, RuntimeError, ValueError, TypeError):
        return 0


def history(path: Path, limit: int = 20) -> list[dict]:
    # no --follow: it can jump to another note with similar text, which the caller may not be allowed to read
    rel = str(path.relative_to(config.MEMORY_DIR))
    out = git("log", f"-n{int(limit)}", "--format=%h%x1f%an%x1f%aI%x1f%s", "--", rel, check=False)
    rows = []
    for line in out.strip().splitlines():
        h, an, at, s = line.split("\x1f", 3)
        rows.append({"commit": h, "author": an, "at": at, "message": s})
    return rows


def show_at(path: Path, commit_hash: str) -> str:
    if not HEX_RE.match(commit_hash or ""):
        raise MemoryError_("commit must be a hex hash from get_memory_history")
    rel = path.relative_to(config.MEMORY_DIR).as_posix()
    r = subprocess.run(["git", "-C", str(config.MEMORY_DIR), "show", f"{commit_hash}:{rel}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise MemoryError_(f"no such version: {commit_hash}")
    return r.stdout


# ---------------------------------------------------------------- audit
_audit_lock = threading.Lock()


def audit(agent: str, tool: str, target: str | None, ok: bool, detail: str = "", client: str | None = None) -> None:
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    rec = {"ts": now_iso(), "agent": agent, "client": client, "tool": tool, "target": target, "ok": ok,
           "detail": detail[:500]}
    with _audit_lock, open(config.STATE_DIR / "audit.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- secret guard
SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"), "API key (sk-...)"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "GitHub token"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "Google API key"),
    (re.compile(r"(?i)(?:\b(?:password|passwd|pwd|api[_-]?key|secret|token)|密码|口令|パスワード)\s*[:=：]\s*\S{6,}"), "credential assignment"),
    # "口令是 Abc-1234": no colon. The value must be 6+ ASCII characters with a digit, and not a date, a version or the
    # name of a hash or tool, so that notes *about* passwords still pass. A value of letters only is not caught.
    # The gaps are bounded: with \s* a long run of spaces took minutes to check.
    (re.compile(r"""(?ix)(?:密码|口令|パスワード) [^\s，。；：、,.;:不]{0,6}? \s{0,3}
                    (?:是|为|は|改成|改为|换成|设成|设为) 了? \s{0,3} [:：]? \s{0,3} ["'`“”‘’「『*]{0,4}
                    (?! (?: \d{4}[-/.]\d{1,2}[-/.]\d{1,2} | v?\d+(?:\.\d+)+ | sha-?\d+ | md5 | argon2(?:id|i|d)? | pbkdf2
                          | base64 | 1password | oauth[\d.]* ) [.,;)]* (?![!-~]) )
                    (?=[!-~]*\d) [!-~]{6,}"""), "password in a sentence"),
]


MAX_CONTENT_CHARS = 100_000


def check_no_secrets(text: str) -> None:
    if len(text or "") > MAX_CONTENT_CHARS:
        raise MemoryError_(f"content too large (> {MAX_CONTENT_CHARS} chars); split it into several files")
    for rx, label in SECRET_PATTERNS:
        if rx.search(text or ""):
            raise MemoryError_(f"refused: content looks like it contains a {label}. "
                               "Secrets/credentials must never be stored in memory.")

"""Paths and agent configuration.

Everything the server needs lives under two directories:
  DATA_DIR    (default ./data)   -> memory/ (git repo, source of truth) + state/ (sqlite index, audit log, lock)
  CONFIG_FILE (default ./config/agents.yaml) -> agent credentials + permissions
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DATA_DIR = Path(os.environ.get("MEMORY_DATA_DIR", "./data")).resolve()
MEMORY_DIR = DATA_DIR / "memory"
STATE_DIR = DATA_DIR / "state"
CONFIG_FILE = Path(os.environ.get("MEMORY_CONFIG", "./config/agents.yaml")).resolve()
MODEL_DIR = Path(os.environ["MEMORY_MODEL_DIR"]).resolve() if os.environ.get("MEMORY_MODEL_DIR") else None   # see meaning.py

# Default long-term-rule paths: agents may only *propose* changes here; a human approves.
DEFAULT_PROTECTED = ["MEMORY", "global/*"]


def set_paths(data_dir: Path, config_file: Path) -> None:
    """Used by tests / CLI to point at another data dir."""
    global DATA_DIR, MEMORY_DIR, STATE_DIR, CONFIG_FILE
    DATA_DIR = Path(data_dir).resolve()
    MEMORY_DIR = DATA_DIR / "memory"
    STATE_DIR = DATA_DIR / "state"
    CONFIG_FILE = Path(config_file).resolve()
    _cache.clear()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _match(patterns: list[str], memory_id: str) -> bool:
    return any(fnmatch.fnmatchcase(memory_id, p) for p in patterns)


@dataclass(frozen=True)
class Agent:
    name: str
    token_sha256: str
    read: tuple[str, ...] = ("*",)
    deny_read: tuple[str, ...] = ()
    write: tuple[str, ...] = ()
    propose: bool = True
    oauth: bool = False  # may be chosen on the OAuth consent page (web clients)

    def can_read(self, memory_id: str) -> bool:
        return _match(list(self.read), memory_id) and not _match(list(self.deny_read), memory_id)

    def can_write(self, memory_id: str) -> bool:
        return self.can_read(memory_id) and _match(list(self.write), memory_id)


@dataclass
class Settings:
    agents: dict[str, Agent] = field(default_factory=dict)
    protected: list[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED))
    oauth_redirect_hosts: list[str] = field(default_factory=list)

    def is_protected(self, memory_id: str) -> bool:
        return _match(self.protected, memory_id)

    def agent_for_token(self, token: str | None) -> Agent | None:
        if not token:
            return None
        h = hash_token(token)
        for agent in self.agents.values():
            if agent.token_sha256 and hmac.compare_digest(agent.token_sha256, h):
                return agent
        return None


_cache: dict[str, tuple[float, Settings]] = {}
_cache_lock = threading.Lock()


def load_settings() -> Settings:
    """Reload agents.yaml whenever it changes on disk (no restart needed to add an agent)."""
    with _cache_lock:
        try:
            mtime = CONFIG_FILE.stat().st_mtime
        except FileNotFoundError:
            return Settings()
        key = str(CONFIG_FILE)
        if key in _cache and _cache[key][0] == mtime:
            return _cache[key][1]
        raw = yaml.safe_load(CONFIG_FILE.read_text()) or {}
        agents = {}
        for name, a in (raw.get("agents") or {}).items():
            agents[name] = Agent(
                name=name,
                token_sha256=a.get("token_sha256") or "",
                read=tuple(a.get("read", ["*"])),
                deny_read=tuple(a.get("deny_read", [])),
                write=tuple(a.get("write", [])),
                propose=bool(a.get("propose", True)),
                oauth=bool(a.get("oauth", False)),
            )
        s = Settings(agents=agents, protected=raw.get("protected") or list(DEFAULT_PROTECTED),
                     oauth_redirect_hosts=list(raw.get("oauth_redirect_hosts") or []))
        _cache[key] = (mtime, s)
        return s


def save_raw(raw: dict) -> None:
    """Replace agents.yaml in one step, so that a request never reads a half-written file and sees no agents."""
    text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp = tempfile.mkstemp(dir=CONFIG_FILE.parent, prefix=".agents-")
    except PermissionError:  # only the file itself is writable
        CONFIG_FILE.write_text(text)
        return
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, CONFIG_FILE.stat().st_mode & 0o777 if CONFIG_FILE.exists() else 0o600)
    os.replace(tmp, CONFIG_FILE)

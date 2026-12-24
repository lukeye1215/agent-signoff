"""Paths and agent configuration (config/agents.yaml, hot-reloaded).

Roles (combinable):
  owner      everything, incl. final approval and policy overrides (the human; dashboard login)
  approver   may approve tasks in scope (optional, for delegated approval)
  manager    tasks in scope: view, create, edit, publish, assign/reassign, recover, cancel, review own-managed tasks
  worker     claim tasks in scope that are unassigned or assigned to it; execute; submit
  reviewer   review tasks where it is the designated reviewer_agent
  requester  create tasks; see/edit (before claim)/cancel (before claim) tasks it created

Scope: a task is in an agent's scope if its project matches `projects` globs OR its category matches
`categories` globs. Scope never widens what a role can do, it only limits where.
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

ROLES = {"owner", "approver", "manager", "worker", "reviewer", "requester"}

DATA_DIR = Path(os.environ.get("TASKOS_DATA_DIR", "./data")).resolve()
CONFIG_FILE = Path(os.environ.get("TASKOS_CONFIG", "./config/agents.yaml")).resolve()


def set_paths(data_dir, config_file) -> None:
    global DATA_DIR, CONFIG_FILE
    DATA_DIR, CONFIG_FILE = Path(data_dir).resolve(), Path(config_file).resolve()
    _cache.clear()


def db_path() -> Path:
    return DATA_DIR / "taskos.sqlite3"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _match(globs, value: str | None) -> bool:
    return value is not None and any(fnmatch.fnmatchcase(value, g) for g in globs)


@dataclass(frozen=True)
class Agent:
    name: str
    roles: frozenset = frozenset()
    projects: tuple = ()
    categories: tuple = ()
    token_sha256: str = ""
    oauth: bool = False
    description: str = ""

    def has(self, role: str) -> bool:
        return role in self.roles or "owner" in self.roles

    @property
    def is_owner(self) -> bool:
        return "owner" in self.roles

    def in_scope(self, project: str | None, category: str | None) -> bool:
        if self.is_owner:
            return True
        return _match(self.projects, project or "") or _match(self.categories, category or "")


@dataclass
class Settings:
    agents: dict = field(default_factory=dict)
    oauth_redirect_hosts: list = field(default_factory=list)

    def agent(self, name: str | None) -> Agent | None:
        return self.agents.get(name or "")

    def agent_for_token(self, token: str | None) -> Agent | None:
        if not token:
            return None
        h = hash_token(token)
        for a in self.agents.values():
            if a.token_sha256 and hmac.compare_digest(a.token_sha256, h):
                return a
        return None


_cache: dict = {}
_lock = threading.Lock()


def load_settings() -> Settings:
    with _lock:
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
            roles = frozenset(a.get("roles") or [])
            bad = roles - ROLES
            if bad:
                raise ValueError(f"agent {name}: unknown roles {sorted(bad)}")
            agents[name] = Agent(name=name, roles=roles, projects=tuple(a.get("projects") or []),
                                 categories=tuple(a.get("categories") or []),
                                 token_sha256=a.get("token_sha256") or "", oauth=bool(a.get("oauth", False)),
                                 description=a.get("description") or "")
        s = Settings(agents=agents, oauth_redirect_hosts=list(raw.get("oauth_redirect_hosts") or []))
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

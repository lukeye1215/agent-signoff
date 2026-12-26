"""Runner configuration (YAML). Secrets never live here: tokens come from the macOS Keychain or the environment."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class RepoConfig:
    path: Path                       # local clone (never modified directly; work happens in worktrees)
    base_branch: str = "main"
    test_cmd: list[str] | None = None  # runner runs this itself (sandboxed) after the agent
    test_timeout: int = 600
    protected_paths: list[str] = field(default_factory=list)  # e.g. ["tests/**"]: agent changes here -> blocked
    sandbox_read_paths: list[Path] = field(default_factory=list)  # extra toolchain dirs the sandboxed tests may read


@dataclass
class RunnerConfig:
    runner_id: str                   # Task OS agent name this runner authenticates as (worker role)
    taskos_url: str
    token_env: str = "TASKOS_RUNNER_TOKEN"
    # macOS: read the Task OS token from the login Keychain (service, account=runner_id) instead of the environment.
    # Recommended on a Mac: a process's initial environment can be read by every other process of the same user
    # (KERN_PROCARGS2, measured), including a sandboxed agent, so a token passed via env is exposed.
    token_keychain_service: str | None = None
    env: str = "mac"                 # free label; tasks tagged env.<x> only run where it matches
    capabilities: list[str] = field(default_factory=list)
    executors: list[str] = field(default_factory=lambda: ["dry-run"])
    default_executor: str | None = None   # used when a task has no agent:<x> tag; None = skip such tasks
    require_tag: str = "runner"      # tasks must opt in with this tag
    repos: dict[str, RepoConfig] = field(default_factory=dict)   # project -> repo
    state_dir: Path = Path("./state")
    poll_seconds: int = 60
    lease_seconds: int = 1800
    renew_seconds: int = 300
    task_timeout: int = 2700         # hard cap per execution; task max_runtime_seconds may lower it
    max_concurrency: int = 1         # v0.1: only 1 is supported
    dry_run_submit: bool = True
    claude_oauth_token_env: str | None = None   # env var holding a `claude setup-token` token
    claude_oauth_token_keychain: str | None = None  # macOS: Keychain service holding it (account claude-setup-token)
    # OS boundary around the Claude process itself: "seatbelt" (macOS sandbox-exec profile: no reads under /Users
    # except worktree/toolchain, no keychain/clipboard/AppleEvents/app launch/launchctl, no localhost, outbound only
    # tcp/443), "container" (you state that the runner itself runs in a disposable container; not checked), or
    # "none" (refused).
    claude_isolation: str = "seatbelt"
    codex_isolation: str = "none"    # none | container | host-read-accepted  (codex refused unless not "none")
    require_tests: bool = True       # real (non dry-run) submissions need a trusted runner-side test command
    allow_unsandboxed_tests: bool = False  # only for runners that themselves run in a disposable container
    claude_bin: str = "claude"
    codex_bin: str = "codex"
    claude_max_turns: int = 40
    claude_max_budget_usd: float | None = 5.0

    @property
    def token(self) -> str:
        if self.token_keychain_service:
            return keychain_secret(self.token_keychain_service, self.runner_id)
        t = os.environ.get(self.token_env)
        if not t:
            raise SystemExit(f"environment variable {self.token_env} is not set (Task OS token for {self.runner_id})")
        return t

    @property
    def stop_file(self) -> Path:
        return self.state_dir / "STOP"

    @property
    def stop_now_file(self) -> Path:
        return self.state_dir / "STOP_NOW"


def keychain_secret(service: str, account: str) -> str:
    """Read a generic password from the user's login Keychain (macOS). Never logged."""
    import subprocess
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not r.stdout.strip():
        raise SystemExit(f"Keychain item service={service!r} account={account!r} not found or not readable")
    return r.stdout.strip()


def load(path: str | Path) -> RunnerConfig:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    repos = {}
    for project, r in (raw.pop("repos", None) or {}).items():
        repos[project] = RepoConfig(path=Path(r["path"]).expanduser().resolve(), base_branch=r.get("base_branch", "main"),
                                    test_cmd=r.get("test_cmd"), test_timeout=int(r.get("test_timeout", 600)),
                                    protected_paths=list(r.get("protected_paths") or []),
                                    sandbox_read_paths=[Path(x).expanduser() for x in r.get("sandbox_read_paths") or []])
    cfg = RunnerConfig(repos=repos, **{k: v for k, v in raw.items() if k != "state_dir"})
    cfg.state_dir = Path(raw.get("state_dir", "./state")).expanduser().resolve()
    validate(cfg)
    return cfg


def validate(cfg: "RunnerConfig") -> None:
    from urllib.parse import urlparse
    if cfg.claude_isolation not in ("seatbelt", "container", "none"):
        raise SystemExit("claude_isolation must be seatbelt | container | none")
    if cfg.max_concurrency != 1:
        raise SystemExit("max_concurrency must be 1 in v0.1")
    u = urlparse(cfg.taskos_url)
    if u.scheme != "https" and u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("taskos_url must use https (bearer token) unless it is loopback")
    if not (60 <= cfg.lease_seconds <= 14400) or cfg.renew_seconds * 3 > cfg.lease_seconds:
        raise SystemExit("need 60 <= lease_seconds <= 14400 and renew_seconds <= lease_seconds/3")

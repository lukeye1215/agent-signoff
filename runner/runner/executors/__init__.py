"""Executor registry and the three v0.1 executors (least privilege by default)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from runner import sandbox
from runner.config import RunnerConfig
from runner.executors.base import (NOT_AVAILABLE, TOOL_DENIED, ExecContext, ExecResult, Executor, child_env,
                                   classify, fill_from_block, parse_result_block, run_process)


class DryRunExecutor(Executor):
    """Writes a plan file into the worktree. Runs no agent and no commands. Evidence says DRY RUN."""
    name = "dry-run"

    def run(self, ctx: ExecContext) -> ExecResult:
        t = ctx.task
        plan = [f"# DRY RUN plan for {t['id']}: {t['title']}", "", "No coding agent was executed.", "",
                "## Acceptance criteria"] + [f"- {c['id']}: {c['description']}" for c in t["acceptance_criteria"]]
        (ctx.workdir / "RUNNER_DRY_RUN.md").write_text("\n".join(plan) + "\n", encoding="utf-8")
        ctx.log_path.parent.mkdir(parents=True, exist_ok=True)
        ctx.log_path.write_text("dry-run: wrote RUNNER_DRY_RUN.md\n", encoding="utf-8")
        return ExecResult(ok=True, executor=self.name, summary="no implementation; plan file only",
                          criteria_evidence={c["id"]: "DRY RUN: not implemented or tested"
                                             for c in t["acceptance_criteria"]},
                          unfinished=["everything (dry run)"])


CLAUDE_KEYCHAIN_ACCOUNT = "claude-setup-token"


class ClaudeCodeExecutor(Executor):
    """`claude -p` headless, least privilege:
    - `--setting-sources ""` + `--strict-mcp-config`: no user/project/local settings (a repo's .claude/settings.json
      with bypassPermissions is ignored — tested), no MCP servers;
    - explicit `--permission-mode acceptEdits` + `--permission-prompts none`: never bypass, never wait for a click;
    - `--tools Read Edit Write Glob Grep Bash`: no web, no subagents; reads/edits outside the worktree are denied
      (no bare Read/Edit preapproval — tested with a canary);
    - Bash is pre-approved for exactly one command: the runner's sandboxed test script;
    - environment from an allowlist (+ CLAUDE_CODE_OAUTH_TOKEN if configured); never --bare (ignores OAuth);
    - preflight: refuses to run unless auth is a first-party subscription login (no API key / Bedrock / Vertex)."""
    name = "claude-code"
    _preflight_cache: dict = {}

    def __init__(self, cfg: RunnerConfig):
        self.cfg = cfg

    @property
    def os_sandboxed(self) -> bool:
        return self.cfg.claude_isolation == "seatbelt"

    def _oauth_token(self) -> dict:
        """`claude setup-token` token: from the Keychain (preferred on a Mac) or a named env var (container)."""
        if self.cfg.claude_oauth_token_keychain:
            from runner.config import keychain_secret
            return {"CLAUDE_CODE_OAUTH_TOKEN": keychain_secret(self.cfg.claude_oauth_token_keychain,
                                                                CLAUDE_KEYCHAIN_ACCOUNT)}
        return _rename(self.cfg.claude_oauth_token_env, "CLAUDE_CODE_OAUTH_TOKEN")

    def env(self, home: Path | None = None, tmp: Path | None = None) -> dict:
        if self.cfg.claude_oauth_token_env and self.cfg.claude_oauth_token_env == self.cfg.token_env:
            raise SystemExit("claude_oauth_token_env must not be the Task OS token variable")
        env = child_env((), self._oauth_token())
        env.pop(self.cfg.token_env, None)
        if self.os_sandboxed and home is not None:
            # private, empty HOME/config per execution: the user's ~/.claude (history, settings, MCP config) and
            # login are not visible; auth comes only from the setup-token. CLAUDE_CODE_TMPDIR: by default Claude Code
            # shares /tmp/claude-<uid> with your other sessions, which would expose their files to this agent.
            env.update(HOME=str(home), TMPDIR=str(tmp), CLAUDE_CODE_TMPDIR=str(tmp),
                       CLAUDE_CONFIG_DIR=str(home / ".claude"),
                       DISABLE_AUTOUPDATER="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        return env

    def _install_dir(self) -> Path | None:
        exe = shutil.which(self.cfg.claude_bin)
        return Path(os.path.realpath(exe)).parent.parent if exe else None

    def _sandbox_dirs(self, name: str) -> tuple[Path, Path, Path]:
        base = self.cfg.state_dir / "agent" / name
        home, tmp = base / "home", base / "tmp"
        for d in (base, home, tmp):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o700)
        return base, home, tmp

    def wrap(self, argv: list[str], workdir: Path, home: Path, tmp: Path, read_paths: list) -> list[str]:
        if not self.os_sandboxed:
            return argv
        exe = shutil.which(self.cfg.claude_bin)
        reads = [p for p in [self._install_dir(), *read_paths] if p]
        # the entry path is often a symlink (~/.nvm/.../bin/claude -> claude.exe): exec must read the link itself
        links = (os.path.abspath(exe),) if exe else ()
        # profile passed inline (-p): no profile file that the agent could modify
        return ["/usr/bin/sandbox-exec", "-p", sandbox.agent_profile(workdir, home, tmp, reads, links),
                *argv]

    def preflight(self) -> str | None:
        if self.cfg.claude_isolation == "none":
            return ("claude refused: claude_isolation is none (the agent process would have no OS boundary); "
                    "use seatbelt on macOS, or container")
        if self.os_sandboxed and not sandbox.available():
            return "claude refused: claude_isolation seatbelt needs macOS sandbox-exec"
        if not shutil.which(self.cfg.claude_bin):
            return "claude CLI not found"
        key = (self.cfg.claude_bin, self.cfg.claude_isolation)
        if key not in self._preflight_cache:
            try:
                if self.os_sandboxed:     # check auth exactly the way tasks will run: inside the sandbox
                    base, home, tmp = self._sandbox_dirs("preflight")
                    argv = self.wrap([self.cfg.claude_bin, "auth", "status"], base, home, tmp, [])
                    env = self.env(home, tmp)
                else:
                    base = None
                    argv, env = [self.cfg.claude_bin, "auth", "status"], self.env()
                r = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env,
                                   cwd=str(base) if self.os_sandboxed else None,
                                   stdin=subprocess.DEVNULL)
                st = json.loads(r.stdout)
            except SystemExit as e:
                self._preflight_cache[key] = f"claude token unavailable: {e}"
                return self._preflight_cache[key]
            except Exception as e:  # noqa: BLE001
                self._preflight_cache[key] = f"cannot read `claude auth status`: {type(e).__name__}"
                return self._preflight_cache[key]
            bad = None
            if not st.get("loggedIn"):
                bad = ("claude is not logged in for the runner" + (
                    " (sandboxed: needs a `claude setup-token` token, see README)"
                    if self.os_sandboxed else ""))
            elif st.get("apiProvider") != "firstParty":
                bad = f"claude API provider is {st.get('apiProvider')} (Bedrock/Vertex would be billed)"
            elif "api" in str(st.get("authMethod", "")).lower() or "key" in str(st.get("authMethod", "")).lower():
                bad = f"claude auth method is {st.get('authMethod')} (API billing); subscription login required"
            self._preflight_cache[key] = bad
        return self._preflight_cache[key]

    def run(self, ctx: ExecContext) -> ExecResult:
        err = self.preflight()
        if err:
            return ExecResult(ok=False, executor=self.name, error_class=NOT_AVAILABLE, error=err)
        tools_allowed = [f"Edit(//{ctx.workdir.resolve()}/**)"]
        if ctx.test_wrapper:
            tools_allowed.append(f"Bash({ctx.test_wrapper})")
        cmd = [self.cfg.claude_bin, "-p", ctx.prompt, "--output-format", "json", "--setting-sources", "",
               "--strict-mcp-config", "--permission-mode", "acceptEdits", "--permission-prompts", "none",
               "--tools", "Read", "Edit", "Write", "Glob", "Grep", *(["Bash"] if ctx.test_wrapper else []),
               "--allowedTools", *tools_allowed,
               "--disallowedTools", f"Edit(//{ctx.workdir.resolve()}/.git)", f"Edit(//{ctx.workdir.resolve()}/.git/**)",
               "--max-turns", str(self.cfg.claude_max_turns)]
        if self.cfg.claude_max_budget_usd:
            cmd += ["--max-budget-usd", str(self.cfg.claude_max_budget_usd)]
        assert not any("dangerously" in c or c == "bypassPermissions" or c == "--bare" for c in cmd)
        base, home, tmp = self._sandbox_dirs(ctx.workdir.name)
        try:
            argv = self.wrap(cmd, ctx.workdir, home, tmp, ctx.read_paths + ([ctx.test_wrapper] if ctx.test_wrapper
                                                                             else []))
            env = self.env(home, tmp)
            code, out, errtxt, secs, stop = run_process(
                argv, ctx, env, log_argv=len(argv) - len(cmd) + 1)
        finally:
            shutil.rmtree(base, ignore_errors=True)
        res = ExecResult(ok=False, executor=self.name, exit_code=code, duration_s=round(secs, 1))
        res.usage["isolation"] = self.cfg.claude_isolation
        if stop:
            res.error_class, res.error = stop, f"execution stopped: {stop}"
            return res
        try:
            data = json.loads(out)
        except ValueError:
            res.error_class, res.error = classify(errtxt + out), (errtxt or out)[-500:]
            return res
        res.usage.update({k: data.get(k) for k in ("num_turns", "duration_ms", "total_cost_usd") if k in data})
        res.usage["total_cost_usd_note"] = "client-side estimate; not billed on Pro/Max subscriptions"
        if data.get("usage"):
            res.usage["tokens"] = {k: v for k, v in data["usage"].items() if "token" in k and isinstance(v, int)}
        if data.get("is_error") or code != 0:
            res.error_class, res.error = classify(str(data.get("result")) + errtxt), str(data.get("result"))[-500:]
            return res
        denials = data.get("permission_denials") or []
        res.usage["permission_denials"] = len(denials)
        res.ok = True
        res = fill_from_block(res, parse_result_block(data.get("result") or ""))
        if not res.ok and denials:
            res.error_class = TOOL_DENIED
        return res


class CodexExecutor(Executor):
    """`codex exec`. Codex's own sandbox limits writes but NOT reads of host files, and it can't run inside an outer
    Seatbelt sandbox (tested). So on a plain host it is refused unless `codex_isolation` is "container" (the runner
    itself runs in a disposable container holding only the worktree + Codex login) or the operator explicitly
    accepted host reads with "host-read-accepted". Always: --ignore-user-config (no user MCP servers/plugins such as
    computer-use), --ignore-rules, no /tmp write roots, no network, allowlisted env, ChatGPT-login preflight."""
    name = "codex"

    def __init__(self, cfg: RunnerConfig):
        self.cfg = cfg

    def preflight(self) -> str | None:
        if self.cfg.codex_isolation not in ("container", "host-read-accepted"):
            return ("codex refused: no isolation for host-file reads on this machine (set codex_isolation: container "
                    "when the runner runs inside a disposable container)")
        if not shutil.which(self.cfg.codex_bin):
            return "codex CLI not found"
        r = subprocess.run([self.cfg.codex_bin, "login", "status"], capture_output=True, text=True, timeout=30,
                           env=child_env(("CODEX_HOME",)))
        status = (r.stdout + r.stderr).lower()
        if "chatgpt" not in status:
            return "codex is not logged in with a ChatGPT plan (API-key login would be billed)"
        return None

    def run(self, ctx: ExecContext) -> ExecResult:
        err = self.preflight()
        if err:
            return ExecResult(ok=False, executor=self.name, error_class=NOT_AVAILABLE, error=err)
        cmd = [self.cfg.codex_bin, "exec", "--ignore-user-config", "--ignore-rules", "--sandbox", "workspace-write",
               "-c", "sandbox_workspace_write.network_access=false",
               "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
               "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
               "--ephemeral", "--json", "--skip-git-repo-check", "-C", str(ctx.workdir), ctx.prompt]
        env = child_env(("CODEX_HOME",))
        env.pop(self.cfg.token_env, None)
        code, out, errtxt, secs, stop = run_process(cmd, ctx, env)
        res = ExecResult(ok=False, executor=self.name, exit_code=code, duration_s=round(secs, 1))
        if stop:
            res.error_class, res.error = stop, f"execution stopped: {stop}"
            return res
        final, usage, errors = "", None, []
        for line in out.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            item = e.get("item") or {}
            if e.get("type") == "item.completed" and item.get("type") == "agent_message":
                final = item.get("text") or final
            if e.get("type") == "turn.completed":
                usage = e.get("usage")
            if e.get("type") in ("error", "turn.failed"):
                errors.append(json.dumps(e)[:300])
        if usage:
            res.usage["tokens"] = usage
        if code != 0 or errors:
            res.error_class, res.error = classify(errtxt + " ".join(errors)), (" ".join(errors) or errtxt)[-500:]
            return res
        res.ok = True
        return fill_from_block(res, parse_result_block(final))


def _rename(src_env: str | None, dst: str) -> dict:
    if src_env and os.environ.get(src_env):
        return {dst: os.environ[src_env]}
    return {}


def make(name: str, cfg: RunnerConfig) -> Executor:
    if name == "dry-run":
        return DryRunExecutor()
    if name == "claude-code":
        return ClaudeCodeExecutor(cfg)
    if name == "codex":
        return CodexExecutor(cfg)
    raise ValueError(f"unknown executor {name}")

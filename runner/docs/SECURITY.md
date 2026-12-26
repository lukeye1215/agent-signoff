# Runner security notes

These are my own notes plus two AI reviews, not an external audit.

## What the tests check

`tests/test_agent_sandbox.py` runs a fake `claude` that behaves like an agent following hostile instructions. It uses the same
sandbox profile as the real one.

| The agent tries to | Result |
|---|---|
| read or list files in your home folder (SSH, shell, browser, Keychain files) | denied |
| read temporary files of your other Claude Code sessions | denied |
| use the Keychain, clipboard or AppleScript, or start a background job | denied |
| write to your home folder, signal the runner, or reach a service on localhost | denied |
| find the runner's Task OS token in its own environment | not there |
| **read the environment variables of your other programs** | **possible** |

Other tests cover the code the agent writes: when the runner tests it, it has no network, no home folder and no tokens, and
cannot change the git data. They also cover changed or renamed protected files, secrets in text and binary files, cancelling
during the run and during the tests, a lost lease, a lost reply, and two runners racing for one task.

## Known gaps

- **Environment variables of other programs.** macOS lets a process read the start-up environment of other processes of the
  same user, and the sandbox has no rule against it. So:
  - keep the runner's token in the Keychain, not in `TASKOS_RUNNER_TOKEN`;
  - do not use the runner on an account where programs hold valuable secrets in their environment.

  Running the agent as a separate macOS user closes this. I tried that privately, but it needs `sudo` rules and is not included.
- **Outgoing HTTPS.** An agent could send out what it can read: the worktree, the task text and its own Claude token.
- **System files.** Places outside the home folder, such as `/etc` and `/opt/homebrew`, stay readable.
- **Processes that start their own session** can outlive the clean-up.
- **`container` settings are not checked.** `claude_isolation: container`, `codex_isolation: container` and
  `allow_unsandboxed_tests` trust you. `codex_isolation: host-read-accepted` lets Codex read your files.
- **The secret scan uses patterns.** It misses unknown formats and anything inside an archive.
- **The ownership check before submit is made by the runner.** The server checks the version, but has no separate claim token.
- **A lost reply to a claim** leaves the task claimed until its lease expires. It then becomes `stalled`, and a manager decides.
- **Logs hold raw agent output.** They stay in `state/logs`, readable only by you. Text sent to Task OS is filtered for secrets.

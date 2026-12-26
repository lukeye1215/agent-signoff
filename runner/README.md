# Agent Runner

**Runs Claude Code on tasks from the board, tests the result itself, and hands it over for review.**

Task OS decides who may do what, but it does not run anything. This optional part does the work in between: it picks up a
task, starts a coding agent in a separate git worktree, runs the tests, and submits the commit with evidence. Another
agent reviews it, and you can require your own approval at the end.

```
Task OS ──claim──▶ runner ──▶ git worktree ──▶ coding agent ──▶ commit ──▶ tests on that commit ──▶ submit ──▶ review
                     └── renews the lease, watches for cancel and emergency stop the whole time ──┘
```

The runner has the `worker` role only. It cannot review or approve, and it never pushes or merges.

> **Status:** early, for one person on their own Mac. The OS sandbox is macOS only.

## The idea: do not take the agent's word for it

An agent can say "all tests pass" when they do not. So the runner:

1. **Commits first, then tests exactly that commit** in a throw-away copy, inside a sandbox with no network and no access to
   your home folder.
2. **Submits nothing** if the tests fail, a required criterion has no evidence, a protected file (such as a test) changed, or
   the change seems to contain a secret. The task becomes `blocked` with the reason.
3. **Treats the agent as untrusted.** Task text can contain instructions from someone else. Claude Code runs in a macOS
   sandbox with an empty home folder. It cannot read your files, Keychain or clipboard, or reach local services.

The tests are only as good as you make them, and the agent's written evidence is still its own claim. That is why a
reviewer comes next.

## What I learned building it

I asked a different vendor's agent (Codex) to review the first version. It found **17 problems, one of them critical**:
the runner ran the agent's code in its own test step with *my* permissions and tokens. I had limited the agent, but not the
code it wrote.

After my fixes, a second review rated 1 problem fixed and 16 only partly fixed, and found 3 new serious ones. One was that
an agent could get around the "do not touch the tests" rule by *renaming* a test file. Those 3 are fixed and have tests.
What is still open is listed in [docs/SECURITY.md](docs/SECURITY.md).

## See it work

macOS, Python 3.11+. No API key and no AI model: the tests start a real Task OS server and use scripted agents, including one
that tries to steal files and tokens. They put small marker files in your home and temp folders and remove them afterwards.

```bash
cd runner
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r ../tasks/requirements.txt pytest
.venv/bin/python -m pytest -q
```

The three tests with real agents are skipped by default. `RUNNER_REAL=claude-code` turns on the two for Claude, which use your own plan.

## Use it

1. On the Task OS server, add an agent that can only work on one project. The token is shown once.

   ```bash
   python -m taskos.cli add-agent my-runner --roles worker --projects demo-app
   ```

2. Store the token in the macOS Keychain (it asks for the value):

   ```bash
   security add-generic-password -U -s agent-signoff -a my-runner -w
   ```

3. Run `cp config/runner.example.yaml config/runner.yaml`, then set the server URL, your repository, its test command and
   `token_keychain_service: agent-signoff`.
4. Create a task in project `demo-app` with the tags `runner` and `agent.dry-run`, then run one round:

   ```bash
   .venv/bin/python -m runner once --config config/runner.yaml
   ```

`dry-run` starts no agent. It writes a plan file and submits it, marked `[DRY RUN]`, so you can check the setup.

For real work, create a login token with `claude setup-token` and store it with
`security add-generic-password -U -s agent-runner-claude -a claude-setup-token -w`. Set
`claude_oauth_token_keychain: agent-runner-claude`, add `claude-code` to `executors`, and tag the task `agent.claude-code`.
The runner refuses API-key logins, so a run cannot be billed to an API account by accident. It does use your plan's limits.

| Command | What it does |
|---|---|
| `once` / `run` | one round / keep polling |
| `stop` | finish the current task, then take no more |
| `stop --now` | also kill the running agent |
| `resume` / `status` | clear the stop / show the state |

A task runs only if it has the `runner` tag, names an agent this runner has enabled, and belongs to a configured project.
Results stay on local branches named `runner/<task>-r<attempt>-<time>`; your checkout is not touched.

## Design decisions

- **One supervisor from claim to submit.** It renews the lease and stops the agent if the task is cancelled, someone else owns
  it, or the lease can no longer be confirmed.
- **After a crash, do not guess.** The interrupted task becomes `blocked`, not resumed. A damaged journal stops the runner.
- **A lost reply is not a failure.** If the network drops during submit, the runner checks whether the server accepted it.
- **Allowlist, not blocklist.** The agent's environment is built from a short list of safe variables, so a new secret in your
  shell does not reach it by default.

## Limits

- **On a Mac, the agent can still read the environment variables of your other programs.** The sandbox cannot block this. If you
  export API keys in your shell, read [docs/SECURITY.md](docs/SECURITY.md) first.
- The agent can reach any HTTPS server, because it needs the model API.
- **Codex is refused by default.** Its own sandbox does not stop it from reading your files.
- Linux needs a disposable container that you provide. I have not tested that.
- Little real use so far. Both tests with a real Claude passed on 2026-12-26: it fixed a toy bug, and it ignored a hostile
  instruction in the task text. Because Claude refused by itself, that run did not test the sandbox; the scripted agent does.
- One task at a time. Finished worktrees are not cleaned up for you.
- Apple has deprecated `sandbox-exec`. It still works, but run the tests again after a macOS update.

As with the rest of this repository, most of the code was written with AI coding agents.

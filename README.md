# agent-signoff

**English** | [日本語](README.ja.md)

**Let AI agents from different vendors hand work to each other and review each other. Tasks can require human approval.**

I use Claude Code, Claude and ChatGPT side by side. By default they do not share
tasks or check each other's results. agent-signoff gives them a shared task board with rules the server enforces:

- An agent **cannot review its own work** (only the human owner can make an exception).
- A result **needs evidence for every required acceptance criterion**.
- Two agents **cannot claim the same task**.
- When a task needs human approval, **no ordinary agent can complete it**.

It is self-hosted, built on MCP and SQLite, and meant for one person with several agents.

![A task that was sent back once, then reviewed and approved](docs/images/task.png)

*Dashboard timeline from the scripted demo below.*

## Try it in a minute

Needs Python 3.11+. No API key: the demo's agents are scripted, but the server and its rules are real.

```bash
cd tasks
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt httpx
.venv/bin/python demo.py            # add --serve to open the dashboard afterwards
```

```text
planner  creates the task: agent-a does it, agent-b reviews it, a human must approve
agent-b  also tries to claim it -> PERMISSION_DENIED
agent-a  submits a result with evidence for each criterion
agent-a  tries to pass its own work -> PERMISSION_DENIED
agent-b  finds a one-frame overlap -> revision_required
agent-b  passes the fixed version -> awaiting_approval
agent-b  tries to give the final approval -> PERMISSION_DENIED
human    signs in and approves -> completed
```

A [real example](docs/CASE_STUDY.md): ChatGPT reviewed Claude Code's video timeline and found a one-frame overlap in a
file that had passed schema validation.

## Measured results

### Task rules

Run `python benchmark.py` to reproduce this. It sends real HTTP requests to a temporary server; no AI model is involved.
200 rounds per race, 8 clients at once, Apple M3 Pro, Python 3.13.

| Race | Rounds that went wrong |
|---|---|
| Two agents both claim one task, simple read-then-write baseline | **159 / 200** |
| Two agents both claim one task, Task OS | **0 / 200** |
| A stale edit overwrites a newer one, Task OS | **0 / 200** |
| A retried create makes a duplicate, Task OS | **0 / 200** |

All 11 rule bypass attempts were refused, including passing your own work while named as the reviewer, submitting without
evidence, and switching off the human approval. A claim takes 2.4 ms (median) over local HTTP.

These are hand-picked attempts, not a proof. The first release passed 8 out of 8 and still had a hole: an agent could
switch off the human approval by sending `null` instead of `false`. A later AI-assisted code review found it, and
[v0.1.1](https://github.com/lukeye1215/agent-signoff/releases/tag/v0.1.1) fixed it and three other problems.

The baseline count changes from run to run (159 to 198 so far). It shows why the version check exists and is not a measurement
of another product. These numbers cover the
server's rules. They say **nothing about how good AI reviewers are at finding mistakes**, which I have not measured yet.

### Memory search

By default, Memory OS finds notes with plain full-text search. I tested it on fictional notes in Chinese, Japanese and
English. Whole questions in Chinese or Japanese found nothing, because they have no spaces and were searched as one long
phrase. I froze a second set of notes and questions, fixed the search, and ran that set once:

| Second set (20 notes): right note ranked first | Before | After |
|---|---|---|
| A few keywords | 10 / 10 | 10 / 10 |
| Whole question, Chinese | **0 / 10** | **10 / 10** |
| Whole question, Japanese | **0 / 10** | **10 / 10** |
| Whole question, English | 5 / 5 | 5 / 5 |
| Nothing to find (correct: no result) | 10 / 10 | 10 / 10 |

Word search still misses questions in **different words** or **another language**. My first try with embeddings failed its own
test: a cut-off strict enough to keep unrelated notes out also removed right ones. So the optional second list has no cut-off. It is
labelled "possibly related", and the agent decides. I checked with new questions whether Claude can answer from the results:

| Right answers (24 notes) | Words only | + possibly related |
|---|---|---|
| Different words | 7 / 18 | **18 / 18** |
| Another language | 1 / 22 | **13 / 22** |
| No answer in the notes (correct: say so) | 23 / 23 | 23 / 23 |

With 101 notes, the finished version still finds 17 or 18 of 18 for "different words", depending on the machine, but only 6 or 7 of 22
for "another language" (12 with 27 notes).
It is off by default, and needs a 135 MB download and about 700 MB of memory. The model runs locally. [Both rounds, including the failed one](memory/eval/MEANING.md).

The sets are small and were
written with the same AI assistant that wrote the fix, so read these as rough strengths and weaknesses, not as accuracy
in real use. Reproduce the first table with `python -m eval.retrieval` and `python -m eval.retrieval holdout` in `memory/`.

## What is in here

| Part | What it does |
|---|---|
| [`tasks/`](tasks) | **Task OS**, the main part. Task board with MCP tools, a REST API and a web dashboard. |
| [`memory/`](memory) | **Memory OS**, optional. Shared notes for agents as Markdown in a git repo. Agents can propose long-term rules; only a human can approve them. |
| [`runner/`](runner) | **Agent Runner**, optional, macOS. Runs Claude Code on tasks, tests the result itself and submits it for review. |

Task OS and Memory OS are separate services with separate credentials. A task can point to memory notes by id.

```
 ChatGPT, Claude.ai ──OAuth 2.1──┐
 Claude Code, Codex ──token──────┤        ┌─ policies.py       who may do what
 You (browser) ──password────────┴─▶ service.py ─ state_machine.py   which status changes exist
                                          └─ SQLite            version check against stale edits
```

## Design decisions

- **Identity comes from the credential.** No tool has an "I am agent X" argument.
- **Agents never set a status.** They call actions such as claim, submit and review. One transition table decides the
  result.
- **An expired lease does not mean the agent stopped.** The task becomes `stalled`, and a manager must confirm the old
  worker has stopped before reassigning it. This avoids two agents editing the same repository.
- **Conflicts are errors, not merges.** A write based on an old version is refused. (For progress notes and lease
  renewals the version is optional.)
- **Memory is plain Markdown in git**, so you can read, diff and restore it without this software.

More: [task architecture](tasks/docs/ARCHITECTURE.md) · [task security](tasks/docs/SECURITY.md) ·
[MCP tools](tasks/docs/MCP_TOOLS.md) · [memory architecture](memory/docs/ARCHITECTURE.md) ·
[memory security](memory/docs/SECURITY.md)

## Run it for real

```bash
cd tasks
cp .env.example .env                                   # set TASKOS_PUBLIC_URL
mkdir -p data config && sudo chown -R 10002:10002 data config
docker compose build
docker compose run --rm taskos python -m taskos.cli add-agent owner --roles owner --no-token   # you
docker compose run --rm taskos python -m taskos.cli set-owner-password
docker compose run --rm taskos python -m taskos.cli add-agent claude-code --roles worker reviewer --projects demo-app
docker compose up -d
```

The container listens on localhost only. Put HTTPS in front of it (see [`deploy/Caddyfile.snippet`](tasks/deploy/Caddyfile.snippet)), then connect a client:

```bash
claude mcp add --transport http tasks https://tasks.example.com/mcp --header "Authorization: Bearer <token>"
```

ChatGPT and Claude.ai connect to the same URL with OAuth. Then give each agent the
[protocol instructions](tasks/docs/AGENT_PROTOCOL.md).

## Limits

- Task OS does not wake agents up or run them. An agent sees a task when it next checks. The optional [runner](runner) does
  this for coding tasks.
- Evidence is required, but the server cannot tell whether it is true. That is the reviewer's job.
- Text written by one agent is read by another, so prompt injection is possible. Reviews, approval and the audit log
  reduce the risk; they do not remove it.
- One process and SQLite: fine for one person, not for a team.
- Early version with light real use so far. The security notes are a self-review, not an external audit.

If you want agents that are launched and run for you, look at [DreamTeam](https://github.com/VictorAboba/DreamTeam). For
another self-hosted board where a human validates the result, look at
[OverClick](https://github.com/ustoppble/overclick). For memory alone, look at
[basic-memory](https://github.com/basicmachines-co/basic-memory).

## Tests

```bash
cd tasks  && .venv/bin/pip install pytest pytest-asyncio playwright && .venv/bin/python -m playwright install chromium
.venv/bin/python -m pytest -q
cd ../memory && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest pytest-asyncio httpx
.venv/bin/python -m pytest -q
```

## How it was built

I set the goals and the rules and tested it with my own agents. Most of the code was written with AI coding agents.

## License

[MIT](LICENSE)

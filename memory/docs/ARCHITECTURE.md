# Architecture

## 1. Shape

```
 AI clients (each has its own token)                 server
 ┌────────────┐                       ┌──────────────────────────────────────────────┐
 │ Claude Code│─┐  HTTPS              │ Caddy (TLS)  →  127.0.0.1:8780               │
 │ Codex CLI  │─┼─ Streamable HTTP ──▶│ ┌──────────── memory container       ──────┐ │
 │ ChatGPT    │─┤  /mcp               │ │ AuthMiddleware (token → agent, 401)      │ │
 │ Claude.ai  │─┘                     │ │ server.py   8 MCP tools (thin)           │ │
 └────────────┘                       │ │ service.py  rules: perms, lock, routing, │ │
                                      │ │             proposals, wrap-up           │ │
 human (you) ── ssh ── app.cli ──────▶│ │ files.py    ids, front matter, git,      │ │
   approve / reject / rollback        │ │             flock, audit, secret guard   │ │
                                      │ │ search.py   SQLite FTS5 (derived cache)  │ │
                                      │ └──────────────────────────────────────────┘ │
                                      │ data/memory/  ← git repo, SOURCE OF TRUTH    │
                                      │ data/state/   ← index.sqlite3, audit.jsonl   │
                                      │ config/agents.yaml ← token hashes + perms    │
                                      └──────────────────────────────────────────────┘
```

Design choices, each for "simple, stable, transparent":

| Decision | Why |
|---|---|
| Markdown files are the truth; SQLite is a cache | You can read/edit/grep/back up memory with any tool. `python -m app.cli reindex` rebuilds the index from files at any time (it also rebuilds on every start). |
| Editing by hand is fine | On the next write to that note, or at the next start, a manual edit is committed as a new version by `human`. An agent that had read the older text gets a conflict. A file that cannot be parsed is skipped and shown as `unreadable`. |
| git for every change | History, blame, diff, rollback for free. Agents never rewrite history; rollback = a new commit. |
| One process, one write lock (thread lock + `flock`) | Plenty for one person's traffic; no lost updates even if two containers share the volume. |
| Optimistic lock via `version` in front matter | Agents can't silently overwrite each other; conflicts are explicit and carry who/when. |
| Approval via CLI, not via MCP | A compromised or confused agent cannot approve its own rule change. |
| No vector DB / graph | FTS5 + routing table + keywords is explainable. The optional search by meaning compares all paragraphs directly, which is fast enough at personal scale. |

## 2. Directory layout

```
data/memory/                      (git repo)
├── MEMORY.md                     routing index (protected)
├── global/                       long-term facts & rules about you (protected)
│   ├── rules.md                  how AI should work with you        — load: always
│   └── profile.md                who you are                          — load: auto
├── domains/<domain>.md           domain knowledge (python, cooking …)
├── projects/<project>.md         current state on top, "## Progress log" appended below
├── events/YYYY/MM/<date-time>-<agent>-<rand>.md   one per wrap_up_session (append-only)
└── _proposals/{pending,approved,rejected}/p-*.md  approval queue (not readable via MCP tools)
data/state/
├── index.sqlite3                 FTS5 index (rebuildable)
├── meaning.sqlite3               optional: paragraphs and vectors (rebuildable)
├── audit.jsonl                   every tool call: ts, agent, tool, target, ok, detail
└── write.lock
```

**Memory id** = path without `.md`, e.g. `projects/demo-app`. Allowed: `MEMORY` or
`(global|domains|projects|events)/` + 1–4 segments of `[a-z0-9][a-z0-9_.-]*`. Everything else
(`..`, absolute paths, `_proposals/…`, uppercase, NUL) is rejected before touching the filesystem,
and the resolved path is checked to stay inside the memory root.

## 3. Memory file format

```markdown
---
id: projects/demo-app
title: Demo app
scope: project            # global | domain | project | event | index
domain: python
status: active            # active | archived  (no delete)
version: 7                # +1 on every write and manual edit; used for optimistic locking
created_at: '2026-11-20T10:00:00+09:00'
updated_at: '2026-12-03T19:40:00+09:00'
source: wrap_up:claude-code   # mcp:<agent> | wrap_up:<agent> | proposal:<id> by <agent> | rollback:<commit> | manual edit | seed
author_agent: claude-code     # last writer (git log has all of them)
keywords: [demo, app]  # routing hints for get_context
summary: Phase 1 done
---

# demo-app
Current state …

## Progress log
### 2026-12-03 19:40 · claude-code  ([[events/2026/12/…]])
…
```

Metadata lives per file (not per bullet). Per-entry provenance comes from git and the event files.

## 4. Routing (`get_context`)

1. `MEMORY.md` routing table `| memory | load | keywords | summary |`: `always` rows are loaded every time; keyword hits score +3 each.
2. Every `domains/*` and `projects/*` file self-describes via front-matter `keywords` (+3 each) and its slug (+4), so a new project routes without editing the protected index. An explicit `project=` argument scores +50.
3. FTS5 search on the task text adds a small bonus (and can surface events).
4. Pack in order (always-load first, then score) until `token_budget` is used. A file that doesn't fit is shortened: it keeps its start (current state, up to a third) and its end (newest entries), and the middle is cut. With 300 tokens or less left, it is listed in `skipped_over_budget` instead.
5. The response also contains the compact routing index so the agent knows what else exists.
6. Optional: `possibly_related` lists up to 3 further notes that are close in meaning. They are shown with a snippet, not loaded.

**Search by meaning (`app/meaning.py`, off by default).** Set `MEMORY_MODEL_DIR` to a directory made by `scripts/get-model.sh`, or
use `docker-compose.meaning.yml`. Notes are split into paragraphs; their vectors live in `state/meaning.sqlite3`, a cache like the FTS
index. Permissions are applied before notes are compared. Saving a note does not run the model: missing vectors are computed in the
background after a start, and by the next search. If the model cannot be used, an error is logged and word search goes on; restart
after fixing it. Everything runs on the server, no text leaves it. The usage reports that onnxruntime sends to Microsoft by default are switched off. Why there is no cut-off: [`eval/MEANING.md`](../eval/MEANING.md).

Token estimate: 1 token per CJK character, 1 per 4 other characters — deliberately rough and conservative.

## 5. MCP tool schemas

| Tool | Arguments | Returns |
|---|---|---|
| `get_context` | `task: str`, `token_budget: int = 4000 (500–50000)`, `project: str?` | `{loaded:[{id,version,why,truncated,content}], skipped_over_budget, index, tokens_used}` |
| `list_memory` | `scope?: index\|global\|domain\|project\|event`, `domain?`, `status?: active\|archived = active` | `[{id,title,scope,domain,status,version,updated_at,author_agent,summary}]` |
| `read_memory` | `memory_id`, `at_commit?: hex` | `{id, version, meta, content}` |
| `search_memory` | `query`, `limit = 10`, `scope?` | `[{…meta, score, snippet}]`; with search by meaning, up to 3 more with `possibly_related` instead of `score` |
| `update_memory` | `memory_id`, `content`, `expected_version?: int` (0 = create), `mode: replace\|append = append`, `title? summary? keywords? domain? status?` | `{id, version, commit, created}` or error `CONFLICT: … at version N (last by X at T)` |
| `propose_memory` | `memory_id`, `content`, `reason`, `mode = append` | `{proposal_id, status: pending, base_version}` |
| `wrap_up_session` | `summary`, `project?`, `progress?`, `decisions?: [str]`, `next_actions?: [str]`, `rule_proposals?: [{target, content, reason, mode}]`, `title?` | `{event, project, proposals, errors}` |
| `get_memory_history` | `memory_id`, `limit = 20` | `{id, history:[{commit, author, at, message}]}` |

Locking rules: `replace` on an existing file **requires** `expected_version`; `append` may omit it
(the server appends under the lock, so nothing is lost). If `expected_version` is given it is always checked.

## 6. Authentication & permission model

Authentication: `app/oauth.py`. A Bearer token is either a static agent token (sha256 in `agents.yaml`) or an
OAuth access token (hashed in `state/oauth.sqlite3`, bound to the agent profile the owner chose on the consent
page). Either way the request resolves to exactly one agent, and everything below applies to it.

`config/agents.yaml` (hot-reloaded; tokens stored only as SHA-256):

```yaml
protected: [MEMORY, "global/*"]     # nobody writes directly; propose → human approves
agents:
  claude-code: {token_sha256: …, read: ["*"], write: ["domains/*", "projects/*", "events/*"], propose: true}
  codex:       {token_sha256: …, read: ["*"], write: ["projects/*", "events/*"]}
  chatgpt:     {token_sha256: …, read: ["*"], deny_read: ["global/profile"], write: [], propose: false}
```

Check order for writes: valid id → not protected → `write` glob matches → `read` allows (and not in `deny_read`)
→ secret scan → lock → version check. Reads filter `list_memory`, `search_memory` and `get_context`
results too, so a denied file never leaks via search snippets.

Human-only (CLI, needs shell access to the server): approve/reject proposals, rollback, add/rotate agents, read audit log.

## 7. Safety rules in code

- **No delete**: there is no delete tool; empty content is refused; `status: archived` hides a file from default listing; git keeps everything.
- **Secret guard**: writes and proposals containing private keys, `sk-…`, `AKIA…`, `ghp_…`, `xox?-…`, `AIza…`, `password/api_key/token/密码 = …`, or a password in a Chinese or Japanese sentence (`口令是 …`, 6+ ASCII characters with a digit) are refused. It is a tripwire, not DLP — company confidential material is a policy rule in `global/rules`.
- **Audit**: every tool call by an identified agent (success and failure) → `data/state/audit.jsonl`.
- **Errors**: expected errors are returned verbatim to the agent; unexpected ones are logged and returned as "internal error" (no stack traces to clients).

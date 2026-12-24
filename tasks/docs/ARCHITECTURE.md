# Architecture

## Principles
- **One business layer.** `taskos/service.py` is the only code that changes tasks. MCP (`mcp_tools.py`) and REST (`api.py`) only authenticate, call it, and audit.
- **SQLite is the single source of truth** (`data/taskos.sqlite3`, WAL). Schema is versioned with migrations in `taskos/migrations/`, applied at start.
- **No status writes from clients.** Agents call *actions* (claim, submit, review…); `state_machine.py` maps (action, current status) → next status. `update_task` has no status field at all.
- **Identity from credentials only.** No tool takes an "I am X" parameter.
- **Independent from Memory OS**: own process, port, DB, OAuth issuer, owner password, uid (10002 vs 10001). It stores only Memory OS ids (`memory_refs`), never Memory OS credentials.

## Modules
| Module | Responsibility |
|---|---|
| `models.py` | Pydantic input shapes (strict, `extra="forbid"`), length/format limits, Memory OS id pattern |
| `database.py` | connections, `BEGIN IMMEDIATE` write transactions, migrations, UTC helpers |
| `repository.py` | SQL only: task CRUD with compare-and-swap, events, audit, queries |
| `state_machine.py` | the transition table |
| `policies.py` | who may do what (pure functions over agent + task) |
| `service.py` | orchestration: sweep leases → load → policy → version → validate → transition → CAS → event; `run()` audits every call |
| `auth.py` | static tokens, OAuth 2.1 AS (same design as Memory OS), owner password, dashboard sessions |
| `mcp_tools.py` / `api.py` | transports |
| `app.py` | ASGI assembly + security headers |
| `web/` | dashboard (vanilla JS, no build, strict CSP) |

## Data model (table `tasks`)
Task fields plus `stalled_from`, `allow_self_review`, `last_review` (JSON), `result` (JSON: implementation, commits, PRs, test_report, unfinished), `cancel_reason`. JSON columns are validated by Pydantic on the way in. Times are UTC ISO strings; the dashboard shows the browser's time zone.

Other tables: `task_events` (domain history, append-only), `audit_log` (every call by an identified agent, incl. denials; requests with an invalid token are refused earlier and are not listed), `sessions` (hashed dashboard sessions), `schema_migrations`. OAuth state is in `data/state/oauth.sqlite3`.

## State machine
```
draft ─publish→ pending ─claim→ claimed ─start→ running ─submit→ review
                   ▲                 │  ╲block      │ ╲block/fail      │
                   │                 ▼   ▼          ▼  ▼               ├─pass→ completed
          reassign │            stalled  blocked ─start→ running       ├─pass(+approval)→ awaiting_approval ─approve→ completed
                   │   (lease/runtime expired; executor renew → resume) │                    └─reject→ revision_required
                   └──── revision_required ◄─request_revision───────────┤ (retry_count > max_retries → blocked)
                                                                        └─fail→ failed ─reassign→ pending
cancel: from any non-terminal status → cancelled (status only; no process is stopped)
```
Exact table: `taskos/state_machine.py`.

## Concurrency & reliability
- Every write: `BEGIN IMMEDIATE` (SQLite serialises writers) + `UPDATE … WHERE id=? AND version=?` (CAS). The version is also checked early for a clear `VERSION_CONFLICT`.
- **Atomic claim**: status, reservation, dependencies and version are checked inside the same transaction. Tested with 2 and 8 concurrent claimers: exactly one wins.
- **Idempotent create**: unique index `(created_by, idempotency_key)`. The same payload returns the existing task (`idempotent_replay: true`); a payload that differs in any field returns `IDEMPOTENCY_CONFLICT`.
- **Leases**: `claim` sets `lease_expires_at` (60 s–4 h, default 30 min). Before every operation, `sweep()` marks expired leases, or running tasks over `max_runtime_seconds`, as **stalled**. It never assumes the executor stopped:
  - the original executor's `renew_lease` resumes the task. After `max_runtime_seconds` this also starts a new run of that length, so the limit makes a long-running executor check in; it is not a hard stop. `started_at` is the start of the current run;
  - a manager or owner can hand it to someone else only with `confirm_previous_executor_stopped=true`;
  - nobody else can claim a stalled task. This prevents two executors working on the same repo.
- **Bounded retries**: `request_revision` increments `retry_count`. Above `max_retries` the task becomes `blocked`; only the owner can raise the limit (Edit task in the dashboard) so that work continues.
- **Restart safety**: all state is in SQLite on a volume. Tested by restarting the process and the container.

## Memory OS integration (v0.1)
- `memory_refs`: validated Memory OS ids. The agent reads them with its own Memory OS credentials.
- After a task is accepted, the agent decides what is worth keeping long-term and follows the Memory OS protocol (read → update(expected_version) → read). Task OS never writes to Memory OS.

## Future Agent Runner (not implemented)
The REST API plus static tokens are the intended interface. A runner would poll `/api/me/tasks`, then claim with a lease, renew it, run in a git worktree, submit evidence, and honour `cancelled`. The data model already carries `max_runtime_seconds`, `budget`, `lease_expires_at` and `stalled` for this. There is deliberately **no** endpoint that executes commands.

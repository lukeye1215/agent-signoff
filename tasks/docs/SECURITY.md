# Security

## Authentication
| Who | How | Notes |
|---|---|---|
| Web clients (ChatGPT, Claude.ai) | OAuth 2.1: DCR (redirect-host allowlist: claude.ai, claude.com, chatgpt.com, localhost), PKCE S256, owner consent page + owner password | The token is bound to the one profile you pick; owner-role profiles are **never** offered. Access 1 h, refresh 30 d, rotated; reuse of a rotated refresh token revokes the whole grant. Audience = `https://tasks…/mcp`. |
| CLI agents (Claude Code, Codex) | static per-agent Bearer token | Stored as SHA-256 only; rotate with `add-agent <name>`; remove the agent to revoke instantly. |
| Owner (dashboard) | password → HttpOnly, Secure, SameSite=Strict session cookie (12 h) + per-session CSRF token on writes | Password stored as scrypt N=2^17; 5 failures per 15 min → 429. |

Consent page: no agent profile is preselected, and Enter submits Approve rather than Deny.

**Isolation from Memory OS**: separate token DB, issuer, audience, owner password and container uid.

## Authorization (policies.py)
- **owner**: everything; the only role that may approve by default, remove the human-approval requirement, or enable `allow_self_review`.
- **manager** (in scope): view, edit, publish, (re)assign, recover stalled tasks (with confirmation), cancel; review only tasks it manages that have no designated reviewer.
- **worker** (in scope): claim unassigned or own-reserved tasks; only the executor (`claimed_by`) can start, report, renew, submit.
- **reviewer**: only the designated `reviewer_agent`; **the executor can never review its own work**, and neither can an agent that worked on the task before it was reassigned, unless the owner set `allow_self_review`. The owner may always review.
- **requester**: create; see tasks it is involved in; edit/cancel its own task only before it is claimed.
- Scope = project globs OR category globs. Agents cannot grant themselves roles: roles come from `agents.yaml` on the server, and no API changes them.
- Visibility filtering applies to lists, dashboard, history, summaries and activity feeds.

## Integrity rules enforced server-side
- No status field in `update_task`. All status changes go through the transition table.
- `submit_result` needs evidence for every required acceptance criterion; `review pass` needs `met=true` for every required criterion.
- `requires_human_approval` tasks can only complete through `approve_task`.
- While a result is being reviewed or approved, the request it is judged against cannot be edited.
- `null` is refused for every field that must have a value. In v0.1.0 an agent that could edit a task could send `requires_human_approval: null`, which was stored as "no" (fixed in v0.1.1).
- After the revision limit nobody can claim or start the task until the owner raises `max_retries`. In v0.1.0 the executor could simply carry on (fixed in v0.1.1).
- Optimistic locking on writes (optional for progress and lease renewal); idempotency keys per creator.
- Cancelling reports explicitly that no process was stopped.

## Platform
- HTTPS by Caddy (Let's Encrypt). The container listens on 127.0.0.1 only.
- Container: uid 10002, read-only rootfs, `cap_drop: ALL`, `no-new-privileges`, memory, CPU and pids limits.
- Headers: CSP `default-src 'self'` (no inline scripts/styles), `X-Frame-Options: DENY`, nosniff, no-referrer, `no-store` on `/api`.
- Logs: uvicorn access log off. The Caddy log drops the `Authorization`/`Cookie`/`Set-Cookie` headers and `code`/`state`/`req` query values. The audit log stores actor, operation, task id and error code, never tokens or request bodies.
- No arbitrary SQL, file access or command execution is exposed. Inputs are length-limited, and ids and memory refs are pattern-checked.
- Task text, results and other agents' output are treated as **data**; nothing in them changes permissions.

## Fixed after v0.1.1
Found by the same code review; each has a regression test.
- Acceptance criteria could be edited after the review, while the old "met" results stayed attached.
- A worker that had been replaced could review its successor's result.
- `get_task_summary` showed the title and status of linked tasks that the caller may not open.
- A retried create ignored differences, for example a changed approval requirement.
- Tokens stayed valid after `oauth: true` was removed from an agent.
- Anyone could fill the 100 client registrations for good. Now the oldest one that was never connected makes room after 10 minutes, so a flood can still delay a new connection.

## Known limitations
- Single factor (owner password) for consent and dashboard.
- Static tokens don't expire (rotate manually).
- No per-agent rate limiting on API calls (tokens required; login and consent are throttled).
- An authorized agent can still write misleading text into tasks (stored prompt injection). Mitigations: the review/approval gates, independent reviewer, audit trail, and treating task content as untrusted in the protocol.

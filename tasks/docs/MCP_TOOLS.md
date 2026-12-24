# MCP tools (18)

Endpoint `https://<your host>/mcp`. Identity comes from the credential. Every write takes `expected_version` (the task's current `version`) except `report_progress` and `renew_lease`, where it is optional.

Errors are `CODE: message | details: {...}` with codes `PERMISSION_DENIED`, `VERSION_CONFLICT`, `INVALID_TRANSITION`, `NOT_FOUND`, `VALIDATION_ERROR`, `DEPENDENCY_NOT_MET`, `IDEMPOTENCY_CONFLICT`, `LEASE_ERROR`, `UNAUTHENTICATED`. `INVALID_TRANSITION` lists `allowed_actions`.

| Tool | Who | Args (main) | Effect / returns |
|---|---|---|---|
| `create_task` | requester, manager (scope), owner | `task`: title, description, category, project, priority P0–P3, tags, owner_agent, assigned_to, reviewer_agent, parent_task_id, dependency_ids, objectives, non_goals, constraints, acceptance_criteria[{id, description, required}], memory_refs, max_retries, max_runtime_seconds, budget, requires_human_approval, due_at, idempotency_key, publish | `{id, version, status, idempotent_replay}` |
| `get_task` | anyone who can see it | task_id | full task + `available_actions` for you |
| `list_tasks` | — | status[], owner_agent, assigned_to, claimed_by, reviewer_agent, project, category, priority[], due_before, updated_after, search, sort, limit≤100, offset | compact rows + total |
| `get_my_tasks` | — | — | executing, to_claim, to_review, awaiting_approval, managing, created_by_me, blocked |
| `publish_task` | creator, manager, owner | task_id, expected_version | draft → pending |
| `claim_task` | worker (scope; unreserved or reserved for you) | task_id, expected_version, lease_seconds 60–14400 | atomic; checks dependencies |
| `start_task` | executor | task_id, expected_version | claimed/blocked → running |
| `update_task` | creator (before claim), manager, owner | task_id, expected_version, `changes` (descriptive fields only) | no status, people or results. In `review` and `awaiting_approval` the request itself (description, objectives, non_goals, constraints, acceptance_criteria) is fixed |
| `report_progress` | executor | summary, completed_items, next_action, blocker, progress (only if honest), state running/blocked/failed, error_message | persists progress; blocked/failed transitions |
| `renew_lease` | executor | lease_seconds | extends the lease; resumes from `stalled` |
| `submit_result` | executor | `result`: result_summary, implementation, commits, pull_requests, test_report, artifacts, evidence[{criterion_id, kind, description, ref}], unfinished | running → review; required criteria need evidence |
| `review_task` | designated reviewer (never the executor, nor an agent that worked on the task before a reassignment) | verdict pass/request_revision/fail, notes, criteria_results[], evidence[] | pass → completed or awaiting_approval; revision counts retries |
| `approve_task` | owner/approver | decision approve/reject, notes | awaiting_approval → completed / revision_required |
| `cancel_task` | creator (before claim), manager, owner | reason | → cancelled; `execution_note` says no process was stopped |
| `reassign_task` | manager (scope), owner | reason, assigned_to, reviewer_agent, owner_agent, clear_assignee, confirm_previous_executor_stopped | taking work from a holder requires the confirmation |
| `get_task_history` | viewers | limit | events, oldest first |
| `get_task_summary` | viewers | — | goal, criteria, done so far, unfinished, latest feedback, memory_refs, next action, blockers, deps, subtasks, your actions. Tasks you may not open show only as an id, or not at all |
| `get_dashboard_summary` | — | — | counts, workload, overdue, approvals, failures, activity (visible tasks only) |

REST mirrors these under `/api/tasks…`, `/api/me/tasks`, `/api/dashboard`, `/api/agents` (see `taskos/api.py`).

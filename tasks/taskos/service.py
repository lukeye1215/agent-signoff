"""The single business layer. MCP tools and REST endpoints both call these functions.

Every mutation:  BEGIN IMMEDIATE -> sweep expired leases -> load -> policy check -> state-machine check ->
compare-and-swap on version -> event row -> COMMIT.  Every call (ok or denied) is written to audit_log
by `run()`.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import timezone

from taskos import config, policies, repository as repo
from taskos.config import Agent
from taskos.database import iso, now_iso, parse_iso, plus, read, utcnow, write_tx
from taskos.errors import (DependencyNotMet, IdempotencyConflict, InvalidTransition, LeaseError, NotFound,
                           PermissionDenied, TaskError, ValidationFailed, VersionConflict)
from taskos.models import ReviewInput, SubmitResult, TaskCreate, TaskFields
from taskos.state_machine import TERMINAL, allowed_actions, transition

DEFAULT_LEASE = 1800
MAX_LEASE = 4 * 3600
CANCEL_NOTE = ("Task status is 'cancelled'. Task OS v0.1 has no process control: any external process that was "
               "working on this task has NOT been stopped by the server. The executor must stop by itself.")


# ---------------------------------------------------------------- audit wrapper
def run(actor: Agent | None, channel: str, client: str | None, operation: str, task_id: str | None, fn, *a, **kw):
    """Run a service call and record it in audit_log, success or failure."""
    try:
        result = fn(actor, *a, **kw)
    except TaskError as e:
        _audit(actor, client, channel, operation, task_id, False, e.code, e.message)
        raise
    except Exception as e:  # unexpected
        _audit(actor, client, channel, operation, task_id, False, "INTERNAL", repr(e))
        raise
    tid = task_id or (result.get("id") if isinstance(result, dict) else None)
    _audit(actor, client, channel, operation, tid, True, None, "")
    return result


def _audit(actor, client, channel, operation, task_id, ok, code, detail):
    try:
        with write_tx() as c:
            repo.audit(c, actor.name if actor else None, client, channel, operation, task_id, ok, code, detail)
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------- helpers
def _settings():
    return config.load_settings()


def _runtime_used_up(t: dict) -> bool:
    """`started_at` is the start of the current run: every claim, start and resume after this limit begins a new one."""
    return bool(t["max_runtime_seconds"] and t["started_at"]
                and (utcnow() - parse_iso(t["started_at"])).total_seconds() > t["max_runtime_seconds"])


def sweep(c) -> int:
    """Expired lease or exceeded runtime -> 'stalled'. Never assume the executor stopped."""
    now = now_iso()
    rows = c.execute("SELECT * FROM tasks WHERE status IN ('claimed','running') AND "
                     "(lease_expires_at < ? OR (status='running' AND max_runtime_seconds IS NOT NULL AND "
                     "started_at IS NOT NULL))", (now,)).fetchall()
    n = 0
    for r in rows:
        t = repo.row_to_task(r)
        reason = None
        if t["lease_expires_at"] and t["lease_expires_at"] < now:
            reason = f"lease expired at {t['lease_expires_at']}"
        elif t["status"] == "running" and _runtime_used_up(t):
            reason = f"max_runtime_seconds={t['max_runtime_seconds']} exceeded"
        if not reason:
            continue
        to = transition("lease_expired", t["status"])
        blocker = (f"{reason}. The executor '{t['claimed_by']}' may still be running: it must renew_lease to resume, "
                   "or a manager/owner must confirm it stopped before reassigning.")
        v = repo.cas_update(c, t["id"], t["version"], {"status": to, "stalled_from": t["status"], "blocker": blocker})
        repo.add_event(c, t["id"], "system", "lease_expired", t["status"], to, v, {"reason": reason})
        n += 1
    return n


def _load_for_write(c, task_id: str) -> dict:
    sweep(c)
    return repo.get(c, task_id)


def _check_version(t: dict, expected_version: int | None, required: bool = True) -> int:
    if expected_version is None:
        if required:
            raise ValidationFailed("expected_version is required (read the task first)",
                                   current_version=t["version"])
        return t["version"]
    return expected_version


def _person(name: str | None, need_role: str, field: str):
    if name is None:
        return
    a = _settings().agent(name)
    if not a:
        raise ValidationFailed(f"{field}: unknown agent '{name}'", known_agents=sorted(_settings().agents))
    if need_role == "reviewer":
        ok = a.has("reviewer") or a.has("manager")
    else:
        ok = a.has(need_role)
    if not ok:
        raise ValidationFailed(f"{field}: agent '{name}' lacks the '{need_role}' role")


def _check_deps(c, task_id: str | None, dep_ids: list[str], parent_id: str | None) -> None:
    for d in dep_ids:
        if d == task_id:
            raise ValidationFailed("a task cannot depend on itself")
        if not c.execute("SELECT 1 FROM tasks WHERE id=?", (d,)).fetchone():
            raise ValidationFailed(f"dependency {d} does not exist")
    if parent_id:
        if parent_id == task_id:
            raise ValidationFailed("a task cannot be its own parent")
        if not c.execute("SELECT 1 FROM tasks WHERE id=?", (parent_id,)).fetchone():
            raise ValidationFailed(f"parent task {parent_id} does not exist")
    if task_id:  # cycle check: walk dependencies of the new deps
        seen, stack = set(), list(dep_ids)
        while stack:
            cur = stack.pop()
            if cur == task_id:
                raise ValidationFailed("dependency cycle detected")
            if cur in seen:
                continue
            seen.add(cur)
            r = c.execute("SELECT dependency_ids FROM tasks WHERE id=?", (cur,)).fetchone()
            if r:
                stack.extend(json.loads(r[0] or "[]"))


def _fields_dict(m: TaskFields, exclude_unset: bool = True) -> dict:
    d = m.model_dump(exclude_unset=exclude_unset)
    if "acceptance_criteria" in d and d["acceptance_criteria"] is not None:
        d["acceptance_criteria"] = [x.model_dump() for x in m.acceptance_criteria]  # always with `required`
    if "due_at" in d:
        d["due_at"] = iso(d["due_at"].replace(tzinfo=d["due_at"].tzinfo or timezone.utc)) if d["due_at"] else None
    return d


# Fields that null clears. For every other field null is refused: it is not a value, and must never act like one
# (a null `requires_human_approval` used to be stored as false).
CLEARABLE = {"category", "project", "parent_task_id", "max_runtime_seconds", "budget", "due_at", "next_action"}


# What the worker was asked for. Fixed while a result is being reviewed or approved.
REQUEST_FIELDS = {"description", "objectives", "non_goals", "constraints", "acceptance_criteria"}


def _retries_used_up(t: dict) -> bool:
    return t["retry_count"] > t["max_retries"]


def _check_retries(t: dict) -> None:
    """Past the limit nobody works on the task until the owner raises max_retries."""
    if _retries_used_up(t):
        raise InvalidTransition(f"max_retries={t['max_retries']} reached on task {t['id']}; the owner must raise "
                                "max_retries (or cancel) before work continues",
                                retry_count=t["retry_count"], max_retries=t["max_retries"])


def actions_for(agent: Agent, t: dict) -> list[str]:
    """Which actions this agent could take right now (for LLMs and the UI). Advisory; the server re-checks."""
    checks = {
        "publish": policies.check_publish, "claim": policies.check_claim, "start": policies.check_executor,
        "report_progress": policies.check_executor, "renew_lease": policies.check_executor,
        "submit": policies.check_executor, "review": policies.check_review, "approve": policies.check_approve,
        "cancel": policies.check_cancel, "reassign": policies.check_reassign,
    }
    status_actions = set(allowed_actions(t["status"]))
    candidates = []
    if "publish" in status_actions: candidates.append("publish")
    if "claim" in status_actions and not _retries_used_up(t): candidates.append("claim")
    if "start" in status_actions and not _retries_used_up(t): candidates.append("start")
    if t["status"] in ("claimed", "running", "blocked"): candidates += ["report_progress", "renew_lease"]
    if t["status"] == "stalled": candidates.append("renew_lease")
    if "submit" in status_actions: candidates.append("submit")
    if t["status"] == "review": candidates.append("review")
    if t["status"] == "awaiting_approval": candidates.append("approve")
    if "cancel" in status_actions: candidates.append("cancel")
    if t["status"] not in TERMINAL and t["status"] not in ("running", "review", "awaiting_approval"):
        candidates.append("reassign")
    out = []
    for a in candidates:
        try:
            checks[a](agent, t)
            out.append(a)
        except PermissionDenied:
            pass
    if t["status"] not in TERMINAL:
        try:
            policies.check_edit(agent, t, set())
            out.append("update")
        except PermissionDenied:
            pass
    return out


def _view(agent: Agent, t: dict) -> dict:
    return {**{k: v for k, v in t.items() if not k.startswith("_")}, "available_actions": actions_for(agent, t)}


# ---------------------------------------------------------------- create / read
def create_task(actor: Agent, data: TaskCreate) -> dict:
    policies.check_create(actor, data.project, data.category)
    if data.allow_self_review and not actor.is_owner:
        raise PermissionDenied("only the owner may create tasks with allow_self_review=true")
    _person(data.owner_agent, "manager", "owner_agent")
    _person(data.assigned_to, "worker", "assigned_to")
    _person(data.reviewer_agent, "reviewer", "reviewer_agent")
    fields = _fields_dict(data, exclude_unset=False)
    for k in ("publish",):
        fields.pop(k, None)
    now = now_iso()
    with write_tx() as c:
        if data.idempotency_key:
            existing = repo.find_idempotent(c, actor.name, data.idempotency_key)
            if existing:
                return _replay(c, actor, existing, data)
        _check_deps(c, None, data.dependency_ids or [], data.parent_task_id)
        task_id = repo.new_task_id()
        row = {
            "id": task_id, "status": "pending" if data.publish else "draft", "created_by": actor.name,
            "created_at": now, "updated_at": now, "version": 1, "retry_count": 0,
            "max_retries": 2 if data.max_retries is None else data.max_retries,
            "requires_human_approval": bool(data.requires_human_approval),
            "allow_self_review": bool(data.allow_self_review),
            **{k: v for k, v in fields.items() if k not in ("max_retries", "requires_human_approval",
                                                           "allow_self_review")},
        }
        for k in ("tags", "dependency_ids", "objectives", "non_goals", "constraints", "acceptance_criteria",
                  "memory_refs", "artifacts", "evidence"):
            row.setdefault(k, [])
            if row[k] is None:
                row[k] = []
        row = {k: v for k, v in row.items() if v is not None}
        try:
            repo.insert(c, row)
        except sqlite3.IntegrityError:
            existing = repo.find_idempotent(c, actor.name, data.idempotency_key or "")
            if existing:
                return _replay(c, actor, existing, data)
            raise
        repo.add_event(c, task_id, actor.name, "create", None, row["status"], 1,
                       {"title": data.title, "assigned_to": data.assigned_to, "reviewer_agent": data.reviewer_agent,
                        **({"request_sha256": _request_hash(data)} if data.idempotency_key else {})})
        t = repo.get(c, task_id)
    return {"id": t["id"], "version": t["version"], "status": t["status"], "idempotent_replay": False}


def _request_hash(data: TaskCreate) -> str:
    body = data.model_dump(mode="json", exclude={"idempotency_key"}, exclude_defaults=True)
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _replay(c, actor: Agent, existing: dict, data: TaskCreate) -> dict:
    """A retry must be the same request in every field. The task itself may have been edited since, so compare with
    the hash stored when it was created (tasks from before v0.1.2 have none: compare the main fields)."""
    r = c.execute("SELECT detail FROM task_events WHERE task_id=? AND action='create'", (existing["id"],)).fetchone()
    stored = json.loads(r["detail"] or "{}").get("request_sha256") if r else None
    same = stored == _request_hash(data) if stored else (existing["title"] == data.title and existing["description"] == (data.description or "")
            and existing["project"] == data.project)
    if not same:
        raise IdempotencyConflict(f"idempotency_key '{data.idempotency_key}' was already used by agent "
                                  f"'{actor.name}' for a different task ({existing['id']})", task_id=existing["id"])
    return {"id": existing["id"], "version": existing["version"], "status": existing["status"],
            "idempotent_replay": True}


def get_task(actor: Agent, task_id: str) -> dict:
    with write_tx() as c:  # write tx so lease sweep is applied before reading
        sweep(c)
        t = repo.get(c, task_id)
    policies.check_view(actor, t)
    return _view(actor, t)


def _visible(actor: Agent, where=None, params=None, order="updated_at DESC") -> list[dict]:
    with write_tx() as c:
        sweep(c)
    with read() as c:
        rows = repo.query(c, where or [], params or [], order)
    return [t for t in rows if policies.can_view(actor, t)]


SORTS = {"updated": "updated_at DESC", "created": "created_at DESC", "priority": "priority ASC, updated_at DESC",
         "due": "CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, due_at ASC"}


def list_tasks(actor: Agent, status: list[str] | None = None, owner_agent=None, assigned_to=None, claimed_by=None,
               reviewer_agent=None, created_by=None, project=None, category=None, priority: list[str] | None = None,
               due_before=None, updated_after=None, search: str | None = None, sort: str = "updated",
               limit: int = 20, offset: int = 0, compact: bool = True) -> dict:
    where, params = [], []
    if status:
        where.append(f"status IN ({','.join('?' * len(status))})"); params += status
    if priority:
        where.append(f"priority IN ({','.join('?' * len(priority))})"); params += priority
    for col, val in (("owner_agent", owner_agent), ("assigned_to", assigned_to), ("claimed_by", claimed_by),
                     ("reviewer_agent", reviewer_agent), ("created_by", created_by), ("project", project),
                     ("category", category)):
        if val:
            where.append(f"{col}=?"); params.append(val)
    if due_before:
        where.append("due_at IS NOT NULL AND due_at<=?"); params.append(due_before)
    if updated_after:
        where.append("updated_at>=?"); params.append(updated_after)
    if search:
        where.append("(title LIKE ? OR description LIKE ? OR id = ?)")
        params += [f"%{search}%", f"%{search}%", search]
    limit = max(1, min(int(limit), 200))
    rows = _visible(actor, where, params, SORTS.get(sort, SORTS["updated"]))
    page = rows[offset: offset + limit]
    items = [{k: t[k] for k in repo.COMPACT} for t in page] if compact else [_view(actor, t) for t in page]
    return {"total": len(rows), "offset": offset, "limit": limit, "items": items}


def get_my_tasks(actor: Agent) -> dict:
    rows = [t for t in _visible(actor) if t["status"] not in TERMINAL]
    me = actor.name

    def c(t):
        return {k: t[k] for k in repo.COMPACT}
    out = {
        "agent": me, "roles": sorted(actor.roles),
        "executing": [c(t) for t in rows if t.get("claimed_by") == me and
                      t["status"] in ("claimed", "running", "blocked", "stalled")],
        "to_claim": [c(t) for t in rows if t["status"] in ("pending", "revision_required") and actor.has("worker")
                     and _try(policies.check_claim, actor, t)],
        "to_review": [c(t) for t in rows if t["status"] == "review" and _try(policies.check_review, actor, t)],
        "awaiting_approval": [c(t) for t in rows if t["status"] == "awaiting_approval"
                              and _try(policies.check_approve, actor, t)],
        "managing": [c(t) for t in rows if t.get("owner_agent") == me],
        "created_by_me": [c(t) for t in rows if t.get("created_by") == me],
    }
    out["blocked"] = [x for x in out["executing"] + out["managing"] if x["status"] in ("blocked", "stalled")]
    return out


def _try(check, actor, t) -> bool:
    try:
        check(actor, t)
        return True
    except PermissionDenied:
        return False


# ---------------------------------------------------------------- mutations
def _mutate(actor: Agent, task_id: str, expected_version, action_name: str, policy, apply, *,
            version_required=True, event_detail=None):
    """Common skeleton: load, policy, version, apply(t) -> (fields, action_for_state_machine | None, detail)."""
    with write_tx() as c:
        t = _load_for_write(c, task_id)
        policy(actor, t)
        ev = _check_version(t, expected_version, version_required)
        if ev != t["version"]:  # fail fast with a clear conflict before validating the payload
            raise VersionConflict(
                f"task {task_id} is at version {t['version']} (status {t['status']}, updated {t['updated_at']}); "
                f"you sent expected_version={ev}. Re-read with get_task and retry.",
                current_version=t["version"], status=t["status"])
        fields, sm_action, detail = apply(c, t)
        frm = t["status"]
        to = transition(sm_action, frm) if sm_action else frm
        if sm_action:
            fields["status"] = to
        new_v = repo.cas_update(c, task_id, ev, fields)
        repo.add_event(c, task_id, actor.name, action_name, frm, to, new_v, {**(detail or {}), **(event_detail or {})})
        t2 = repo.get(c, task_id)
    return {"id": task_id, "version": new_v, "status": t2["status"], "previous_status": frm}


def publish_task(actor: Agent, task_id: str, expected_version: int) -> dict:
    return _mutate(actor, task_id, expected_version, "publish", policies.check_publish,
                   lambda c, t: ({}, "publish", {}))


def update_task(actor: Agent, task_id: str, expected_version: int, changes: TaskFields) -> dict:
    fields = _fields_dict(changes)
    if not fields:
        raise ValidationFailed("no fields to update")
    nulls = sorted(k for k, v in fields.items() if v is None and k not in CLEARABLE)
    if nulls:
        raise ValidationFailed(f"null is not allowed for {nulls}; leave a field out to keep its value")

    def policy(a, t):
        policies.check_edit(a, t, set(fields))
        if t["status"] in TERMINAL:
            raise InvalidTransition(f"task {t['id']} is {t['status']}; it can no longer be edited")
        now = {**t, "acceptance_criteria": [{"required": True, **x} for x in t["acceptance_criteria"]]}
        moved = sorted(k for k in REQUEST_FIELDS & set(fields) if fields[k] != now[k])
        if moved and t["status"] in ("review", "awaiting_approval"):
            raise InvalidTransition(f"{moved} cannot change while the task is '{t['status']}': the result is being judged "
                                    "against them. Send the task back first.")
        if t["requires_human_approval"] and not fields.get("requires_human_approval", True) and not a.is_owner:
            raise PermissionDenied("only the owner may remove the human-approval requirement")
        if _retries_used_up(t) and fields.get("max_retries", t["max_retries"]) != t["max_retries"] and not a.is_owner:
            raise PermissionDenied("the retry limit was reached; only the owner may change max_retries now")

    def apply(c, t):
        if "dependency_ids" in fields or "parent_task_id" in fields:
            _check_deps(c, t["id"], fields.get("dependency_ids", t["dependency_ids"]),
                        fields.get("parent_task_id", t["parent_task_id"]))
        changed = {k: v for k, v in fields.items() if t.get(k) != v}
        return fields, None, {"changed": sorted(changed)}
    return _mutate(actor, task_id, expected_version, "update", policy, apply)


def claim_task(actor: Agent, task_id: str, expected_version: int, lease_seconds: int = DEFAULT_LEASE) -> dict:
    lease_seconds = _lease(lease_seconds)

    def apply(c, t):
        _check_retries(t)
        deps = t["dependency_ids"]
        if deps:
            rows = c.execute(f"SELECT id, status FROM tasks WHERE id IN ({','.join('?' * len(deps))})", deps).fetchall()
            open_ = [r["id"] for r in rows if r["status"] != "completed"]
            if open_:
                raise DependencyNotMet(f"dependencies not completed: {open_}", open_dependencies=open_)
        return ({"claimed_by": actor.name, "claimed_at": now_iso(), "lease_expires_at": plus(lease_seconds),
                 "started_at": None,
                 "assigned_to": t["assigned_to"] or actor.name, "blocker": None, "stalled_from": None},
                "claim", {"lease_seconds": lease_seconds})
    r = _mutate(actor, task_id, expected_version, "claim", policies.check_claim, apply)
    r["lease_expires_at"] = plus(lease_seconds)
    return r


def _lease(s: int | None) -> int:
    s = DEFAULT_LEASE if s is None else int(s)
    if not 60 <= s <= MAX_LEASE:
        raise ValidationFailed(f"lease_seconds must be between 60 and {MAX_LEASE}")
    return s


def start_task(actor: Agent, task_id: str, expected_version: int) -> dict:
    def apply(c, t):
        _check_retries(t)
        return {"blocker": None, "started_at": now_iso()}, "start", {}
    return _mutate(actor, task_id, expected_version, "start", policies.check_executor, apply)


def report_progress(actor: Agent, task_id: str, summary: str, completed_items: list[str] | None = None,
                    next_action: str | None = None, blocker: str | None = None, progress: int | None = None,
                    state: str = "running", error_message: str | None = None,
                    expected_version: int | None = None) -> dict:
    if not summary or len(summary) > 4000:
        raise ValidationFailed("summary is required (max 4000 chars)")
    if progress is not None and not 0 <= int(progress) <= 100:
        raise ValidationFailed("progress must be 0..100 (leave empty if you can't estimate honestly)")
    if state not in ("running", "blocked", "failed"):
        raise ValidationFailed("state must be running, blocked or failed")
    if state == "blocked" and not blocker:
        raise ValidationFailed("state=blocked requires blocker")
    if state == "failed" and not error_message:
        raise ValidationFailed("state=failed requires error_message")

    def apply(c, t):
        if t["status"] not in ("claimed", "running", "blocked"):
            raise InvalidTransition(f"cannot report progress on a task in status '{t['status']}'")
        f = {"progress_summary": summary, "next_action": next_action or t["next_action"]}
        if progress is not None:
            f["progress"] = int(progress)
        sm = None
        if state == "blocked":
            f["blocker"] = blocker
            sm = "block" if t["status"] != "blocked" else None
        elif state == "failed":
            f["error_message"] = error_message
            f["completed_at"] = now_iso()
            sm = "executor_fail"
        else:
            f["blocker"] = None
            if t["status"] in ("claimed", "blocked"):
                _check_retries(t)
                sm = "start"
                f["started_at"] = now_iso()
        return f, sm, {"summary": summary[:500], "completed_items": (completed_items or [])[:30],
                       "next_action": next_action, "blocker": blocker, "progress": progress}
    return _mutate(actor, task_id, expected_version, "progress", policies.check_executor, apply,
                   version_required=False)


def renew_lease(actor: Agent, task_id: str, lease_seconds: int = DEFAULT_LEASE,
                expected_version: int | None = None) -> dict:
    lease_seconds = _lease(lease_seconds)

    def apply(c, t):
        f = {"lease_expires_at": plus(lease_seconds)}
        if t["status"] == "stalled":
            f.update(stalled_from=None, blocker=None)
            if _runtime_used_up(t):  # the executor has checked in: it gets one more max_runtime_seconds
                f["started_at"] = now_iso()
            return f, ("resume_running" if t["stalled_from"] == "running" else "resume_claimed"), {"resumed": True}
        if t["status"] not in ("claimed", "running", "blocked"):
            raise LeaseError(f"task {t['id']} is '{t['status']}'; there is no lease to renew")
        return f, None, {"lease_seconds": lease_seconds}
    r = _mutate(actor, task_id, expected_version, "renew_lease", policies.check_executor, apply,
                version_required=False)
    r["lease_expires_at"] = plus(lease_seconds)
    return r


def submit_result(actor: Agent, task_id: str, expected_version: int, data: SubmitResult) -> dict:
    def apply(c, t):
        required = [a["id"] for a in t["acceptance_criteria"] if a.get("required", True)]
        covered = {e.criterion_id for e in data.evidence if e.criterion_id}
        missing = [r for r in required if r not in covered]
        if missing:
            raise ValidationFailed(f"evidence missing for required acceptance criteria {missing}",
                                   missing_criteria=missing)
        if not data.evidence:
            raise ValidationFailed("at least one evidence item is required")
        unknown = covered - {a["id"] for a in t["acceptance_criteria"]}
        if unknown:
            raise ValidationFailed(f"evidence refers to unknown criteria {sorted(unknown)}")
        f = {"result_summary": data.result_summary,
             "result": {"implementation": data.implementation, "commits": data.commits,
                        "pull_requests": data.pull_requests, "test_report": data.test_report,
                        "unfinished": data.unfinished, "submitted_by": actor.name, "submitted_at": now_iso()},
             "artifacts": [a.model_dump() for a in data.artifacts],
             "evidence": [e.model_dump() for e in data.evidence],
             "lease_expires_at": None, "blocker": None}
        return f, "submit", {"result_summary": data.result_summary[:300], "commits": data.commits[:10],
                             "evidence_count": len(data.evidence)}
    return _mutate(actor, task_id, expected_version, "submit", policies.check_executor, apply)


def _revision_fields(t: dict, feedback: dict) -> tuple[dict, str]:
    rc = t["retry_count"] + 1
    if rc > t["max_retries"]:
        return ({"retry_count": rc, "last_review": feedback,
                 "blocker": f"max_retries={t['max_retries']} reached; needs a human decision "
                            "(the owner raises max_retries, or cancel)"}, "exhausted")
    return {"retry_count": rc, "last_review": feedback, "next_action": "address review feedback"}, "revision"


def review_task(actor: Agent, task_id: str, expected_version: int, data: ReviewInput) -> dict:
    def apply(c, t):
        if t["status"] != "review":
            raise InvalidTransition(f"task {t['id']} is '{t['status']}', not 'review'")
        feedback = {"reviewer": actor.name, "verdict": data.verdict, "notes": data.notes, "at": now_iso(),
                    "criteria_results": [r.model_dump() for r in data.criteria_results],
                    "evidence": [e.model_dump() for e in data.evidence], "round": t["retry_count"] + 1}
        if data.verdict == "pass":
            required = [a["id"] for a in t["acceptance_criteria"] if a.get("required", True)]
            met = {r.criterion_id for r in data.criteria_results if r.met}
            unmet = [r for r in required if r not in met]
            if unmet:
                raise ValidationFailed(f"cannot pass: required criteria not confirmed met: {unmet}",
                                       unmet_criteria=unmet)
            if t["requires_human_approval"]:
                return {"last_review": feedback}, "review_pass_needs_approval", {"verdict": "pass"}
            return {"last_review": feedback, "completed_at": now_iso()}, "review_pass", {"verdict": "pass"}
        if data.verdict == "fail":
            return ({"last_review": feedback, "error_message": data.notes, "completed_at": now_iso()},
                    "review_fail", {"verdict": "fail"})
        f, kind = _revision_fields(t, feedback)
        return f, ("review_revision" if kind == "revision" else "review_revision_exhausted"), \
            {"verdict": "request_revision", "retry_count": f["retry_count"], "notes": data.notes[:500]}
    return _mutate(actor, task_id, expected_version, "review", policies.check_review, apply)


def approve_task(actor: Agent, task_id: str, expected_version: int, decision: str = "approve",
                 notes: str = "") -> dict:
    if decision not in ("approve", "reject"):
        raise ValidationFailed("decision must be 'approve' or 'reject'")
    if decision == "reject" and not notes.strip():
        raise ValidationFailed("notes are required when rejecting")

    def apply(c, t):
        if t["status"] != "awaiting_approval":
            raise InvalidTransition(f"task {t['id']} is '{t['status']}', not 'awaiting_approval'")
        if decision == "approve":
            return {"completed_at": now_iso()}, "approve", {"decision": "approve", "notes": notes[:500]}
        feedback = {"reviewer": actor.name, "verdict": "request_revision", "notes": notes, "at": now_iso(),
                    "criteria_results": [], "evidence": [], "round": t["retry_count"] + 1, "source": "approval"}
        f, kind = _revision_fields(t, feedback)
        return f, ("reject" if kind == "revision" else "reject_exhausted"), {"decision": "reject",
                                                                               "notes": notes[:500]}
    return _mutate(actor, task_id, expected_version, "approve", policies.check_approve, apply)


def cancel_task(actor: Agent, task_id: str, expected_version: int, reason: str) -> dict:
    if not reason or not reason.strip():
        raise ValidationFailed("reason is required")
    r = _mutate(actor, task_id, expected_version, "cancel", policies.check_cancel,
                lambda c, t: ({"cancel_reason": reason, "lease_expires_at": None, "completed_at": now_iso()},
                              "cancel", {"reason": reason[:500], "was_executing": t["status"] in
                                         ("claimed", "running", "blocked", "stalled")}))
    r["execution_note"] = CANCEL_NOTE
    return r


def reassign_task(actor: Agent, task_id: str, expected_version: int, reason: str,
                  assigned_to: str | None = None, reviewer_agent: str | None = None,
                  owner_agent: str | None = None, clear_assignee: bool = False,
                  confirm_previous_executor_stopped: bool = False) -> dict:
    if not reason or not reason.strip():
        raise ValidationFailed("reason is required")
    _person(assigned_to, "worker", "assigned_to")
    _person(reviewer_agent, "reviewer", "reviewer_agent")
    _person(owner_agent, "manager", "owner_agent")
    if not any([assigned_to, reviewer_agent, owner_agent, clear_assignee]):
        raise ValidationFailed("nothing to change")

    def apply(c, t):
        f = {}
        if reviewer_agent:
            f["reviewer_agent"] = reviewer_agent
        if owner_agent:
            f["owner_agent"] = owner_agent
        executor_change = bool(assigned_to) or clear_assignee
        sm = None
        if executor_change:
            if t["status"] in ("running", "review", "awaiting_approval"):
                raise InvalidTransition(f"cannot change the executor while the task is '{t['status']}'. "
                                        "Wait for submit/review, or cancel.")
            if t["claimed_by"] and t["status"] in ("claimed", "blocked", "stalled") and not confirm_previous_executor_stopped:
                raise InvalidTransition(
                    f"task is held by '{t['claimed_by']}' (status {t['status']}). Confirm that executor has really "
                    "stopped (no process still editing the same repo), then retry with "
                    "confirm_previous_executor_stopped=true.")
            f.update(assigned_to=None if clear_assignee else assigned_to, claimed_by=None, claimed_at=None,
                     lease_expires_at=None, stalled_from=None, blocker=None)
            if t["status"] == "failed":
                f.update(error_message=None, completed_at=None)
            sm = "reassign"
        return f, sm, {"reason": reason[:500], "assigned_to": assigned_to, "reviewer_agent": reviewer_agent,
                       "owner_agent": owner_agent, "previous_executor": t["claimed_by"]}
    return _mutate(actor, task_id, expected_version, "reassign", policies.check_reassign, apply)


# ---------------------------------------------------------------- history / summaries
def get_task_history(actor: Agent, task_id: str, limit: int = 200) -> dict:
    with read() as c:
        t = repo.get(c, task_id)
        policies.check_view(actor, t)
        return {"id": task_id, "events": repo.events(c, task_id, max(1, min(int(limit), 1000)))}


def get_task_summary(actor: Agent, task_id: str) -> dict:
    t = get_task(actor, task_id)
    with read() as c:
        evs = repo.events(c, task_id, 50)
        def brief(x):
            return {k: x[k] for k in ("id", "title", "status")}
        children = [brief(x) for x in repo.query(c, ["parent_task_id=?"], [task_id], "created_at")
                    if policies.can_view(actor, x)]
        # the ids are part of this task; what is behind them is shown only to those who may open that task
        deps = [brief(x) if policies.can_view(actor, x) else {"id": x["id"], "title": None, "status": None}
                for x in (repo.get(c, d) for d in t["dependency_ids"])]
    progress = [e for e in evs if e["action"] == "progress"][-5:]
    return {
        "id": t["id"], "title": t["title"], "status": t["status"], "priority": t["priority"],
        "goal": t["description"][:1500], "objectives": t["objectives"], "non_goals": t["non_goals"],
        "constraints": t["constraints"], "acceptance_criteria": t["acceptance_criteria"],
        "people": {k: t[k] for k in policies.INVOLVED_FIELDS},
        "done_so_far": [e["detail"].get("summary") for e in progress if e["detail"].get("summary")],
        "unfinished": (t["result"] or {}).get("unfinished", []),
        "latest_feedback": t["last_review"], "memory_refs": t["memory_refs"],
        "next_action": t["next_action"], "blocker": t["blocker"], "retry": f"{t['retry_count']}/{t['max_retries']}",
        "lease_expires_at": t["lease_expires_at"], "dependencies": deps, "subtasks": children,
        "available_actions": t["available_actions"],
    }


def get_dashboard_summary(actor: Agent) -> dict:
    rows = _visible(actor)
    counts = {}
    for t in rows:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    now = now_iso()
    workload = {}
    for name, a in _settings().agents.items():
        workload[name] = {"roles": sorted(a.roles), "executing": 0, "to_review": 0, "managing": 0}
    for t in rows:
        if t["status"] in ("claimed", "running", "blocked", "stalled") and t["claimed_by"] in workload:
            workload[t["claimed_by"]]["executing"] += 1
        if t["status"] == "review" and t["reviewer_agent"] in workload:
            workload[t["reviewer_agent"]]["to_review"] += 1
        if t["status"] not in TERMINAL and t["owner_agent"] in workload:
            workload[t["owner_agent"]]["managing"] += 1

    def c(t):
        return {k: t[k] for k in repo.COMPACT}
    visible_ids = {t["id"] for t in rows}
    with read() as conn:
        activity = [e for e in repo.recent_events(conn, 200) if e["task_id"] in visible_ids][:25]
    return {
        "counts": counts,
        "totals": {"pending": counts.get("pending", 0),
                   "executing": counts.get("claimed", 0) + counts.get("running", 0),
                   "review": counts.get("review", 0), "awaiting_approval": counts.get("awaiting_approval", 0),
                   "blocked": counts.get("blocked", 0) + counts.get("stalled", 0),
                   "completed": counts.get("completed", 0), "failed": counts.get("failed", 0)},
        "overdue": [c(t) for t in rows if t["due_at"] and t["due_at"] < now and t["status"] not in TERMINAL
                    and t["status"] != "failed"],
        "awaiting_approval": [c(t) for t in rows if t["status"] == "awaiting_approval"],
        "recent_failures": [c(t) for t in rows if t["status"] == "failed"][:10],
        "needs_attention": [c(t) for t in rows if t["status"] in ("awaiting_approval", "blocked", "stalled")
                            or (t["status"] == "review" and _try(policies.check_review, actor, t))],
        "workload": workload,
        "recent_activity": activity,
    }


def list_agents(actor: Agent) -> list[dict]:
    with read() as c:
        last = {r["actor"]: r["ts"] for r in c.execute(
            "SELECT actor, MAX(ts) AS ts FROM audit_log WHERE ok=1 GROUP BY actor")}
    dash = get_dashboard_summary(actor)["workload"]
    out = []
    for name, a in _settings().agents.items():
        out.append({"name": name, "roles": sorted(a.roles), "projects": list(a.projects),
                    "categories": list(a.categories), "auth": "oauth" if a.oauth else ("token" if a.token_sha256
                                                                                       else "dashboard"),
                    "description": a.description, "last_activity": last.get(name),
                    "online_status": "unknown (no heartbeat in v0.1)", **dash.get(name, {})})
    return out


def init() -> list[str]:
    from taskos.database import migrate
    return migrate()

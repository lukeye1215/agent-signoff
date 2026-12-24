"""Unit tests of the service layer: creation, validation, state machine, versions, deps, retries, approval, ACL."""
import pytest

from taskos import database, service as S
from taskos.errors import (DependencyNotMet, IdempotencyConflict, InvalidTransition, NotFound, PermissionDenied,
                           ValidationFailed, VersionConflict)
from taskos.models import ReviewInput, SubmitResult, TaskCreate, TaskFields
from pydantic import ValidationError

AC = [{"id": "AC1", "description": "tests pass"}, {"id": "AC2", "description": "docs updated", "required": False}]


def mk(A, who="chatgpt", **kw):
    base = dict(title="Build X", description="desc", project="demo-app", priority="P1",
                assigned_to="worker", reviewer_agent="codex", owner_agent="duet", acceptance_criteria=AC)
    base.update(kw)
    return S.create_task(A[who], TaskCreate(**base))


def submit(A, tid, who="worker"):
    v = S.get_task(A[who], tid)["version"]
    return S.submit_result(A[who], tid, v, SubmitResult(
        result_summary="done", commits=["abc123"], test_report="12 passed",
        evidence=[{"criterion_id": "AC1", "kind": "test", "description": "pytest 12 passed", "ref": "tests/"}]))


def to_review(A, tid, who="worker"):
    t = S.get_task(A[who], tid)
    t = S.claim_task(A[who], tid, t["version"])
    t = S.start_task(A[who], tid, t["version"])
    return submit(A, tid, who)


def review(A, tid, verdict, who="codex", met=True):
    v = S.get_task(A[who], tid)["version"]
    return S.review_task(A[who], tid, v, ReviewInput(
        verdict=verdict, notes="checked", criteria_results=[{"criterion_id": "AC1", "met": met}]))


# ---------------------------------------------------------------- creation & validation
def test_create_defaults_and_fields(A):
    r = mk(A, tags=["mvp"], memory_refs=["projects/demo-app", "domains/coding"])
    t = S.get_task(A["chatgpt"], r["id"])
    assert r["status"] == "pending" and r["version"] == 1 and t["created_by"] == "chatgpt"
    assert t["memory_refs"] == ["projects/demo-app", "domains/coding"] and t["max_retries"] == 2
    assert "claim" not in t["available_actions"]  # requester can't claim
    d = mk(A, publish=False)
    assert d["status"] == "draft"


@pytest.mark.parametrize("bad", [dict(priority="P9"), dict(title=""), dict(project="Bad Project"),
                                 dict(memory_refs=["../etc/passwd"]), dict(dependency_ids=["x"]),
                                 dict(acceptance_criteria=[{"id": "A", "description": "x"}] * 2),
                                 dict(max_retries=99), dict(status="completed")])
def test_field_validation(A, bad):
    with pytest.raises((ValidationError, ValidationFailed)):
        mk(A, **bad)


def test_unknown_or_wrong_role_people(A):
    with pytest.raises(ValidationFailed, match="unknown agent"):
        mk(A, assigned_to="nobody")
    with pytest.raises(ValidationFailed, match="worker"):
        mk(A, assigned_to="chatgpt")
    with pytest.raises(ValidationFailed, match="manager"):
        mk(A, owner_agent="worker")


def test_idempotency(A):
    a = mk(A, idempotency_key="k1")
    b = mk(A, idempotency_key="k1")
    assert a["id"] == b["id"] and b["idempotent_replay"]
    with pytest.raises(IdempotencyConflict):
        mk(A, idempotency_key="k1", title="something else")
    c = mk(A, who="dot", idempotency_key="k1", project=None, category="learning",
           owner_agent=None, assigned_to=None, reviewer_agent=None)
    assert c["id"] != a["id"]  # keys are per creator


# ---------------------------------------------------------------- lifecycle & state machine
def test_full_lifecycle_with_revision_and_approval(A):
    tid = mk(A, requires_human_approval=True)["id"]
    to_review(A, tid)
    r = review(A, tid, "request_revision")
    assert r["status"] == "revision_required"
    t = S.get_task(A["worker"], tid)
    assert t["retry_count"] == 1 and t["last_review"]["verdict"] == "request_revision"
    to_review(A, tid)
    assert review(A, tid, "pass")["status"] == "awaiting_approval"
    v = S.get_task(A["owner"], tid)["version"]
    assert S.approve_task(A["owner"], tid, v)["status"] == "completed"
    hist = [e["action"] for e in S.get_task_history(A["owner"], tid)["events"]]
    assert hist == ["create", "claim", "start", "submit", "review", "claim", "start", "submit", "review", "approve"]


def test_illegal_transitions(A):
    tid = mk(A)["id"]
    w = A["worker"]
    with pytest.raises(PermissionDenied):          # start before claim: not the executor
        S.start_task(w, tid, 1)
    t = S.claim_task(w, tid, 1)
    with pytest.raises(InvalidTransition):          # submit before start
        submit(A, tid)
    t = S.start_task(w, tid, t["version"])
    with pytest.raises(InvalidTransition):          # approve while running
        S.approve_task(A["owner"], tid, t["version"])
    with pytest.raises(InvalidTransition):          # review while running
        review(A, tid, "pass")
    # update_task has no status field at all -> cannot jump to completed
    with pytest.raises(ValidationError):
        TaskFields(status="completed")
    with pytest.raises(InvalidTransition):          # cannot reassign executor while running
        S.reassign_task(A["owner"], tid, t["version"], "x", assigned_to="codex")


def test_pass_requires_criteria_and_evidence(A):
    tid = mk(A)["id"]
    w = A["worker"]
    t = S.claim_task(w, tid, 1); t = S.start_task(w, tid, t["version"])
    with pytest.raises(ValidationFailed, match="AC1"):
        S.submit_result(w, tid, t["version"], SubmitResult(result_summary="x", evidence=[
            {"criterion_id": "AC2", "kind": "note", "description": "only optional one"}]))
    submit(A, tid)
    with pytest.raises(ValidationFailed, match="AC1"):
        review(A, tid, "pass", met=False)
    assert review(A, tid, "pass")["status"] == "completed"


def test_version_conflict(A):
    tid = mk(A)["id"]
    S.update_task(A["duet"], tid, 1, TaskFields(priority="P0"))
    with pytest.raises(VersionConflict) as e:
        S.update_task(A["owner"], tid, 1, TaskFields(title="stale"))
    assert e.value.details["current_version"] == 2
    assert S.get_task(A["owner"], tid)["title"] == "Build X"


def test_dependencies(A):
    dep = mk(A)["id"]
    tid = mk(A, dependency_ids=[dep])["id"]
    with pytest.raises(DependencyNotMet):
        S.claim_task(A["worker"], tid, 1)
    to_review(A, dep); review(A, dep, "pass")
    assert S.claim_task(A["worker"], tid, 1)["status"] == "claimed"
    with pytest.raises(ValidationFailed, match="does not exist"):
        mk(A, dependency_ids=["T20990101-abcdef"])
    a = mk(A)["id"]
    b = mk(A, dependency_ids=[a])["id"]
    with pytest.raises(ValidationFailed, match="cycle"):   # a -> b -> a
        S.update_task(A["owner"], a, 1, TaskFields(dependency_ids=[b]))


def test_retry_limit_stops_loop(A):
    tid = mk(A, max_retries=1)["id"]
    to_review(A, tid)
    assert review(A, tid, "request_revision")["status"] == "revision_required"
    to_review(A, tid)
    r = review(A, tid, "request_revision")
    assert r["status"] == "blocked"
    t = S.get_task(A["owner"], tid)
    assert "max_retries" in t["blocker"] and t["retry_count"] == 2
    with pytest.raises((PermissionDenied, InvalidTransition)):
        S.claim_task(A["worker"], tid, t["version"])


def test_human_approval_rules(A):
    tid = mk(A, requires_human_approval=True)["id"]
    with pytest.raises(PermissionDenied, match="only the owner"):
        S.update_task(A["duet"], tid, 1, TaskFields(requires_human_approval=False))
    to_review(A, tid); review(A, tid, "pass")
    v = S.get_task(A["owner"], tid)["version"]
    for who in ("duet", "codex", "worker", "chatgpt"):
        with pytest.raises(PermissionDenied):
            S.approve_task(A[who], tid, v)
    r = S.approve_task(A["owner"], tid, v, "reject", "UI not acceptable")
    assert r["status"] == "revision_required"


# ---------------------------------------------------------------- permissions
def test_permissions(A):
    tid = mk(A)["id"]
    with pytest.raises(PermissionDenied):                 # out of scope worker
        S.claim_task(A["outsider"], tid, 1)
    with pytest.raises(PermissionDenied):                 # reserved for 'worker'
        S.claim_task(A["codex"], tid, 1)
    with pytest.raises(PermissionDenied):                 # outsider cannot even see it
        S.get_task(A["outsider"], tid)
    with pytest.raises(PermissionDenied):                 # requester can't reassign
        S.reassign_task(A["chatgpt"], tid, 1, "x", assigned_to="codex")
    with pytest.raises(PermissionDenied):                 # dot manages other categories, not this project
        S.reassign_task(A["dot"], tid, 1, "x", assigned_to="codex")
    t = S.claim_task(A["worker"], tid, 1); t = S.start_task(A["worker"], tid, t["version"])
    with pytest.raises(PermissionDenied):                 # someone else's execution
        S.report_progress(A["codex"], tid, "hijack")
    with pytest.raises(PermissionDenied):
        S.submit_result(A["codex"], tid, t["version"], SubmitResult(result_summary="x", evidence=[
            {"criterion_id": "AC1", "kind": "note", "description": "x"}]))
    with pytest.raises(PermissionDenied):                 # requester can't edit after claim
        S.update_task(A["chatgpt"], tid, t["version"], TaskFields(title="x"))
    submit(A, tid)
    with pytest.raises(PermissionDenied):                 # executor cannot self-review
        review(A, tid, "pass", who="worker")
    with pytest.raises(PermissionDenied):                 # not designated reviewer
        review(A, tid, "pass", who="duet")
    with pytest.raises(PermissionDenied):                 # non-owner can't enable self review
        mk(A, allow_self_review=True)


def test_self_review_blocked_even_if_reviewer_is_executor(A):
    tid = mk(A, assigned_to="codex", reviewer_agent="codex")["id"]
    to_review(A, tid, who="codex")
    with pytest.raises(PermissionDenied, match="independent review"):
        review(A, tid, "pass", who="codex")


def test_visibility_in_lists(A):
    mk(A)                                                  # demo-app
    mk(A, who="dot", project=None, category="fitness", owner_agent="dot", assigned_to=None, reviewer_agent=None)
    assert S.list_tasks(A["outsider"])["total"] == 0
    assert S.list_tasks(A["owner"])["total"] == 2
    assert S.list_tasks(A["duet"])["total"] == 1             # only its project
    assert S.list_tasks(A["dot"])["total"] == 1              # only its category
    mine = S.get_my_tasks(A["worker"])
    assert len(mine["to_claim"]) == 1


def test_cancel_semantics(A):
    tid = mk(A)["id"]
    t = S.claim_task(A["worker"], tid, 1)
    with pytest.raises(PermissionDenied):                  # requester can't cancel after claim
        S.cancel_task(A["chatgpt"], tid, t["version"], "nah")
    r = S.cancel_task(A["duet"], tid, t["version"], "no longer needed")
    assert r["status"] == "cancelled" and "NOT been stopped" in r["execution_note"]
    with pytest.raises(InvalidTransition):
        S.cancel_task(A["owner"], tid, r["version"], "again")


def test_not_found(A):
    with pytest.raises(NotFound):
        S.get_task(A["owner"], "T20990101-000000")


def test_summary_and_dashboard(A):
    tid = mk(A, memory_refs=["projects/demo-app"])["id"]
    t = S.claim_task(A["worker"], tid, 1); t = S.start_task(A["worker"], tid, t["version"])
    S.report_progress(A["worker"], tid, "scaffolded service", next_action="write tests")
    s = S.get_task_summary(A["worker"], tid)
    assert s["status"] == "running" and s["done_so_far"] == ["scaffolded service"] and s["next_action"] == "write tests"
    d = S.get_dashboard_summary(A["owner"])
    assert d["totals"]["executing"] == 1 and d["workload"]["worker"]["executing"] == 1


# ---------------------------------------------------------------- v0.1.1: guarantees that could be bypassed
@pytest.mark.parametrize("value", [False, None])
@pytest.mark.parametrize("who", ["duet", "chatgpt"])
def test_only_owner_can_remove_human_approval(A, who, value):
    """null used to pass the check for `false` and was then stored as false."""
    tid = mk(A, requires_human_approval=True)["id"]
    with pytest.raises((PermissionDenied, ValidationFailed)):
        S.update_task(A[who], tid, 1, TaskFields.model_validate({"requires_human_approval": value}))
    assert S.get_task(A["owner"], tid)["requires_human_approval"] is True


@pytest.mark.parametrize("field", ["title", "description", "priority", "objectives", "non_goals", "constraints",
                                   "acceptance_criteria", "max_retries", "requires_human_approval"])
def test_null_is_not_a_value_for_required_fields(A, field):
    tid = mk(A)["id"]
    before = S.get_task(A["owner"], tid)
    with pytest.raises(ValidationFailed, match=field):
        S.update_task(A["owner"], tid, 1, TaskFields.model_validate({field: None}))
    assert S.get_task(A["owner"], tid)[field] == before[field]


def test_null_still_clears_optional_fields(A):
    tid = mk(A, budget="1h")["id"]
    S.update_task(A["owner"], tid, 1, TaskFields(budget=None))
    assert S.get_task(A["owner"], tid)["budget"] is None


def test_retry_limit_needs_the_owner(A):
    tid = mk(A, max_retries=0)["id"]
    to_review(A, tid)
    assert review(A, tid, "request_revision")["status"] == "blocked"

    def v():
        return S.get_task(A["owner"], tid)["version"]
    # the executor cannot carry on by itself, by either route
    assert "start" not in S.get_task(A["worker"], tid)["available_actions"]
    with pytest.raises(InvalidTransition, match="max_retries"):
        S.start_task(A["worker"], tid, v())
    with pytest.raises(InvalidTransition, match="max_retries"):
        S.report_progress(A["worker"], tid, "carrying on", state="running")
    # an agent manager can neither raise the limit nor get round it by reassigning
    with pytest.raises(PermissionDenied, match="only the owner"):
        S.update_task(A["duet"], tid, v(), TaskFields(max_retries=5))
    S.reassign_task(A["duet"], tid, v(), "try again", assigned_to="worker", confirm_previous_executor_stopped=True)
    with pytest.raises(InvalidTransition, match="max_retries"):
        S.claim_task(A["worker"], tid, v())
    # the owner decides to allow another round
    S.update_task(A["owner"], tid, v(), TaskFields(max_retries=1))
    to_review(A, tid)
    assert review(A, tid, "pass")["status"] in ("completed", "awaiting_approval")


# ---------------------------------------------------------------- v0.1.2
def get(A, tid):
    return S.get_task(A["owner"], tid)


def started_long_ago(tid):
    with database.write_tx() as c:
        c.execute("UPDATE tasks SET started_at='2000-01-01T00:00:00Z' WHERE id=?", (tid,))


def start(A, tid, who="worker"):
    r = S.claim_task(A[who], tid, get(A, tid)["version"])
    return S.start_task(A[who], tid, r["version"])


def hand_over(A, tid, to, **kw):
    """The worker reports a blocker and the manager gives the task to someone else."""
    S.report_progress(A["worker"], tid, "stuck", state="blocked", blocker="help")
    S.reassign_task(A["duet"], tid, get(A, tid)["version"], "other agent takes over", assigned_to=to,
                    confirm_previous_executor_stopped=True, **kw)


def test_task_can_continue_after_max_runtime(A):
    tid = mk(A, max_runtime_seconds=60)["id"]
    start(A, tid); started_long_ago(tid)
    assert get(A, tid)["status"] == "stalled"
    assert S.renew_lease(A["worker"], tid)["status"] == "running"
    assert get(A, tid)["status"] == "running"  # used to stall again at once
    started_long_ago(tid)
    assert get(A, tid)["status"] == "stalled"  # the limit still works


def test_max_runtime_starts_anew_for_the_next_worker(A):
    tid = mk(A, max_runtime_seconds=60)["id"]
    start(A, tid); started_long_ago(tid)
    S.reassign_task(A["duet"], tid, get(A, tid)["version"], "worker stopped", assigned_to="codex", reviewer_agent="duet",
                    confirm_previous_executor_stopped=True)
    start(A, tid, "codex")
    assert get(A, tid)["status"] == "running"


def test_renewing_early_does_not_extend_max_runtime(A):
    tid = mk(A, max_runtime_seconds=3600)["id"]
    start(A, tid)
    before = get(A, tid)["started_at"]
    with database.write_tx() as c:
        c.execute("UPDATE tasks SET started_at=? WHERE id=?", (database.plus(-600), tid))
    S.renew_lease(A["worker"], tid)
    assert get(A, tid)["started_at"] < before


@pytest.mark.parametrize("field,value", [("acceptance_criteria", [{"id": "AC1", "description": "something else"}]),
                                         ("description", "other"), ("constraints", ["new"])])
def test_request_is_fixed_while_it_is_judged(A, field, value):
    tid = mk(A, requires_human_approval=True)["id"]
    to_review(A, tid)
    for status in ("review", "awaiting_approval"):
        t = get(A, tid)
        assert t["status"] == status
        with pytest.raises(InvalidTransition, match=field):
            S.update_task(A["duet"], tid, t["version"], TaskFields.model_validate({field: value}))
        # the same value, and fields that are not part of the request, are fine
        S.update_task(A["duet"], tid, t["version"], TaskFields.model_validate({field: t[field], "priority": "P0"}))
        if status == "review":
            review(A, tid, "pass")


def test_earlier_worker_cannot_review_the_successor(A):
    tid = mk(A)["id"]
    start(A, tid)
    hand_over(A, tid, "codex", reviewer_agent="worker")
    start(A, tid, "codex"); submit(A, tid, "codex")
    assert "review" not in S.get_task(A["worker"], tid)["available_actions"]
    assert tid not in [t["id"] for t in S.get_my_tasks(A["worker"])["to_review"]]
    with pytest.raises(PermissionDenied, match="before it was reassigned"):
        review(A, tid, "pass", who="worker")
    assert review(A, tid, "pass", who="owner")["status"] == "completed"


def test_managing_a_running_task_is_not_working_on_it(A):
    """An edit during the run is also logged with the status 'running'; it must not disqualify the reviewer."""
    tid = mk(A, reviewer_agent="duet")["id"]
    start(A, tid)
    S.update_task(A["duet"], tid, get(A, tid)["version"], TaskFields(next_action="look at the tests"))
    submit(A, tid)
    assert "_workers" not in S.get_task(A["duet"], tid)
    assert review(A, tid, "pass", who="duet")["status"] == "completed"


def test_summary_hides_tasks_the_caller_cannot_open(A):
    hidden = mk(A, who="dot", title="private", project=None, category="learning", owner_agent=None, assigned_to=None,
                reviewer_agent=None)["id"]
    tid = mk(A, dependency_ids=[hidden])["id"]
    mk(A, who="dot", title="private child", project=None, category="learning", owner_agent=None, assigned_to=None,
       reviewer_agent=None, parent_task_id=tid)
    s = S.get_task_summary(A["chatgpt"], tid)
    assert s["dependencies"] == [{"id": hidden, "title": None, "status": None}] and s["subtasks"] == []
    s = S.get_task_summary(A["owner"], tid)
    assert s["dependencies"][0]["title"] == "private" and s["subtasks"][0]["title"] == "private child"


def test_a_retry_must_be_the_same_request(A):
    a = mk(A, idempotency_key="k9")
    for change in (dict(requires_human_approval=True), dict(acceptance_criteria=[]), dict(assigned_to="codex")):
        with pytest.raises(IdempotencyConflict):
            mk(A, idempotency_key="k9", **change)
    # an edit in between does not turn an honest retry into a conflict
    S.update_task(A["duet"], a["id"], a["version"], TaskFields(title="Better title"))
    assert mk(A, idempotency_key="k9")["idempotent_replay"]


def test_no_row_limit_before_the_permission_filter(A):
    mine = mk(A)["id"]
    with database.write_tx() as c:
        c.executemany("INSERT INTO tasks (id, title, priority, status, created_by, created_at, updated_at) "
                      "VALUES (?, 'x', 'P2', 'draft', 'dot', '2099', '2099')", [(f"T{i}",) for i in range(5001)])
    assert [t["id"] for t in S.list_tasks(A["chatgpt"])["items"]] == [mine]


def test_repeating_criteria_without_the_default_is_no_change(A):
    tid = mk(A)["id"]
    to_review(A, tid)
    same = [{k: v for k, v in c.items() if k != "required" or not v} for c in get(A, tid)["acceptance_criteria"]]
    S.update_task(A["duet"], tid, get(A, tid)["version"], TaskFields(acceptance_criteria=same, priority="P0"))
    assert all("required" in c for c in get(A, tid)["acceptance_criteria"])

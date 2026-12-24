"""Concurrency & reliability: atomic claim, idempotent create, stale writes, lease expiry, restart."""
import threading

import pytest

from taskos import config, database, service as S
from taskos.errors import InvalidTransition, PermissionDenied, TaskError, VersionConflict
from taskos.models import TaskCreate, TaskFields


def task(A, **kw):
    return S.create_task(A["chatgpt"], TaskCreate(title="race", project="demo-app", **kw))["id"]


def parallel(n, fn):
    results, barrier = [], threading.Barrier(n)

    def w(i):
        barrier.wait()
        try:
            results.append(("ok", fn(i)))
        except TaskError as e:
            results.append((e.code, None))
    ts = [threading.Thread(target=w, args=(i,)) for i in range(n)]
    [t.start() for t in ts]; [t.join() for t in ts]
    return results


def test_two_agents_claim_same_task_only_one_wins(A):
    for _ in range(5):
        tid = task(A)
        res = parallel(2, lambda i: S.claim_task(A[["worker", "codex"][i]], tid, 1))
        codes = [r[0] for r in res]
        assert codes.count("ok") == 1, res
        assert set(codes) - {"ok"} <= {"VERSION_CONFLICT", "PERMISSION_DENIED", "INVALID_TRANSITION"}
        t = S.get_task(A["owner"], tid)
        assert t["status"] == "claimed" and t["claimed_by"] in ("worker", "codex") and t["version"] == 2


def test_many_claimers_one_winner(A):
    tid = task(A)
    res = parallel(8, lambda i: S.claim_task(A["worker" if i % 2 else "codex"], tid, 1))
    assert [r[0] for r in res].count("ok") == 1


def test_concurrent_idempotent_create(A):
    res = parallel(8, lambda i: S.create_task(A["chatgpt"], TaskCreate(
        title="same", project="demo-app", idempotency_key="dup-1")))
    ids = {r[1]["id"] for r in res if r[0] == "ok"}
    assert len(ids) == 1 and all(r[0] == "ok" for r in res)
    assert S.list_tasks(A["owner"], search="same")["total"] == 1


def test_stale_concurrent_updates_no_silent_overwrite(A):
    tid = task(A)
    res = parallel(2, lambda i: S.update_task(A[["owner", "duet"][i]], tid, 1, TaskFields(title=f"title-{i}")))
    assert sorted(r[0] for r in res) == ["VERSION_CONFLICT", "ok"]
    t = S.get_task(A["owner"], tid)
    assert t["version"] == 2 and t["title"] in ("title-0", "title-1")
    events = [e for e in S.get_task_history(A["owner"], tid)["events"] if e["action"] == "update"]
    assert len(events) == 1


def _expire(tid):
    with database.write_tx() as c:
        c.execute("UPDATE tasks SET lease_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (tid,))


def test_lease_expiry_marks_stalled_and_requires_confirmation(A):
    tid = task(A)
    t = S.claim_task(A["worker"], tid, 1); t = S.start_task(A["worker"], tid, t["version"])
    _expire(tid)
    t = S.get_task(A["owner"], tid)
    assert t["status"] == "stalled" and t["claimed_by"] == "worker" and "may still be running" in t["blocker"]
    with pytest.raises(PermissionDenied):                  # nobody else can claim a stalled task
        S.claim_task(A["codex"], tid, t["version"])
    with pytest.raises(InvalidTransition, match="confirm_previous_executor_stopped"):
        S.reassign_task(A["duet"], tid, t["version"], "stuck", assigned_to="codex")
    # original executor comes back and renews -> resumes running
    r = S.renew_lease(A["worker"], tid)
    assert r["status"] == "running"
    _expire(tid)
    t = S.get_task(A["owner"], tid)
    r = S.reassign_task(A["duet"], tid, t["version"], "worker confirmed dead", assigned_to="codex",
                        confirm_previous_executor_stopped=True)
    assert r["status"] == "pending"
    assert S.claim_task(A["codex"], tid, r["version"])["status"] == "claimed"


def test_max_runtime_marks_stalled(A):
    tid = task(A, max_runtime_seconds=60)
    t = S.claim_task(A["worker"], tid, 1); S.start_task(A["worker"], tid, t["version"])
    with database.write_tx() as c:
        c.execute("UPDATE tasks SET started_at='2000-01-01T00:00:00Z' WHERE id=?", (tid,))
    assert S.get_task(A["owner"], tid)["status"] == "stalled"


def test_restart_keeps_state(A, tmp_path):
    tid = task(A)
    S.claim_task(A["worker"], tid, 1)
    # simulate restart: drop cached settings, re-run migrations against the same file
    config.set_paths(config.DATA_DIR, config.CONFIG_FILE)
    assert database.migrate() == []
    A2 = config.load_settings().agents
    t = S.get_task(A2["owner"], tid)
    assert t["status"] == "claimed" and t["claimed_by"] == "worker" and t["version"] == 2

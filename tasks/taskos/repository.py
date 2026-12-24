"""SQL for tasks, events and audit. Callers pass an open connection (inside a transaction for writes).
No business rules here; agents never reach SQL directly."""
from __future__ import annotations

import secrets
import sqlite3

from taskos.database import dumps, loads, now_iso
from taskos.errors import NotFound, VersionConflict

JSON_FIELDS = {"tags": [], "dependency_ids": [], "objectives": [], "non_goals": [], "constraints": [],
               "acceptance_criteria": [], "memory_refs": [], "artifacts": [], "evidence": [],
               "result": None, "last_review": None}
BOOL_FIELDS = {"requires_human_approval", "allow_self_review"}
COMPACT = ["id", "title", "status", "priority", "project", "category", "owner_agent", "assigned_to",
           "claimed_by", "reviewer_agent", "due_at", "updated_at", "version", "next_action", "blocker"]


def new_task_id() -> str:
    from datetime import datetime, timezone
    return f"T{datetime.now(timezone.utc):%Y%m%d}-{secrets.token_hex(3)}"


def row_to_task(r: sqlite3.Row) -> dict:
    t = dict(r)
    for k, default in JSON_FIELDS.items():
        t[k] = loads(t.get(k), default)
    for k in BOOL_FIELDS:
        t[k] = bool(t.get(k))
    return t


def encode(fields: dict) -> dict:
    out = {}
    for k, v in fields.items():
        if k in JSON_FIELDS:
            out[k] = dumps(v)
        elif k in BOOL_FIELDS:
            out[k] = 1 if v else 0
        else:
            out[k] = v
    return out


def get(c, task_id: str) -> dict:
    r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not r:
        raise NotFound(f"task {task_id} not found")
    return add_workers(c, [row_to_task(r)])[0]


def find_idempotent(c, created_by: str, key: str) -> dict | None:
    r = c.execute("SELECT * FROM tasks WHERE created_by=? AND idempotency_key=?", (created_by, key)).fetchone()
    return row_to_task(r) if r else None


def insert(c, fields: dict) -> None:
    enc = encode(fields)
    cols = ",".join(enc)
    c.execute(f"INSERT INTO tasks ({cols}) VALUES ({','.join('?' * len(enc))})", list(enc.values()))


def cas_update(c, task_id: str, expected_version: int, fields: dict) -> int:
    """Compare-and-swap: only applies if the row is still at expected_version. Returns the new version."""
    enc = encode(fields)
    enc["updated_at"] = enc.get("updated_at") or now_iso()
    sets = ",".join(f"{k}=?" for k in enc)
    cur = c.execute(f"UPDATE tasks SET {sets}, version=version+1 WHERE id=? AND version=?",
                    [*enc.values(), task_id, expected_version])
    if cur.rowcount != 1:
        current = c.execute("SELECT version, status, updated_at FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not current:
            raise NotFound(f"task {task_id} not found")
        raise VersionConflict(
            f"task {task_id} is at version {current['version']} (status {current['status']}, updated "
            f"{current['updated_at']}); you sent expected_version={expected_version}. Re-read with get_task and retry.",
            current_version=current["version"], status=current["status"])
    return expected_version + 1


def add_event(c, task_id: str, actor: str, action: str, from_status: str | None, to_status: str | None,
              version: int | None, detail: dict | None = None) -> None:
    c.execute("INSERT INTO task_events (task_id, ts, actor, action, from_status, to_status, version, detail) "
              "VALUES (?,?,?,?,?,?,?,?)",
              (task_id, now_iso(), actor, action, from_status, to_status, version, dumps(detail or {})))


def events(c, task_id: str, limit: int = 200) -> list[dict]:
    rows = c.execute("SELECT * FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT ?", (task_id, limit))
    out = []
    for r in rows:
        e = dict(r)
        e["detail"] = loads(e["detail"], {})
        out.append(e)
    return list(reversed(out))


def recent_events(c, limit: int = 30) -> list[dict]:
    rows = c.execute("SELECT e.*, t.title FROM task_events e JOIN tasks t ON t.id=e.task_id "
                     "ORDER BY e.id DESC LIMIT ?", (limit,))
    return [{**dict(r), "detail": loads(r["detail"], {})} for r in rows]


def audit(c, actor, client, channel, operation, task_id, ok, error_code=None, detail="") -> None:
    c.execute("INSERT INTO audit_log (ts, actor, client, channel, operation, task_id, ok, error_code, detail) "
              "VALUES (?,?,?,?,?,?,?,?,?)",
              (now_iso(), actor, client, channel, operation, task_id, 1 if ok else 0, error_code, (detail or "")[:500]))


def add_workers(c, tasks: list[dict]) -> list[dict]:
    """Add `_workers`: everyone who has started, reported on or submitted the task, not only the current executor.

    Used by the review rules. Being named in another event (a manager's edit during the run) is not work.
    """
    if tasks:
        found: dict[str, set] = {}
        for r in c.execute("SELECT DISTINCT task_id, actor FROM task_events WHERE action IN ('start','progress','submit') "
                           "AND task_id IN (SELECT value FROM json_each(?))", (dumps([t["id"] for t in tasks]),)):
            found.setdefault(r["task_id"], set()).add(r["actor"])
        for t in tasks:
            t["_workers"] = found.get(t["id"], set())
    return tasks


def query(c, where: list[str], params: list, order: str) -> list[dict]:
    sql = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY {order}"
    tasks = [row_to_task(r) for r in c.execute(sql, params)]
    add_workers(c, [t for t in tasks if t["status"] in ("review", "awaiting_approval")])
    return tasks

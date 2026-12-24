"""SQLite access: connections, migrations, write transactions.

Every write runs inside `BEGIN IMMEDIATE`, so SQLite serialises writers and a read-check-write
sequence (version check, status check, claim) is atomic. WAL mode lets readers run concurrently.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from taskos import config

MIGRATIONS = Path(__file__).parent / "migrations"


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def now_iso() -> str:
    return iso(utcnow())


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def plus(seconds: int) -> str:
    return iso(utcnow() + timedelta(seconds=seconds))


def connect() -> sqlite3.Connection:
    path = config.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=10000")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


@contextmanager
def write_tx():
    """Exclusive-writer transaction. Commits on success, rolls back on any exception."""
    c = connect()
    try:
        c.execute("BEGIN IMMEDIATE")
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    finally:
        c.close()


@contextmanager
def read():
    c = connect()
    try:
        yield c
    finally:
        c.close()


def migrate() -> list[str]:
    """Apply pending migrations in filename order. Idempotent."""
    applied_now = []
    c = connect()
    try:
        c.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        done = {r[0] for r in c.execute("SELECT name FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            c.execute("BEGIN IMMEDIATE")
            try:
                for stmt in [s.strip() for s in f.read_text().split(";") if s.strip()]:
                    if all(line.strip().startswith("--") or not line.strip() for line in stmt.splitlines()):
                        continue
                    c.execute(stmt)
                c.execute("INSERT INTO schema_migrations VALUES (?, ?)", (f.name, now_iso()))
                c.execute("COMMIT")
                applied_now.append(f.name)
            except BaseException:
                c.execute("ROLLBACK")
                raise
    finally:
        c.close()
    return applied_now


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def loads(s, default=None):
    if s is None:
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default

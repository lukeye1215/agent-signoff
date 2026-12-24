-- Task OS schema v1. All timestamps are UTC ISO-8601 strings ("2026-12-03T12:00:00Z").
CREATE TABLE tasks (
    id                      TEXT PRIMARY KEY,
    title                   TEXT NOT NULL,
    description             TEXT NOT NULL DEFAULT '',
    category                TEXT,
    project                 TEXT,
    priority                TEXT NOT NULL CHECK (priority IN ('P0','P1','P2','P3')),
    status                  TEXT NOT NULL,
    tags                    TEXT NOT NULL DEFAULT '[]',
    created_by              TEXT NOT NULL,
    owner_agent             TEXT,
    assigned_to             TEXT,
    claimed_by              TEXT,
    reviewer_agent          TEXT,
    parent_task_id          TEXT REFERENCES tasks(id),
    dependency_ids          TEXT NOT NULL DEFAULT '[]',
    objectives              TEXT NOT NULL DEFAULT '[]',
    non_goals               TEXT NOT NULL DEFAULT '[]',
    constraints             TEXT NOT NULL DEFAULT '[]',
    acceptance_criteria     TEXT NOT NULL DEFAULT '[]',
    memory_refs             TEXT NOT NULL DEFAULT '[]',
    max_retries             INTEGER NOT NULL DEFAULT 2,
    retry_count             INTEGER NOT NULL DEFAULT 0,
    max_runtime_seconds     INTEGER,
    budget                  TEXT,
    requires_human_approval INTEGER NOT NULL DEFAULT 0,
    allow_self_review       INTEGER NOT NULL DEFAULT 0,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    due_at                  TEXT,
    claimed_at              TEXT,
    started_at              TEXT,
    completed_at            TEXT,
    lease_expires_at        TEXT,
    stalled_from            TEXT,
    version                 INTEGER NOT NULL DEFAULT 1,
    idempotency_key         TEXT,
    progress                INTEGER,
    progress_summary        TEXT,
    next_action             TEXT,
    blocker                 TEXT,
    result_summary          TEXT,
    result                  TEXT,          -- JSON: implementation, commits, test_report, unfinished
    artifacts               TEXT NOT NULL DEFAULT '[]',
    evidence                TEXT NOT NULL DEFAULT '[]',
    last_review             TEXT,          -- JSON of the latest review
    error_message           TEXT,
    cancel_reason           TEXT
);
CREATE UNIQUE INDEX tasks_idem ON tasks(created_by, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX tasks_status ON tasks(status);
CREATE INDEX tasks_assigned ON tasks(assigned_to);
CREATE INDEX tasks_claimed ON tasks(claimed_by);
CREATE INDEX tasks_reviewer ON tasks(reviewer_agent);
CREATE INDEX tasks_project ON tasks(project);
CREATE INDEX tasks_updated ON tasks(updated_at);

-- Domain history of each task (what happened). Append-only.
CREATE TABLE task_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks(id),
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    from_status TEXT,
    to_status   TEXT,
    version     INTEGER,
    detail      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX events_task ON task_events(task_id, id);
CREATE INDEX events_ts ON task_events(ts);

-- Security audit of every call (who tried what, allowed or not). Append-only.
CREATE TABLE audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    actor       TEXT,
    client      TEXT,
    channel     TEXT NOT NULL,
    operation   TEXT NOT NULL,
    task_id     TEXT,
    ok          INTEGER NOT NULL,
    error_code  TEXT,
    detail      TEXT
);
CREATE INDEX audit_ts ON audit_log(ts);
CREATE INDEX audit_actor ON audit_log(actor, ts);

-- Dashboard sessions (owner login). Only hashes are stored.
CREATE TABLE sessions (
    session_hash TEXT PRIMARY KEY,
    actor        TEXT NOT NULL,
    csrf_token   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL
);

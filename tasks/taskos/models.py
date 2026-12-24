"""Validated input shapes (Pydantic). Shared by MCP tools and REST."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SLUG = r"^[a-z0-9][a-z0-9_.-]{0,63}$"
AGENT = r"^[a-z0-9][a-z0-9_.-]{0,63}$"
MEMORY_ID = r"^(MEMORY|(global|domains|projects|events)(/[a-z0-9][a-z0-9_.-]{0,63}){1,4})$"
TASK_ID = r"^T[0-9]{8}-[0-9a-f]{6}$"
Priority = Literal["P0", "P1", "P2", "P3"]
ShortText = Field(max_length=2000)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Criterion(Strict):
    id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$", description="Stable id, e.g. 'AC1'")
    description: str = Field(min_length=1, max_length=1000)
    required: bool = True


class EvidenceItem(Strict):
    criterion_id: str | None = Field(None, description="Acceptance criterion this proves (e.g. 'AC1')")
    kind: Literal["test", "commit", "pull_request", "link", "log_excerpt", "screenshot", "note", "review"]
    description: str = Field(min_length=1, max_length=4000)
    ref: str | None = Field(None, max_length=2000, description="commit sha, URL, file path, test name ...")


class Artifact(Strict):
    kind: Literal["file", "link", "commit", "pull_request", "document", "other"]
    ref: str = Field(min_length=1, max_length=2000)
    description: str = Field("", max_length=1000)


class CriterionResult(Strict):
    criterion_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$")
    met: bool
    note: str = Field("", max_length=2000)


def _list_of_text(v, max_items=30, max_len=2000):
    if v is None:
        return []
    if len(v) > max_items:
        raise ValueError(f"at most {max_items} items")
    out = []
    for s in v:
        s = str(s).strip()
        if not s:
            continue
        if len(s) > max_len:
            raise ValueError(f"item longer than {max_len} chars")
        out.append(s)
    return out


class TaskFields(Strict):
    """Editable descriptive fields (no status, no people, no results)."""
    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=20000)
    category: str | None = Field(None, pattern=SLUG)
    project: str | None = Field(None, pattern=SLUG)
    priority: Priority | None = None
    tags: list[str] | None = None
    parent_task_id: str | None = Field(None, pattern=TASK_ID)
    dependency_ids: list[str] | None = None
    objectives: list[str] | None = None
    non_goals: list[str] | None = None
    constraints: list[str] | None = None
    acceptance_criteria: list[Criterion] | None = Field(None, max_length=30)
    memory_refs: list[str] | None = None
    max_retries: int | None = Field(None, ge=0, le=10)
    max_runtime_seconds: int | None = Field(None, ge=60, le=7 * 86400)
    budget: str | None = Field(None, max_length=200)
    requires_human_approval: bool | None = None
    allow_self_review: bool | None = None
    due_at: datetime | None = None
    next_action: str | None = Field(None, max_length=2000)

    @field_validator("tags")
    @classmethod
    def _tags(cls, v):
        v = _list_of_text(v, 20, 40)
        for t in v:
            if not __import__("re").match(r"^[\w.-]{1,40}$", t):
                raise ValueError(f"bad tag {t!r}")
        return v

    @field_validator("objectives", "non_goals", "constraints")
    @classmethod
    def _texts(cls, v):
        return None if v is None else _list_of_text(v)

    @field_validator("dependency_ids")
    @classmethod
    def _deps(cls, v):
        import re
        v = v or []
        if len(v) > 30 or any(not re.match(TASK_ID, d) for d in v):
            raise ValueError("dependency_ids must be task ids like T20261203-a1b2c3 (max 30)")
        return list(dict.fromkeys(v))

    @field_validator("memory_refs")
    @classmethod
    def _mem(cls, v):
        import re
        v = v or []
        if len(v) > 30 or any(not re.match(MEMORY_ID, m) for m in v):
            raise ValueError("memory_refs must be Memory OS ids like 'domains/coding' or 'projects/demo-app'")
        return list(dict.fromkeys(v))

    @field_validator("acceptance_criteria")
    @classmethod
    def _ac(cls, v):
        if v is not None:
            ids = [c.id for c in v]
            if len(ids) != len(set(ids)):
                raise ValueError("acceptance criterion ids must be unique")
        return v


class TaskCreate(TaskFields):
    title: str = Field(min_length=1, max_length=200)
    priority: Priority = "P2"
    owner_agent: str | None = Field(None, pattern=AGENT, description="Manager responsible for the task")
    assigned_to: str | None = Field(None, pattern=AGENT, description="Intended executor (worker)")
    reviewer_agent: str | None = Field(None, pattern=AGENT, description="Who reviews the result")
    idempotency_key: str | None = Field(None, min_length=1, max_length=100,
                                        description="Same key from the same agent never creates a duplicate")
    publish: bool = Field(True, description="True: status pending (claimable). False: status draft.")


class SubmitResult(Strict):
    result_summary: str = Field(min_length=1, max_length=4000)
    implementation: str = Field("", max_length=20000)
    commits: list[str] = Field(default_factory=list, max_length=50)
    pull_requests: list[str] = Field(default_factory=list, max_length=20)
    test_report: str = Field("", max_length=20000)
    artifacts: list[Artifact] = Field(default_factory=list, max_length=50)
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=100)
    unfinished: list[str] = Field(default_factory=list, max_length=30)


class ReviewInput(Strict):
    verdict: Literal["pass", "request_revision", "fail"]
    notes: str = Field(min_length=1, max_length=8000)
    criteria_results: list[CriterionResult] = Field(default_factory=list, max_length=30)
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=50)

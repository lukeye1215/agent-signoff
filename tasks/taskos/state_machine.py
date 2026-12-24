"""The only place that defines which status changes exist. Every status write goes through `transition`."""
from __future__ import annotations

from taskos.errors import InvalidTransition

STATUSES = ["draft", "pending", "claimed", "running", "blocked", "stalled", "review", "revision_required",
            "awaiting_approval", "completed", "failed", "cancelled"]
TERMINAL = {"completed", "cancelled"}
ACTIVE_EXECUTION = {"claimed", "running"}

# (action, from_status) -> to_status. Actions are what services call; agents never send a status.
TRANSITIONS: dict[tuple[str, str], str] = {
    ("publish", "draft"): "pending",
    ("claim", "pending"): "claimed",
    ("claim", "revision_required"): "claimed",
    ("start", "claimed"): "running",
    ("start", "blocked"): "running",          # executor resumes after the blocker is resolved
    ("block", "claimed"): "blocked",
    ("block", "running"): "blocked",
    ("executor_fail", "claimed"): "failed",
    ("executor_fail", "running"): "failed",
    ("executor_fail", "blocked"): "failed",
    ("submit", "running"): "review",
    ("review_pass", "review"): "completed",
    ("review_pass_needs_approval", "review"): "awaiting_approval",
    ("review_revision", "review"): "revision_required",
    ("review_revision_exhausted", "review"): "blocked",
    ("review_fail", "review"): "failed",
    ("approve", "awaiting_approval"): "completed",
    ("reject", "awaiting_approval"): "revision_required",
    ("reject_exhausted", "awaiting_approval"): "blocked",
    ("lease_expired", "claimed"): "stalled",
    ("lease_expired", "running"): "stalled",
    ("resume_claimed", "stalled"): "claimed",  # original executor renews the lease
    ("resume_running", "stalled"): "running",
    ("reassign", "pending"): "pending",
    ("reassign", "claimed"): "pending",
    ("reassign", "blocked"): "pending",
    ("reassign", "stalled"): "pending",
    ("reassign", "revision_required"): "pending",
    ("reassign", "failed"): "pending",         # reopen a failed task for another attempt
    ("reassign", "draft"): "draft",
}
for _s in ["draft", "pending", "claimed", "running", "blocked", "stalled", "review", "revision_required",
           "awaiting_approval", "failed"]:
    TRANSITIONS[("cancel", _s)] = "cancelled"


def transition(action: str, current: str) -> str:
    to = TRANSITIONS.get((action, current))
    if to is None:
        allowed = sorted({a for (a, s) in TRANSITIONS if s == current})
        raise InvalidTransition(f"cannot '{action}' a task in status '{current}'",
                                status=current, allowed_actions=allowed)
    return to


def allowed_actions(current: str) -> list[str]:
    return sorted({a for (a, s) in TRANSITIONS if s == current})

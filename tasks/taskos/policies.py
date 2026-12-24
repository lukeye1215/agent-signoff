"""Who may do what to which task. Pure functions over (agent, task dict). No I/O.

Identity always comes from authentication (never from tool arguments).
"""
from __future__ import annotations

from taskos.config import Agent
from taskos.errors import PermissionDenied

INVOLVED_FIELDS = ("created_by", "owner_agent", "assigned_to", "claimed_by", "reviewer_agent")


def involved(agent: Agent, t: dict) -> bool:
    return any(t.get(f) == agent.name for f in INVOLVED_FIELDS)


def manages(agent: Agent, t: dict) -> bool:
    """Owner, or a manager whose scope covers the task."""
    return agent.is_owner or (agent.has("manager") and agent.in_scope(t.get("project"), t.get("category")))


def can_view(agent: Agent, t: dict) -> bool:
    if agent.is_owner or involved(agent, t) or manages(agent, t):
        return True
    # workers see claimable work in their scope
    return (agent.has("worker") and agent.in_scope(t.get("project"), t.get("category"))
            and t["status"] in ("pending", "revision_required") and t.get("assigned_to") in (None, agent.name))


def require(cond: bool, msg: str, **details) -> None:
    if not cond:
        raise PermissionDenied(msg, **details)


def check_view(agent: Agent, t: dict) -> None:
    require(can_view(agent, t), f"agent '{agent.name}' cannot see task {t['id']}")


def check_create(agent: Agent, project: str | None, category: str | None) -> None:
    require(agent.is_owner or agent.has("requester") or
            (agent.has("manager") and agent.in_scope(project, category)),
            f"agent '{agent.name}' may not create tasks in project={project!r} category={category!r}")


def check_edit(agent: Agent, t: dict, fields: set[str]) -> None:
    if manages(agent, t):
        if not agent.is_owner:
            require("allow_self_review" not in fields, "only the owner may change allow_self_review")
        return
    # the requester may refine its own task until someone has claimed it
    require(t["created_by"] == agent.name and t["status"] in ("draft", "pending"),
            f"agent '{agent.name}' may not edit task {t['id']} (only its creator before claim, its manager, or the owner)")
    require(not ({"allow_self_review"} & fields), "only the owner may change allow_self_review")


def check_publish(agent: Agent, t: dict) -> None:
    require(manages(agent, t) or t["created_by"] == agent.name,
            f"agent '{agent.name}' may not publish task {t['id']}")


def check_claim(agent: Agent, t: dict) -> None:
    require(agent.has("worker"), f"agent '{agent.name}' has no worker role")
    require(agent.is_owner or agent.in_scope(t.get("project"), t.get("category")),
            f"task {t['id']} (project={t.get('project')!r}) is outside agent '{agent.name}' scope")
    if t["status"] == "revision_required":
        require(agent.name in (t.get("claimed_by"), t.get("assigned_to")),
                f"revision of task {t['id']} belongs to '{t.get('claimed_by') or t.get('assigned_to')}'")
    else:
        require(t.get("assigned_to") in (None, agent.name),
                f"task {t['id']} is reserved for '{t.get('assigned_to')}'")


def check_executor(agent: Agent, t: dict) -> None:
    require(t.get("claimed_by") == agent.name,
            f"only the executor '{t.get('claimed_by')}' may do this on task {t['id']}")


def check_review(agent: Agent, t: dict) -> None:
    designated = t.get("reviewer_agent")
    if designated:
        ok = agent.name == designated or agent.is_owner
    else:
        ok = agent.is_owner or (agent.has("manager") and t.get("owner_agent") == agent.name and manages(agent, t))
    require(ok, f"agent '{agent.name}' is not the reviewer of task {t['id']} (reviewer: {designated or 'owner_agent/owner'})")
    if not t.get("allow_self_review"):
        require(agent.name != t.get("claimed_by"),
                f"independent review required: executor '{agent.name}' cannot review its own work")
        require(agent.is_owner or agent.name not in t["_workers"],
                f"independent review required: '{agent.name}' worked on task {t['id']} before it was reassigned")


def check_approve(agent: Agent, t: dict) -> None:
    require(agent.is_owner or (agent.has("approver") and agent.in_scope(t.get("project"), t.get("category"))),
            f"agent '{agent.name}' may not approve tasks (owner/approver only)")
    if not agent.is_owner:
        require(agent.name != t.get("claimed_by") and agent.name not in t["_workers"],
                "an agent that worked on a task cannot approve it")


def check_cancel(agent: Agent, t: dict) -> None:
    if manages(agent, t):
        return
    require(t["created_by"] == agent.name and t["status"] in ("draft", "pending"),
            f"agent '{agent.name}' may not cancel task {t['id']} (creator before claim, manager, or owner)")


def check_reassign(agent: Agent, t: dict) -> None:
    require(manages(agent, t), f"agent '{agent.name}' may not reassign task {t['id']} (manager in scope or owner)")

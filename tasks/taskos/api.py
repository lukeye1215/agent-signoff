"""REST API (FastAPI) for the dashboard and a future Agent Runner. Same service layer as MCP.

Auth: `Authorization: Bearer <token>` (static agent token or OAuth access token) or the owner's dashboard
session cookie. Cookie-authenticated writes must send the session's CSRF token in `X-CSRF-Token`.
"""

import hmac
import os
from typing import Literal

from fastapi import Body, Depends, FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from taskos import auth, config, service as S
from taskos.errors import PermissionDenied, TaskError, Unauthenticated
from taskos.models import ReviewInput, SubmitResult, TaskCreate, TaskFields

PUBLIC_URL = os.environ.get("TASKOS_PUBLIC_URL", "http://127.0.0.1:8781").rstrip("/")
SECURE_COOKIE = PUBLIC_URL.startswith("https://")


class Ctx:
    def __init__(self, agent, client, channel):
        self.agent, self.client, self.channel = agent, client, channel

    def run(self, op, task_id, fn, *a, **kw):
        return S.run(self.agent, self.channel, self.client, op, task_id, fn, *a, **kw)


def build(provider: auth.MemoryAuth) -> FastAPI:
    api = FastAPI(title="Task OS", version="0.1.2", docs_url=None, redoc_url=None, openapi_url=None)

    @api.exception_handler(TaskError)
    async def _task_error(_, e: TaskError):
        return JSONResponse(e.to_dict(), status_code=e.http_status)

    async def ctx(request: Request) -> Ctx:
        authz = request.headers.get("authorization", "")
        if authz.lower().startswith("bearer "):
            tok = await provider.verify_token(authz[7:].strip())
            agent = config.load_settings().agent((tok.claims or {}).get("agent")) if tok else None
            if not agent:
                raise Unauthenticated("invalid or expired token")
            return Ctx(agent, tok.client_id, "rest")
        sess = auth.load_session(request.cookies.get(auth.SESSION_COOKIE))
        if not sess:
            raise Unauthenticated("login required")
        actor, csrf = sess
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            sent = request.headers.get("x-csrf-token", "")
            if not hmac.compare_digest(sent, csrf):
                raise PermissionDenied("missing or invalid CSRF token")
        agent = config.load_settings().agent(actor)
        if not agent:
            raise Unauthenticated("session agent no longer exists")
        return Ctx(agent, "dashboard", "web")

    # ---------------------------------------------------------------- session
    class Login(BaseModel):
        password: str = Field(min_length=1, max_length=200)

    @api.post("/login")
    async def login(body: Login, response: Response):
        owners = [a for a in config.load_settings().agents.values() if a.is_owner]
        if not owners:
            raise PermissionDenied("no owner agent configured")
        if auth.throttle.blocked():
            return JSONResponse({"error": "RATE_LIMITED", "message": "too many attempts, wait 15 minutes"}, 429)
        if not auth.check_owner_password(body.password):
            auth.throttle.fail()
            auth._audit("owner", "dashboard_login", False, "wrong password")
            raise Unauthenticated("wrong password")
        sid, csrf = auth.create_session(owners[0].name)
        auth._audit(owners[0].name, "dashboard_login", True, "")
        response.set_cookie(auth.SESSION_COOKIE, sid, max_age=auth.SESSION_TTL, httponly=True, secure=SECURE_COOKIE,
                            samesite="strict", path="/")
        return {"actor": owners[0].name, "csrf_token": csrf}

    @api.post("/logout")
    async def logout(request: Request, response: Response):
        auth.delete_session(request.cookies.get(auth.SESSION_COOKIE))
        response.delete_cookie(auth.SESSION_COOKIE, path="/")
        return {"ok": True}

    @api.get("/session")
    async def session(request: Request):
        sess = auth.load_session(request.cookies.get(auth.SESSION_COOKIE))
        if not sess:
            raise Unauthenticated("login required")
        a = config.load_settings().agent(sess[0])
        return {"actor": sess[0], "roles": sorted(a.roles) if a else [], "csrf_token": sess[1]}

    # ---------------------------------------------------------------- tasks
    @api.get("/tasks")
    def list_tasks(c: Ctx = Depends(ctx), status: list[str] | None = Query(None), owner_agent: str | None = None,
                   assigned_to: str | None = None, claimed_by: str | None = None, reviewer_agent: str | None = None,
                   created_by: str | None = None, project: str | None = None, category: str | None = None,
                   priority: list[str] | None = Query(None), due_before: str | None = None,
                   updated_after: str | None = None, search: str | None = None,
                   sort: Literal["updated", "created", "priority", "due"] = "updated",
                   limit: int = Query(20, ge=1, le=200), offset: int = Query(0, ge=0)):
        return c.run("list_tasks", None, S.list_tasks, status, owner_agent, assigned_to, claimed_by, reviewer_agent,
                     created_by, project, category, priority, due_before, updated_after, search, sort, limit, offset)

    @api.post("/tasks", status_code=201)
    def create(task: TaskCreate, c: Ctx = Depends(ctx)):
        return c.run("create_task", None, S.create_task, task)

    @api.get("/tasks/{task_id}")
    def get(task_id: str, c: Ctx = Depends(ctx)):
        return c.run("get_task", task_id, S.get_task, task_id)

    class Patch(BaseModel):
        expected_version: int
        changes: TaskFields

    @api.patch("/tasks/{task_id}")
    def patch(task_id: str, body: Patch, c: Ctx = Depends(ctx)):
        return c.run("update_task", task_id, S.update_task, task_id, body.expected_version, body.changes)

    class V(BaseModel):
        expected_version: int

    class ClaimBody(V):
        lease_seconds: int = 1800

    @api.post("/tasks/{task_id}/publish")
    def publish(task_id: str, b: V, c: Ctx = Depends(ctx)):
        return c.run("publish_task", task_id, S.publish_task, task_id, b.expected_version)

    @api.post("/tasks/{task_id}/claim")
    def claim(task_id: str, b: ClaimBody, c: Ctx = Depends(ctx)):
        return c.run("claim_task", task_id, S.claim_task, task_id, b.expected_version, b.lease_seconds)

    @api.post("/tasks/{task_id}/start")
    def start(task_id: str, b: V, c: Ctx = Depends(ctx)):
        return c.run("start_task", task_id, S.start_task, task_id, b.expected_version)

    class Progress(BaseModel):
        summary: str
        completed_items: list[str] | None = None
        next_action: str | None = None
        blocker: str | None = None
        progress: int | None = None
        state: Literal["running", "blocked", "failed"] = "running"
        error_message: str | None = None
        expected_version: int | None = None

    @api.post("/tasks/{task_id}/progress")
    def progress(task_id: str, b: Progress, c: Ctx = Depends(ctx)):
        return c.run("report_progress", task_id, S.report_progress, task_id, b.summary, b.completed_items,
                     b.next_action, b.blocker, b.progress, b.state, b.error_message, b.expected_version)

    class Renew(BaseModel):
        lease_seconds: int = 1800
        expected_version: int | None = None

    @api.post("/tasks/{task_id}/renew")
    def renew(task_id: str, b: Renew, c: Ctx = Depends(ctx)):
        return c.run("renew_lease", task_id, S.renew_lease, task_id, b.lease_seconds, b.expected_version)

    class Submit(V):
        result: SubmitResult

    @api.post("/tasks/{task_id}/submit")
    def submit(task_id: str, b: Submit, c: Ctx = Depends(ctx)):
        return c.run("submit_result", task_id, S.submit_result, task_id, b.expected_version, b.result)

    class Review(V):
        review: ReviewInput

    @api.post("/tasks/{task_id}/review")
    def review(task_id: str, b: Review, c: Ctx = Depends(ctx)):
        return c.run("review_task", task_id, S.review_task, task_id, b.expected_version, b.review)

    class Approve(V):
        decision: Literal["approve", "reject"] = "approve"
        notes: str = ""

    @api.post("/tasks/{task_id}/approve")
    def approve(task_id: str, b: Approve, c: Ctx = Depends(ctx)):
        return c.run("approve_task", task_id, S.approve_task, task_id, b.expected_version, b.decision, b.notes)

    class Cancel(V):
        reason: str

    @api.post("/tasks/{task_id}/cancel")
    def cancel(task_id: str, b: Cancel, c: Ctx = Depends(ctx)):
        return c.run("cancel_task", task_id, S.cancel_task, task_id, b.expected_version, b.reason)

    class Reassign(V):
        reason: str
        assigned_to: str | None = None
        reviewer_agent: str | None = None
        owner_agent: str | None = None
        clear_assignee: bool = False
        confirm_previous_executor_stopped: bool = False

    @api.post("/tasks/{task_id}/reassign")
    def reassign(task_id: str, b: Reassign, c: Ctx = Depends(ctx)):
        return c.run("reassign_task", task_id, S.reassign_task, task_id, b.expected_version, b.reason, b.assigned_to,
                     b.reviewer_agent, b.owner_agent, b.clear_assignee, b.confirm_previous_executor_stopped)

    @api.get("/tasks/{task_id}/history")
    def history(task_id: str, c: Ctx = Depends(ctx)):
        return c.run("get_task_history", task_id, S.get_task_history, task_id)

    @api.get("/tasks/{task_id}/summary")
    def summary(task_id: str, c: Ctx = Depends(ctx)):
        return c.run("get_task_summary", task_id, S.get_task_summary, task_id)

    @api.get("/me/tasks")
    def my_tasks(c: Ctx = Depends(ctx)):
        return c.run("get_my_tasks", None, S.get_my_tasks)

    @api.get("/dashboard")
    def dashboard(c: Ctx = Depends(ctx)):
        return c.run("get_dashboard_summary", None, S.get_dashboard_summary)

    @api.get("/agents")
    def agents(c: Ctx = Depends(ctx)):
        return c.run("list_agents", None, S.list_agents)

    return api

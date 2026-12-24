"""Web E2E with Playwright (Chromium): login, create, list, kanban, detail, result display, review, approval,
mobile layout, dark mode. Worker steps go through the REST API with the worker's own token."""
import httpx
import pytest

from taskos import auth, config
from tests.conftest import TOKENS, write_config
from tests.server import Server

pw_sync = pytest.importorskip("playwright.sync_api")
PW = "owner password for e2e"
import os
from pathlib import Path
SHOTS = Path(os.environ.get("TASKOS_SHOTS", "/tmp")); SHOTS.mkdir(parents=True, exist_ok=True)


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("e2e")
    cfg = tmp / "agents.yaml"
    write_config(cfg)
    config.set_paths(tmp / "data", cfg)
    auth.set_owner_password(PW)
    s = Server(tmp, cfg).start()
    yield s
    s.stop()


@pytest.fixture(scope="module")
def browser():
    with pw_sync.sync_playwright() as p:
        b = p.chromium.launch(channel=os.environ.get("TASKOS_BROWSER_CHANNEL"))  # e.g. "chrome"
        yield b
        b.close()


def worker_api(srv, method, path, **kw):
    r = httpx.request(method, srv.base + "/api" + path, headers={"Authorization": f"Bearer {TOKENS['worker']}"}, **kw)
    assert r.status_code < 300, r.text
    return r.json()


def test_dashboard_flow(srv, browser):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if "Content Security Policy" in m.text else None)
    page.goto(srv.base + "/")
    page.fill("#pw", "wrong")
    page.click("button[type=submit]")
    page.wait_for_selector("text=wrong password")
    page.fill("#pw", PW)
    page.click("button[type=submit]")
    page.wait_for_selector("h1:has-text('Overview')")

    # create via UI
    page.click("nav a[data-r=new]")
    page.fill("input[name=title]", "E2E: weekly report page")
    page.fill("textarea[name=description]", "List the week's entries")
    page.fill("input[name=project]", "demo-app")
    page.fill("textarea[name=acceptance_criteria]", "The page lists all entries\nIt has unit tests")
    page.fill("textarea[name=memory_refs]", "domains/snowboard")
    page.check("input[name=requires_human_approval]")
    page.select_option("select[name=assigned_to]", "worker")
    page.select_option("select[name=reviewer_agent]", "owner")
    page.click("button:has-text('Create task')")
    page.wait_for_selector("h1:has-text('E2E: weekly report page')")
    tid = page.url.rsplit("/", 1)[-1]
    assert page.locator("text=Ready to claim").first.is_visible()
    assert page.locator("text=domains/snowboard").is_visible()

    # worker executes through its own credential
    t = worker_api(srv, "POST", f"/tasks/{tid}/claim", json={"expected_version": 1})
    t = worker_api(srv, "POST", f"/tasks/{tid}/start", json={"expected_version": t["version"]})
    worker_api(srv, "POST", f"/tasks/{tid}/submit", json={"expected_version": t["version"], "result": {
        "result_summary": "Report page implemented", "commits": ["e2ec0mm1t"], "test_report": "8 passed",
        "evidence": [{"criterion_id": "AC1", "kind": "screenshot", "description": "screenshot of the list"},
                     {"criterion_id": "AC2", "kind": "test", "description": "pytest 8 passed"}]}})

    # list + search
    page.goto(srv.base + "/#/tasks?search=E2E")
    page.wait_for_selector("#task-table")
    assert page.locator("#task-table a", has_text="E2E: weekly report page").is_visible()

    # kanban: in the In review column
    page.goto(srv.base + "/#/kanban")
    page.wait_for_selector("[data-col='In review'] .kcard")
    assert page.locator("[data-col='In review'] .kcard", has_text="E2E").count() == 1

    # detail shows result + evidence; owner reviews (pass) then approves
    page.goto(srv.base + f"/#/task/{tid}")
    page.wait_for_selector("#result >> text=e2ec0mm1t")
    assert page.locator("#result pre", has_text="8 passed").is_visible()
    page.click("button:text-is('Review')")
    page.check("input[name=ac_AC1]"); page.check("input[name=ac_AC2]")
    page.fill("textarea[name=notes]", "Both criteria checked")
    page.click("button:has-text('Submit review')")
    page.wait_for_selector(".chip:has-text('Awaiting approval')")
    page.click("button:has-text('Human approval')")
    page.click("button:has-text('Submit decision')")
    page.wait_for_selector(".chip:has-text('Completed')")
    assert page.locator(".timeline >> text=Approval").count() >= 1

    # agents page never claims "online"
    page.goto(srv.base + "/#/agents")
    page.wait_for_selector("#agents-table")
    assert page.locator("text=Unknown (no heartbeat)").count() >= 1

    # dark mode toggle
    page.click("#theme")
    assert page.evaluate("document.documentElement.dataset.theme") in ("dark", "light")
    assert not errors, errors
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(srv.base + f"/#/task/{tid}"); page.wait_for_selector(".chip:has-text('Completed')")
    page.screenshot(path=str(SHOTS / "detail-dark.png"), full_page=False)
    page.goto(srv.base + "/#/"); page.wait_for_selector("h1:has-text('Overview')")
    page.screenshot(path=str(SHOTS / "home-dark.png"))
    page.close()


def test_owner_raises_the_revision_limit(srv, browser):
    """At the limit only the owner can let work continue, so the dashboard must offer it."""
    page = browser.new_page()
    page.goto(srv.base + "/")
    page.fill("#pw", PW)
    page.click("button[type=submit]")
    page.wait_for_selector("h1:has-text('Overview')")
    page.click("nav a[data-r=new]")
    page.fill("input[name=title]", "E2E: revision limit")
    page.fill("input[name=project]", "demo-app")
    page.fill("textarea[name=acceptance_criteria]", "It works")
    page.fill("input[name=max_retries]", "0")
    page.select_option("select[name=assigned_to]", "worker")
    page.select_option("select[name=reviewer_agent]", "owner")
    page.click("button:has-text('Create task')")
    page.wait_for_selector("h1:has-text('E2E: revision limit')")
    tid = page.url.rsplit("/", 1)[-1]
    t = worker_api(srv, "POST", f"/tasks/{tid}/claim", json={"expected_version": 1})
    t = worker_api(srv, "POST", f"/tasks/{tid}/start", json={"expected_version": t["version"]})
    worker_api(srv, "POST", f"/tasks/{tid}/submit", json={"expected_version": t["version"], "result": {
        "result_summary": "x", "evidence": [{"criterion_id": "AC1", "kind": "note", "description": "x"}]}})
    page.reload()
    page.click("button:text-is('Review')")
    page.select_option("select[name=verdict]", "request_revision")
    page.fill("textarea[name=notes]", "Not yet")
    page.click("button:has-text('Submit review')")
    page.wait_for_selector(".chip:has-text('Blocked')")
    page.click("button:has-text('Edit task')")
    page.fill("input[name=max_retries]", "1")
    page.click("button:has-text('Save changes')")
    page.wait_for_selector("text=1 / 1")
    v = worker_api(srv, "GET", f"/tasks/{tid}")["version"]
    assert worker_api(srv, "POST", f"/tasks/{tid}/start", json={"expected_version": v})["status"] == "running"
    page.close()


def test_mobile_layout(srv, browser):
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
    page = ctx.new_page()
    page.goto(srv.base + "/")
    page.fill("#pw", PW)
    page.click("button[type=submit]")
    page.wait_for_selector("h1:has-text('Overview')")
    for route in ("/#/", "/#/kanban", "/#/tasks", "/#/new", "/#/agents"):
        page.goto(srv.base + route)
        page.wait_for_selector("main h1")
        over = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        assert over <= 1, f"horizontal overflow on {route}: {over}px"
        if route == "/#/kanban":
            page.screenshot(path=str(SHOTS / "kanban-mobile.png"))
    ctx.close()


def test_dashboard_requires_login(srv):
    assert httpx.get(srv.base + "/api/dashboard").status_code == 401


def test_edit_form_sends_only_what_changed(srv, browser):
    owner = {"Authorization": f"Bearer {TOKENS['owner']}"}
    crit = [{"id": "SPEED", "description": "It is fast", "required": False}, {"id": "AC1", "description": "It works", "required": True}]
    r = httpx.post(srv.base + "/api/tasks", headers=owner, json={
        "title": "E2E: criteria", "project": "demo-app", "objectives": ["two\nlines"], "acceptance_criteria": crit})
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    page = browser.new_page()
    page.goto(srv.base + "/")
    page.fill("#pw", PW)
    page.click("button[type=submit]")
    page.wait_for_selector("h1:has-text('Overview')")

    def edit(**fields):
        page.goto(srv.base + f"/#/task/{tid}")
        page.reload()
        page.click("button:has-text('Edit task')")
        for name, value in fields.items():
            page.fill(f"[name={name}]", value)
        with page.expect_response(lambda x: x.request.method == "PATCH") as res:
            page.click("button:has-text('Save changes')")
        assert res.value.status == 200, res.value.text()
        return httpx.get(srv.base + f"/api/tasks/{tid}", headers=owner).json()
    t = edit(title="E2E: new title")
    assert t["title"] == "E2E: new title" and t["acceptance_criteria"] == crit and t["objectives"] == ["two\nlines"]
    t = edit(acceptance_criteria="It is very fast\nIt works\nIt has docs")
    assert t["acceptance_criteria"] == [{**crit[0], "description": "It is very fast"}, crit[1],
                                        {"id": "AC2", "description": "It has docs", "required": True}]
    page.close()

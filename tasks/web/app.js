// Task OS dashboard. Vanilla JS, no build step. All data comes from /api; nothing is mocked.
// Every value is rendered with textContent (never innerHTML) to avoid XSS from task text.
"use strict";

const STATUS_LABEL = {
  draft: "Draft", pending: "Ready to claim", claimed: "Claimed", running: "In progress", blocked: "Blocked", stalled: "Lease expired, check",
  review: "In review", revision_required: "Needs revision", awaiting_approval: "Awaiting approval", completed: "Completed", failed: "Failed",
  cancelled: "Cancelled",
};
const ACTION_ZH = {
  create: "Create", update: "Update", publish: "Publish", claim: "Claim", start: "Start", progress: "Progress",
  renew_lease: "Renew lease", submit: "Submit result", review: "Review", approve: "Approval", cancel: "Cancel", reassign: "Reassign",
  lease_expired: "Lease expired",
};
const KANBAN = [
  ["To do", ["draft", "pending", "revision_required"]],
  ["In progress", ["claimed", "running", "blocked", "stalled"]],
  ["In review", ["review"]],
  ["Awaiting approval", ["awaiting_approval"]],
  ["Completed", ["completed"]],
];
let S = { csrf: null, actor: null, agents: [] };

// ---------------------------------------------------------------- helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $app = () => document.getElementById("app");
function render(...nodes) { const a = $app(); a.replaceChildren(...nodes); window.scrollTo(0, 0); }
function toast(msg) {
  const t = document.getElementById("toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.remove("show"), 3500);
}
const fmt = new Intl.DateTimeFormat("en-GB", { year: "numeric", month: "2-digit",
  day: "2-digit", hour: "2-digit", minute: "2-digit" });
function t(iso) { return iso ? fmt.format(new Date(iso)) : "—"; }
function status(s) { return h("span", { class: `chip st-${s}` }, STATUS_LABEL[s] || s); }
function pri(p) { return h("span", { class: `pri-${p}` }, p); }
function localInput(iso) {
  const d = new Date(iso); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
function lines(v) { return (v || "").split("\n").map(s => s.trim()).filter(Boolean); }
function list(items) {
  if (!items || !items.length) return h("span", { class: "muted" }, "—");
  return h("ul", { class: "plain" }, items.map(i => h("li", {}, typeof i === "string" ? i : JSON.stringify(i))));
}

async function api(path, opts = {}) {
  const o = { method: opts.method || "GET", headers: { "Accept": "application/json" }, credentials: "same-origin" };
  if (opts.body !== undefined) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(opts.body); }
  if (o.method !== "GET" && S.csrf) o.headers["X-CSRF-Token"] = S.csrf;
  const r = await fetch("/api" + path, o);
  let data = null;
  try { data = await r.json(); } catch (_) { data = null; }
  if (r.status === 401 && path !== "/login") { showLogin(); throw new Error("Please sign in"); }
  if (!r.ok) {
    const msg = data && (data.message || (data.detail && JSON.stringify(data.detail))) || r.statusText;
    const err = new Error(`${(data && data.error) || r.status}: ${msg}`); err.data = data; throw err;
  }
  return data;
}
async function act(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg); return r; }
  catch (e) { toast(e.message); throw e; }
}

// ---------------------------------------------------------------- auth
function showLogin(msg) {
  document.getElementById("top").hidden = true;
  const pw = h("input", { type: "password", id: "pw", autocomplete: "current-password", required: true });
  const err = h("p", { class: "err" }, msg || "");
  const form = h("form", { class: "panel login", onsubmit: async (e) => {
      e.preventDefault();
      try {
        const r = await api("/login", { method: "POST", body: { password: pw.value } });
        S.csrf = r.csrf_token; S.actor = r.actor; await boot();
      } catch (x) { err.textContent = x.message.replace(/^\w+: /, ""); }
    } },
    h("h1", {}, "Sign in to Task OS"), h("label", { for: "pw" }, "Owner password"), pw, err,
    h("button", { class: "primary", type: "submit" }, "Sign in"));
  render(form); pw.focus();
}

async function boot() {
  try { const s = await api("/session"); S.csrf = s.csrf_token; S.actor = s.actor; }
  catch (_) { return; }
  document.getElementById("top").hidden = false;
  S.agents = await api("/agents").catch(() => []);
  route();
}

// ---------------------------------------------------------------- pages
async function home() {
  const d = await api("/dashboard");
  const T = d.totals;
  const card = (label, n, href) => h("a", { class: "card", href }, h("div", { class: "muted" }, label),
    h("div", { class: "n" }, n));
  const tasksTable = (rows) => rows.length ? h("div", { class: "table-wrap" }, h("table", {},
    h("tr", {}, h("th", {}, "Task"), h("th", {}, "Status"), h("th", {}, "Priority"), h("th", {}, "Worker"), h("th", {}, "Updated")),
    rows.map(r => h("tr", {}, h("td", {}, h("a", { href: `#/task/${r.id}` }, r.title)), h("td", {}, status(r.status)),
      h("td", {}, pri(r.priority)), h("td", {}, r.claimed_by || r.assigned_to || "—"), h("td", {}, t(r.updated_at))))))
    : h("p", { class: "muted" }, "None");
  const wl = Object.entries(d.workload).filter(([n, w]) => w.executing || w.to_review || w.managing);
  render(
    h("h1", {}, "Overview"),
    h("div", { class: "grid cards" },
      card("To do", T.pending, "#/tasks?status=pending"), card("In progress", T.executing, "#/tasks?status=claimed,running"),
      card("In review", T.review, "#/tasks?status=review"), card("Awaiting approval", T.awaiting_approval, "#/tasks?status=awaiting_approval"),
      card("Blocked / expired", T.blocked, "#/tasks?status=blocked,stalled"), card("Completed", T.completed, "#/tasks?status=completed"),
      card("Failed", T.failed, "#/tasks?status=failed")),
    h("div", { class: "grid two" },
      h("section", {}, h("h2", {}, "Needs my attention"), tasksTable(d.needs_attention)),
      h("section", {}, h("h2", {}, "Recent failures"), tasksTable(d.recent_failures))),
    h("div", { class: "grid two" },
      h("section", {}, h("h2", {}, "Overdue"), tasksTable(d.overdue)),
      h("section", {}, h("h2", {}, "Agent workload"), wl.length ? h("div", { class: "table-wrap" }, h("table", {},
        h("tr", {}, h("th", {}, "Agent"), h("th", {}, "In progress"), h("th", {}, "In review"), h("th", {}, "Managing")),
        wl.map(([n, w]) => h("tr", {}, h("td", {}, n), h("td", {}, w.executing), h("td", {}, w.to_review), h("td", {}, w.managing)))))
        : h("p", { class: "muted" }, "No work in progress"))),
    h("h2", {}, "Recent activity"),
    d.recent_activity.length ? h("ul", { class: "plain timeline" }, d.recent_activity.map(e => h("li", {},
      h("span", { class: "muted" }, t(e.ts) + " "), h("b", {}, e.actor), " ", ACTION_ZH[e.action] || e.action, " ",
      h("a", { href: `#/task/${e.task_id}` }, e.title),
      e.to_status && e.to_status !== e.from_status ? [" → ", status(e.to_status)] : null)))
      : h("p", { class: "muted" }, "No activity yet"));
}

async function kanban() {
  const r = await api("/tasks?limit=200&sort=priority");
  const cols = KANBAN.map(([name, sts]) => {
    const items = r.items.filter(x => sts.includes(x.status));
    return h("section", { class: "col", "data-col": name }, h("h3", {}, name, h("span", { class: "muted" }, items.length)),
      items.map(x => h("a", { class: "kcard", href: `#/task/${x.id}` }, h("div", { class: "t" }, x.title),
        h("div", { class: "row" }, pri(x.priority), status(x.status),
          h("span", { class: "muted" }, x.claimed_by || x.assigned_to || "Unassigned")))));
  });
  render(h("h1", {}, "Board"),
    h("p", { class: "muted" }, "Status only changes through the actions on a task's page. The server checks the state machine and permissions."),
    h("div", { class: "kanban" }, cols),
    r.total > 200 ? h("p", { class: "muted" }, `Showing the first 200 of ${r.total}`) : null);
}

async function tasks(params) {
  const q = new URLSearchParams(params);
  const st = q.get("status");
  const f = {
    search: h("input", { placeholder: "Search title, description or ID", value: q.get("search") || "" }),
    status: h("select", {}, h("option", { value: "" }, "All statuses"),
      Object.entries(STATUS_LABEL).map(([k, v]) => h("option", { value: k, selected: st === k }, v))),
    project: h("input", { placeholder: "Project", value: q.get("project") || "" }),
    agent: h("select", {}, h("option", { value: "" }, "All workers"),
      S.agents.map(a => h("option", { value: a.name, selected: q.get("assigned_to") === a.name }, a.name))),
    priority: h("select", {}, h("option", { value: "" }, "All priorities"),
      ["P0", "P1", "P2", "P3"].map(p => h("option", { value: p, selected: q.get("priority") === p }, p))),
    sort: h("select", {}, [["updated", "Recently updated"], ["created", "Created"], ["priority", "Priority"], ["due", "Due"]]
      .map(([k, v]) => h("option", { value: k, selected: (q.get("sort") || "updated") === k }, v))),
  };
  const offset = parseInt(q.get("offset") || "0", 10), limit = 20;
  const go = (extra = {}) => {
    const p = new URLSearchParams();
    if (f.search.value) p.set("search", f.search.value);
    if (f.status.value) p.set("status", f.status.value); else if (st && st.includes(",")) p.set("status", st);
    if (f.project.value) p.set("project", f.project.value);
    if (f.agent.value) p.set("assigned_to", f.agent.value);
    if (f.priority.value) p.set("priority", f.priority.value);
    p.set("sort", f.sort.value);
    for (const [k, v] of Object.entries(extra)) p.set(k, v);
    location.hash = "#/tasks?" + p.toString();
  };
  Object.values(f).forEach(el => el.addEventListener("change", () => go()));
  f.search.addEventListener("keydown", e => { if (e.key === "Enter") go(); });
  const api_q = new URLSearchParams();
  (st ? st.split(",") : []).forEach(s => api_q.append("status", s));
  for (const k of ["search", "project", "assigned_to", "sort"]) if (q.get(k)) api_q.set(k, q.get(k));
  if (q.get("priority")) api_q.append("priority", q.get("priority"));
  api_q.set("limit", limit); api_q.set("offset", offset);
  const r = await api("/tasks?" + api_q.toString());
  render(h("h1", {}, "Tasks"),
    h("div", { class: "filters" }, f.search, f.status, f.project, f.agent, f.priority, f.sort),
    h("div", { class: "panel table-wrap" }, r.items.length ? h("table", { id: "task-table" },
      h("tr", {}, ["ID", "Title", "Status", "Priority", "Project", "Manager", "Worker", "Review", "Updated"].map(x => h("th", {}, x))),
      r.items.map(x => h("tr", {}, h("td", { class: "muted" }, x.id), h("td", {}, h("a", { href: `#/task/${x.id}` }, x.title)),
        h("td", {}, status(x.status)), h("td", {}, pri(x.priority)), h("td", {}, x.project || x.category || "—"),
        h("td", {}, x.owner_agent || "—"), h("td", {}, x.claimed_by || x.assigned_to || "—"),
        h("td", {}, x.reviewer_agent || "—"), h("td", {}, t(x.updated_at)))))
      : h("p", { class: "muted" }, "No matching tasks")),
    h("div", { class: "pager" },
      h("button", { disabled: offset === 0, onclick: () => go({ offset: Math.max(0, offset - limit) }) }, "Previous"),
      h("span", { class: "muted" }, `${r.total ? offset + 1 : 0}–${Math.min(offset + limit, r.total)} / ${r.total}`),
      h("button", { disabled: offset + limit >= r.total, onclick: () => go({ offset: offset + limit }) }, "Next")));
}

function agentSelect(name, role, value, allowEmpty = true) {
  const opts = S.agents.filter(a => !role || a.roles.includes(role) || a.roles.includes("owner")
    || (role === "reviewer" && a.roles.includes("manager")));
  return h("select", { name }, allowEmpty ? h("option", { value: "" }, "—") : null,
    opts.map(a => h("option", { value: a.name, selected: a.name === value }, a.name)));
}

async function detail(id) {
  const [task, summary, hist] = await Promise.all([api(`/tasks/${id}`), api(`/tasks/${id}/summary`),
    api(`/tasks/${id}/history`)]);
  const A = new Set(task.available_actions);
  const res = task.result || {};
  const dlg = h("div", {});
  const reload = () => detail(id);
  const v = task.version;
  const btn = (label, cls, onclick) => h("button", { class: cls, onclick, type: "button" }, label);
  const actions = h("div", { class: "actions" },
    A.has("publish") && btn("Publish", "primary", () => act(() => api(`/tasks/${id}/publish`, { method: "POST",
      body: { expected_version: v } }), "Published").then(reload)),
    A.has("approve") && btn("Human approval", "primary", () => approveForm(dlg, task, reload)),
    A.has("review") && btn("Review", "primary", () => reviewForm(dlg, task, reload)),
    A.has("update") && btn("Edit task", "", () => editForm(dlg, task, reload)),
    A.has("reassign") && btn("Assign / reassign", "", () => reassignForm(dlg, task, reload)),
    A.has("cancel") && btn("Cancel task", "danger", () => cancelForm(dlg, task, reload)));
  const crit = task.acceptance_criteria.length ? h("table", {}, h("tr", {}, h("th", {}, "ID"), h("th", {}, "Acceptance criteria"),
    h("th", {}, "Required"), h("th", {}, "Last review")), task.acceptance_criteria.map(c => {
      const rr = task.last_review && task.last_review.criteria_results.find(x => x.criterion_id === c.id);
      return h("tr", {}, h("td", {}, c.id), h("td", {}, c.description), h("td", {}, c.required ? "Yes" : "No"),
        h("td", {}, rr ? (rr.met ? "✓ Met" : "✗ Not met") + (rr.note ? ` — ${rr.note}` : "") : "—"));
    })) : h("p", { class: "muted" }, "No acceptance criteria");
  render(
    h("p", {}, h("a", { href: "#/tasks" }, "← Tasks")),
    h("h1", {}, task.title),
    h("div", { class: "row" }, status(task.status), pri(task.priority), h("span", { class: "muted" }, `${task.id} · v${task.version}`)),
    actions, dlg,
    h("div", { class: "grid two" },
      h("section", { class: "panel" }, h("h2", {}, "Request"), h("pre", {}, task.description || "(no description)"),
        h("h3", {}, "Objectives"), list(task.objectives), h("h3", {}, "Non-goals"), list(task.non_goals),
        h("h3", {}, "Constraints"), list(task.constraints)),
      h("section", { class: "panel" }, h("h2", {}, "People and state"), h("dl", { class: "kv" },
        h("dt", {}, "Created by"), h("dd", {}, task.created_by), h("dt", {}, "Manager"), h("dd", {}, task.owner_agent || "—"),
        h("dt", {}, "Worker"), h("dd", {}, task.assigned_to || "—"), h("dt", {}, "Claimed by"), h("dd", {}, task.claimed_by || "—"),
        h("dt", {}, "Reviewer"), h("dd", {}, task.reviewer_agent || "—"),
        h("dt", {}, "Project / category"), h("dd", {}, [task.project, task.category].filter(Boolean).join(" / ") || "—"),
        h("dt", {}, "Human approval"), h("dd", {}, task.requires_human_approval ? "Required" : "Not required"),
        h("dt", {}, "Revisions"), h("dd", {}, `${task.retry_count} / ${task.max_retries}`),
        h("dt", {}, "Due"), h("dd", {}, t(task.due_at)), h("dt", {}, "Lease expires"), h("dd", {}, t(task.lease_expires_at)),
        h("dt", {}, "Next action"), h("dd", {}, task.next_action || "—"),
        h("dt", {}, "Blocked"), h("dd", { class: task.blocker ? "err" : "" }, task.blocker || "—"),
        h("dt", {}, "Failure reason"), h("dd", { class: task.error_message ? "err" : "" }, task.error_message || "—"),
        h("dt", {}, "Linked memory"), h("dd", {}, list(task.memory_refs)),
        h("dt", {}, "Depends on"), h("dd", {}, summary.dependencies.length ? h("ul", { class: "plain" }, summary.dependencies.map(d =>
          h("li", {}, h("a", { href: `#/task/${d.id}` }, d.title), " ", status(d.status)))) : "—"),
        h("dt", {}, "Subtasks"), h("dd", {}, summary.subtasks.length ? h("ul", { class: "plain" }, summary.subtasks.map(d =>
          h("li", {}, h("a", { href: `#/task/${d.id}` }, d.title), " ", status(d.status)))) : "—")))),
    h("section", { class: "panel" }, h("h2", {}, "Acceptance criteria"), h("div", { class: "table-wrap" }, crit)),
    h("section", { class: "panel", id: "result" }, h("h2", {}, "Result"),
      task.result_summary ? h("dl", { class: "kv" },
        h("dt", {}, "Summary"), h("dd", {}, task.result_summary),
        h("dt", {}, "Submitted by"), h("dd", {}, `${res.submitted_by || "—"} · ${t(res.submitted_at)}`),
        h("dt", {}, "Git Commit"), h("dd", {}, list(res.commits)), h("dt", {}, "Pull Request"), h("dd", {}, list(res.pull_requests)),
        h("dt", {}, "Implementation"), h("dd", {}, res.implementation ? h("pre", {}, res.implementation) : "—"),
        h("dt", {}, "Test report"), h("dd", {}, res.test_report ? h("pre", {}, res.test_report) : "—"),
        h("dt", {}, "Artifacts"), h("dd", {}, list(task.artifacts.map(a => `[${a.kind}] ${a.ref} ${a.description || ""}`))),
        h("dt", {}, "Evidence"), h("dd", {}, list(task.evidence.map(e => `${e.criterion_id || "-"} · ${e.kind} · ${e.description}${e.ref ? " (" + e.ref + ")" : ""}`))),
        h("dt", {}, "Unfinished"), h("dd", {}, list(res.unfinished)))
        : h("p", { class: "muted" }, task.progress_summary ? `Progress so far: ${task.progress_summary}` : "No result submitted yet")),
    task.last_review ? h("section", { class: "panel" }, h("h2", {}, "Latest review"), h("dl", { class: "kv" },
      h("dt", {}, "Reviewer"), h("dd", {}, `${task.last_review.reviewer} · ${t(task.last_review.at)}`),
      h("dt", {}, "Verdict"), h("dd", {}, task.last_review.verdict), h("dt", {}, "Notes"), h("dd", {}, h("pre", {}, task.last_review.notes)))) : null,
    h("section", { class: "panel" }, h("h2", {}, "Timeline"), h("ul", { class: "plain timeline" }, hist.events.map(e => h("li", {},
      h("span", { class: "muted" }, t(e.ts) + " "), h("b", {}, e.actor), " ", ACTION_ZH[e.action] || e.action,
      e.to_status && e.to_status !== e.from_status ? [" ", status(e.from_status || "draft"), " → ", status(e.to_status)] : null,
      e.detail && (e.detail.reason || e.detail.summary || e.detail.notes || e.detail.verdict)
        ? h("div", { class: "muted" }, e.detail.reason || e.detail.summary || e.detail.notes || e.detail.verdict) : null)))));
}

function formBox(dlg, title, fields, submitLabel, onsubmit) {
  const err = h("p", { class: "err" });
  const form = h("form", { class: "panel dialog", onsubmit: async (e) => {
      e.preventDefault();
      try { await onsubmit(new FormData(form)); } catch (x) { err.textContent = x.message; }
    } }, h("h3", {}, title), fields, err,
    h("div", { class: "row" }, h("button", { class: "primary", type: "submit" }, submitLabel),
      h("button", { type: "button", onclick: () => dlg.replaceChildren() }, "Close")));
  dlg.replaceChildren(form);
  return form;
}

function reviewForm(dlg, task, reload) {
  const rows = task.acceptance_criteria.map(c => h("label", { class: "row" },
    h("input", { type: "checkbox", name: `ac_${c.id}`, class: "inline" }), `${c.id}: ${c.description}`));
  formBox(dlg, "Review", [
    h("label", {}, "Verdict"), h("select", { name: "verdict" }, h("option", { value: "pass" }, "Pass"),
      h("option", { value: "request_revision" }, "Request revision"), h("option", { value: "fail" }, "Fail")),
    h("label", {}, "Check each criterion (required ones must be met to pass)"), rows,
    h("label", {}, "Review notes (required)"), h("textarea", { name: "notes", required: true })], "Submit review", async (fd) => {
    const review = { verdict: fd.get("verdict"), notes: fd.get("notes"),
      criteria_results: task.acceptance_criteria.map(c => ({ criterion_id: c.id, met: fd.get(`ac_${c.id}`) === "on" })) };
    await act(() => api(`/tasks/${task.id}/review`, { method: "POST", body: { expected_version: task.version, review } }), "Review submitted");
    reload();
  });
}

function approveForm(dlg, task, reload) {
  formBox(dlg, "Human approval", [h("label", {}, "Decision"), h("select", { name: "decision" },
    h("option", { value: "approve" }, "Approve"), h("option", { value: "reject" }, "Reject and send back")),
    h("label", {}, "Notes (required when rejecting)"), h("textarea", { name: "notes" })], "Submit decision", async (fd) => {
    await act(() => api(`/tasks/${task.id}/approve`, { method: "POST", body: { expected_version: task.version,
      decision: fd.get("decision"), notes: fd.get("notes") || "" } }), "Decision saved");
    reload();
  });
}

function cancelForm(dlg, task, reload) {
  formBox(dlg, "Cancel task", [h("p", { class: "muted" }, "This only changes the task status. It cannot stop a process that is already running elsewhere."),
    h("label", {}, "Reason (required)"), h("textarea", { name: "reason", required: true })], "Cancel this task", async (fd) => {
    await act(() => api(`/tasks/${task.id}/cancel`, { method: "POST", body: { expected_version: task.version,
      reason: fd.get("reason") } }), "Cancelled");
    reload();
  });
}

function reassignForm(dlg, task, reload) {
  const held = task.claimed_by && ["claimed", "blocked", "stalled"].includes(task.status);
  formBox(dlg, "Assign / reassign", [
    h("div", { class: "form-grid" },
      h("div", {}, h("label", {}, "Worker (assigned_to)"), agentSelect("assigned_to", "worker", task.assigned_to)),
      h("div", {}, h("label", {}, "Reviewer (reviewer_agent)"), agentSelect("reviewer_agent", "reviewer", task.reviewer_agent)),
      h("div", {}, h("label", {}, "Manager (owner_agent)"), agentSelect("owner_agent", "manager", task.owner_agent))),
    held ? h("label", { class: "row" }, h("input", { type: "checkbox", name: "confirm", class: "inline" }),
      `I have confirmed that ${task.claimed_by} has stopped and will not touch the same repository`) : null,
    h("label", {}, "Reason (required)"), h("textarea", { name: "reason", required: true })], "Save", async (fd) => {
    const body = { expected_version: task.version, reason: fd.get("reason"),
      confirm_previous_executor_stopped: fd.get("confirm") === "on" };
    for (const k of ["assigned_to", "reviewer_agent", "owner_agent"]) {
      const val = fd.get(k); if (val && val !== task[k]) body[k] = val;
    }
    await act(() => api(`/tasks/${task.id}/reassign`, { method: "POST", body }), "Assignment updated");
    reload();
  });
}

function editForm(dlg, task, reload) {
  let before;
  formBox(dlg, "Edit task", taskFields(task), "Save changes", async (fd) => {
    // send only what was edited: a field the owner did not touch must not be rewritten
    const after = collectFields(fd);
    const changes = Object.fromEntries(Object.entries(after).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify(before[k])));
    if (changes.acceptance_criteria) changes.acceptance_criteria = mergeCriteria(task.acceptance_criteria || [], changes.acceptance_criteria);
    if (Object.keys(changes).length)
      await act(() => api(`/tasks/${task.id}`, { method: "PATCH", body: { expected_version: task.version, changes } }), "Saved");
    reload();
  });
  before = collectFields(new FormData(dlg.querySelector("form")));
}

// Criteria keep their id and their "optional" mark when others are added, removed or reworded.
function mergeCriteria(old, edited) {
  const left = new Set(old);
  const out = edited.map(e => { const o = old.find(c => left.has(c) && c.description === e.description); left.delete(o); return o; });
  edited.forEach((e, i) => {
    if (out[i] || !left.has(old[i])) return;
    out[i] = { ...old[i], description: e.description }; left.delete(old[i]);
  });
  const ids = new Set([...old, ...out].filter(Boolean).map(c => c.id));
  return out.map((c, i) => {
    if (c) return c;
    let n = 1; while (ids.has(`AC${n}`)) n++;
    ids.add(`AC${n}`);
    return { id: `AC${n}`, description: edited[i].description };
  });
}

function taskFields(task = {}) {
  const ac = (task.acceptance_criteria || []).map(c => c.description).join("\n");
  return [
    h("label", {}, "Title"), h("input", { name: "title", required: true, value: task.title || "", maxlength: 200 }),
    h("label", {}, "Full request"), h("textarea", { name: "description" }, task.description || ""),
    h("div", { class: "form-grid" },
      h("div", {}, h("label", {}, "Project (lowercase, e.g. demo-app)"), h("input", { name: "project", value: task.project || "" })),
      h("div", {}, h("label", {}, "Category (e.g. learning)"), h("input", { name: "category", value: task.category || "" })),
      h("div", {}, h("label", {}, "Priority"), h("select", { name: "priority" }, ["P0", "P1", "P2", "P3"].map(p =>
        h("option", { value: p, selected: (task.priority || "P2") === p }, p)))),
      h("div", {}, h("label", {}, "Due"), h("input", { name: "due_at", type: "datetime-local",
        value: task.due_at ? localInput(task.due_at) : "" })),
      h("div", {}, h("label", {}, "Revision limit (0–10)"), h("input", { name: "max_retries", type: "number", min: 0, max: 10,
        required: true, value: String(task.max_retries ?? 2) }))),
    h("label", {}, "Acceptance criteria (one per line, numbered AC1, AC2…)"), h("textarea", { name: "acceptance_criteria" }, ac),
    h("label", {}, "Objectives (one per line)"), h("textarea", { name: "objectives" }, (task.objectives || []).join("\n")),
    h("label", {}, "Constraints (one per line)"), h("textarea", { name: "constraints" }, (task.constraints || []).join("\n")),
    h("label", {}, "Linked memory ids (one per line, e.g. projects/demo-app)"),
    h("textarea", { name: "memory_refs" }, (task.memory_refs || []).join("\n")),
    h("label", { class: "row" }, h("input", { type: "checkbox", name: "requires_human_approval", class: "inline",
      checked: !!task.requires_human_approval }), "Require human approval before completion"),
  ];
}

function collectFields(fd) {
  const out = { title: fd.get("title"), description: fd.get("description") || "", priority: fd.get("priority"),
    max_retries: Number(fd.get("max_retries")), project: fd.get("project") || null, category: fd.get("category") || null,
    acceptance_criteria: lines(fd.get("acceptance_criteria")).map((d, i) => ({ id: `AC${i + 1}`, description: d })),
    objectives: lines(fd.get("objectives")), constraints: lines(fd.get("constraints")),
    memory_refs: lines(fd.get("memory_refs")), requires_human_approval: fd.get("requires_human_approval") === "on" };
  const due = fd.get("due_at");
  out.due_at = due ? new Date(due).toISOString() : null;
  return out;
}

function newTask() {
  const form = h("form", { class: "panel", onsubmit: async (e) => {
      e.preventDefault();
      const fd = new FormData(form);
      const body = collectFields(fd);
      for (const k of ["owner_agent", "assigned_to", "reviewer_agent"]) if (fd.get(k)) body[k] = fd.get(k);
      body.publish = fd.get("publish") === "on";
      try {
        const r = await act(() => api("/tasks", { method: "POST", body }), "Task created");
        location.hash = `#/task/${r.id}`;
      } catch (_) { /* toast shown */ }
    } },
    taskFields(),
    h("div", { class: "form-grid" },
      h("div", {}, h("label", {}, "Manager (owner_agent)"), agentSelect("owner_agent", "manager", "")),
      h("div", {}, h("label", {}, "Worker (assigned_to)"), agentSelect("assigned_to", "worker", "")),
      h("div", {}, h("label", {}, "Reviewer (reviewer_agent)"), agentSelect("reviewer_agent", "reviewer", ""))),
    h("label", { class: "row" }, h("input", { type: "checkbox", name: "publish", checked: true, class: "inline" }),
      "Publish now so it can be claimed (otherwise saved as a draft)"),
    h("div", { class: "row spaced" }, h("button", { class: "primary", type: "submit" }, "Create task")));
  render(h("h1", {}, "New task"), form);
}

async function agents() {
  const list_ = await api("/agents");
  render(h("h1", {}, "Agents"),
    h("p", { class: "muted" }, "There is no heartbeat. This page shows configuration and the last successful call, not whether an agent is online."),
    h("div", { class: "panel table-wrap" }, h("table", { id: "agents-table" },
      h("tr", {}, ["Agent", "Roles", "Scope", "Auth", "In progress", "In review", "Managing", "Recent activity", "Online"].map(x => h("th", {}, x))),
      list_.map(a => h("tr", {}, h("td", {}, h("a", { href: `#/tasks?assigned_to=${encodeURIComponent(a.name)}` }, a.name)),
        h("td", {}, a.roles.join(", ")), h("td", {}, [...a.projects.map(p => "project:" + p), ...a.categories.map(c => "category:" + c)].join(", ") || (a.roles.includes("owner") ? "All" : "—")),
        h("td", {}, a.auth), h("td", {}, a.executing ?? 0), h("td", {}, a.to_review ?? 0), h("td", {}, a.managing ?? 0),
        h("td", {}, t(a.last_activity)), h("td", { class: "muted" }, "Unknown (no heartbeat)"))))));
}

// ---------------------------------------------------------------- router
async function route() {
  const hash = location.hash.slice(1) || "/";
  const [path, qs] = hash.split("?");
  const parts = path.split("/").filter(Boolean);
  document.querySelectorAll("#nav a").forEach(a => a.classList.toggle("active",
    a.dataset.r === (parts[0] || "home") || (parts[0] === "task" && a.dataset.r === "tasks")));
  try {
    if (!parts.length) await home();
    else if (parts[0] === "kanban") await kanban();
    else if (parts[0] === "tasks") await tasks(qs || "");
    else if (parts[0] === "task" && parts[1]) await detail(parts[1]);
    else if (parts[0] === "agents") await agents();
    else if (parts[0] === "new") newTask();
    else render(h("p", {}, "Page not found"));
  } catch (e) {
    if (!/sign in/i.test(e.message)) render(h("p", { class: "err" }, e.message));
  }
}

function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem("taskos-theme"); } catch (_) { /* storage may be blocked */ }
  if (saved) document.documentElement.dataset.theme = saved;
  document.getElementById("theme").addEventListener("click", () => {
    const dark = document.documentElement.dataset.theme
      ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    const next = dark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("taskos-theme", next); } catch (_) { /* ignore */ }
  });
}

window.addEventListener("hashchange", route);
document.addEventListener("DOMContentLoaded", async () => {
  initTheme();
  document.getElementById("logout").addEventListener("click", async () => {
    await api("/logout", { method: "POST" }).catch(() => null); S.csrf = null; showLogin("Signed out");
  });
  try { await api("/session").then(s => { S.csrf = s.csrf_token; S.actor = s.actor; }); }
  catch (_) { return; }
  await boot();
});

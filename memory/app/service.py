"""Business rules. Every public function takes the calling Agent; the MCP layer is a thin wrapper.

Write rules
  * update_memory: optimistic lock. `replace` needs expected_version (0 = create);
    `append` may omit it because the server merges the append under the write lock (nothing is overwritten).
  * Protected ids (MEMORY, global/* by default) cannot be written by agents -> propose_memory -> human approves.
  * No delete. Status can go to `archived`; git keeps every version.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from app import config, files, meaning, search
from app.config import Agent
from app.files import MemoryError_, ROOT_ID

STATUSES = {"active", "archived"}
SEED_DIR = Path(__file__).parent / "seed"


# ---------------------------------------------------------------- bootstrap
def init_storage() -> None:
    files.ensure_repo()
    root = config.MEMORY_DIR
    if not (root / "MEMORY.md").exists():
        for src in SEED_DIR.rglob("*.md"):
            dst = root / src.relative_to(SEED_DIR)
            dst.parent.mkdir(parents=True, exist_ok=True)
            text = src.read_text(encoding="utf-8").replace("{{now}}", files.now_iso())
            dst.write_text(text, encoding="utf-8")
        for d in ("domains", "projects", "events", f"{files.PROPOSAL_DIR}/pending",
                  f"{files.PROPOSAL_DIR}/approved", f"{files.PROPOSAL_DIR}/rejected"):
            (root / d).mkdir(parents=True, exist_ok=True)
            (root / d / ".gitkeep").touch()
        files.git("add", "-A")
        files.git("commit", "-q", "--author=human <human@memory.local>", "-m", "seed memory", check=False)
    with files.write_lock():
        for mid in files.uncommitted():
            try:
                _keep_manual_edit(mid)
            except (MemoryError_, RuntimeError) as e:
                files.log.warning("manual edit of %s was not committed: %s", mid, e)
    search.rebuild()


# ---------------------------------------------------------------- helpers
def _settings():
    return config.load_settings()


def _need_read(agent: Agent, mid: str) -> None:
    if not agent.can_read(mid):
        raise MemoryError_(f"agent '{agent.name}' has no read access to {mid}")


def _public_meta(doc: files.Doc) -> dict:
    m = doc.meta
    return {"id": doc.id, "title": m.get("title"), "scope": m.get("scope"), "domain": m.get("domain"),
            "status": m.get("status"), "version": doc.version, "updated_at": m.get("updated_at"),
            "author_agent": m.get("author_agent"), "summary": m.get("summary")}


def estimate_tokens(text: str) -> int:
    cjk = len(re.findall(f"[{search.CJK}]", text))
    return cjk + (len(text) - cjk) // 4 + 1


CUT = "…[middle part cut — read_memory for full text]…"


def shorten(text: str, limit: int) -> str:
    """Fit a note into `limit` tokens: its start (current state, up to a third) and its end (agents append, so the
    newest entries are there). The middle goes. Cuts between lines; only a last line that is too long is cut itself."""
    def cost(s: str) -> float:
        cjk = len(re.findall(f"[{search.CJK}]", s))
        return cjk + (len(s) - cjk) / 4

    lines = text.splitlines(keepends=True)
    room = limit - cost(CUT) - 3           # 3: line breaks around the mark and rounding
    start, used = 0, 0.0
    while start < len(lines) and used + cost(lines[start]) <= room / 3:
        used += cost(lines[start])
        start += 1
    end = len(lines)
    while end > start and used + cost(lines[end - 1]) <= room:
        end -= 1
        used += cost(lines[end])
    tail = "".join(lines[end:])
    if not tail.strip():
        last = next((x for x in reversed(lines[start:end]) if x.strip()), "").rstrip()
        n = 0
        while n < len(last) and used + cost(last[n]) <= room - 1:
            used += cost(last[n])
            n += 1
        tail = last[:n] + "…\n"
    return "".join(lines[:start]).rstrip() + f"\n{CUT}\n" + tail


def _keep_manual_edit(mid: str) -> None:
    """Commit a change that a person made in the file itself, as a new version. So an agent that read the note before
    gets a conflict instead of overwriting it, and git keeps the text. Call with write_lock held."""
    path = files.id_to_path(mid)
    if not path.exists() or not files.git("status", "--porcelain", "--", f"{mid}.md").strip():
        return
    doc = files.load_doc(mid)
    now = files.now_iso()
    version = max(doc.version, files.committed_version(path) + 1)
    meta = {"scope": files.scope_of(mid), "status": "active", "created_at": now, **doc.meta,
            "id": mid, "version": version, "updated_at": now, "author_agent": "human", "source": "manual edit"}
    files.save({path: files.dump(meta, doc.body)}, "human", f"[human] manual edit {mid} -> v{version}")
    search.upsert(files.load_doc(mid))


def _write_doc(agent_name: str, mid: str, body: str, *, mode: str, expected_version: int | None,
               source: str, meta_updates: dict | None = None, action: str = "update") -> dict:
    """Low-level write. Caller has already done permission checks. Must hold no lock."""
    files.check_no_secrets(body)
    meta_updates = {k: v for k, v in (meta_updates or {}).items() if v is not None}
    files.check_no_secrets(str(meta_updates))
    with files.write_lock():
        _keep_manual_edit(mid)
        cur = files.load_doc(mid)
        cur_v = cur.version if cur else 0
        if cur is None:
            if mode == "append" and expected_version not in (None, 0):
                raise MemoryError_(f"conflict: {mid} does not exist (expected_version={expected_version})")
            if mode == "replace" and expected_version not in (None, 0):
                raise MemoryError_(f"conflict: {mid} does not exist; use expected_version=0 to create it")
        else:
            if mode == "replace" and expected_version is None:
                raise MemoryError_(f"{mid} exists (version {cur_v}); replace requires expected_version. "
                                   "read_memory first, then pass its version.")
            if expected_version is not None and expected_version != cur_v:
                raise MemoryError_(
                    f"CONFLICT: {mid} is at version {cur_v} (last by {cur.meta.get('author_agent')} at "
                    f"{cur.meta.get('updated_at')}), you expected {expected_version}. "
                    "Re-read it, merge your change, and retry with the new version.")
        now = files.now_iso()
        meta = dict(cur.meta) if cur else {
            "id": mid, "scope": files.scope_of(mid), "created_at": now, "status": "active",
            "domain": mid.split("/")[1] if mid.startswith("domains/") else None,
        }
        meta.update(meta_updates)
        if meta.get("status") not in STATUSES:
            raise MemoryError_(f"status must be one of {sorted(STATUSES)}")
        meta.update(id=mid, version=cur_v + 1, updated_at=now, source=source, author_agent=agent_name)
        if mode == "append" and cur:
            new_body = cur.body.rstrip() + "\n\n" + body.strip() + "\n"
        else:
            new_body = body
        path = files.id_to_path(mid)
        commit = files.save({path: files.dump(meta, new_body)}, agent_name,
                            f"[{agent_name}] {action} {mid} -> v{cur_v + 1} ({source})")
        doc = files.load_doc(mid)
        search.upsert(doc)
    return {"id": mid, "version": doc.version, "commit": commit, "created": cur is None}


# ---------------------------------------------------------------- read side
def list_memory(agent: Agent, scope: str | None = None, domain: str | None = None,
                status: str | None = "active") -> list[dict]:
    out = []
    for mid in files.iter_ids():
        if not agent.can_read(mid):
            continue
        doc = files.try_load_doc(mid)
        if doc is None:  # shown whatever the filters, so that someone repairs it
            out.append({"id": mid, "status": "unreadable", "summary": "The file cannot be read; repair it by hand."})
            continue
        m = _public_meta(doc)
        if scope and files.scope_of(mid) != scope:
            continue
        if domain and m.get("domain") != domain:
            continue
        if status and mid != ROOT_ID and (m.get("status") or "active") != status:
            continue
        out.append(m)
    return out


def redact_index(agent: Agent, body: str) -> str:
    """Drop routing-table rows that name files this agent may not read (no leak via MEMORY.md)."""
    out = []
    for line in body.splitlines():
        if line.strip().startswith("|"):
            first = line.strip().strip("|").split("|")[0].strip().strip("`").removesuffix(".md")
            if files.ID_RE.match(first) and not agent.can_read(first):
                continue
        out.append(line)
    return "\n".join(out) + ("\n" if body.endswith("\n") else "")


def _body_for(agent: Agent, mid: str, body: str) -> str:
    return redact_index(agent, body) if mid == ROOT_ID else body


def read_memory(agent: Agent, memory_id: str, at_commit: str | None = None) -> dict:
    mid = files.validate_id(memory_id)
    _need_read(agent, mid)
    path = files.id_to_path(mid)
    if at_commit:
        meta, body = files.parse(files.show_at(path, at_commit))
        return {"id": mid, "at_commit": at_commit, "version": meta.get("version"), "meta": meta,
                "content": _body_for(agent, mid, body)}
    doc = files.load_doc(mid)
    if not doc:
        raise MemoryError_(f"{mid} not found (it can be created with update_memory expected_version=0)")
    return {"id": mid, "version": doc.version, "meta": doc.meta, "content": _body_for(agent, mid, doc.body)}


def search_memory(agent: Agent, query: str, limit: int = 10, scope: str | None = None) -> list[dict]:
    limit = max(1, min(int(limit), 50))
    out = []
    for mid, score in search.search(query, lambda m: agent.can_read(m) and (not scope or files.scope_of(m) == scope)):
        doc = files.try_load_doc(mid)
        if not doc:
            continue
        out.append({**_public_meta(doc), "score": round(score, 3), "snippet": search.snippet(_body_for(agent, mid, doc.body), query)})
        if len(out) >= limit:
            break
    return out + _possibly_related(agent, query, {x["id"] for x in out}, scope)


def _possibly_related(agent: Agent, query: str, skip: set[str], scope: str | None = None) -> list[dict]:
    """Notes that are close in meaning (optional, see meaning.py). Empty when the feature is off."""
    out = []
    for mid, text in meaning.related(query, lambda m: agent.can_read(m) and (not scope or files.scope_of(m) == scope), skip):
        doc = files.try_load_doc(mid)
        if doc:
            out.append({**_public_meta(doc), "snippet": text.replace("\n", " "), "possibly_related": meaning.LABEL})
    return out


def get_memory_history(agent: Agent, memory_id: str, limit: int = 20) -> dict:
    mid = files.validate_id(memory_id)
    _need_read(agent, mid)
    return {"id": mid, "history": files.history(files.id_to_path(mid), max(1, min(int(limit), 100)))}


# ---------------------------------------------------------------- routing / get_context
def parse_routing(text: str) -> list[dict]:
    """Rows of the routing table in MEMORY.md: | id | load | keywords | summary |"""
    rows = []
    for line in text.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        mid = cells[0].removesuffix(".md")
        if not files.ID_RE.match(mid):
            continue
        kws = [k.strip().lower() for k in re.split(r"[,，、/]", cells[2]) if k.strip()]
        rows.append({"id": mid, "load": cells[1].lower(), "keywords": kws,
                     "summary": cells[3] if len(cells) > 3 else ""})
    return rows


def get_context(agent: Agent, task: str, token_budget: int = 4000, project: str | None = None) -> dict:
    """Route a task to the few memory files it needs, within a token budget."""
    token_budget = max(500, min(int(token_budget), 50000))
    task_l = (task or "").lower()
    candidates: dict[str, dict] = {}

    def bump(mid, score, why, always=False):
        if not agent.can_read(mid):
            return
        c = candidates.setdefault(mid, {"score": 0.0, "why": [], "always": False})
        c["score"] += score
        c["why"].append(why)
        c["always"] = c["always"] or always

    root = files.try_load_doc(ROOT_ID) if agent.can_read(ROOT_ID) else None
    routing = parse_routing(root.body) if root else []
    for r in routing:
        if r["load"] == "always":
            bump(r["id"], 100, "always-load", always=True)
        hits = [k for k in r["keywords"] if k and k in task_l]
        if hits:
            bump(r["id"], 3 * len(hits), "keywords: " + ", ".join(hits))
    # files describe themselves too (keywords/summary in front matter) so new files route without editing MEMORY.md
    for mid in files.iter_ids():
        if not (mid.startswith("domains/") or mid.startswith("projects/")):
            continue
        doc = files.try_load_doc(mid)
        if doc is None or (doc.meta.get("status") or "active") != "active":
            continue
        slug = mid.split("/")[-1]
        kws = [str(k).lower() for k in (doc.meta.get("keywords") or [])]
        hits = [k for k in kws if k and k in task_l]
        if hits:
            bump(mid, 3 * len(hits), "keywords: " + ", ".join(hits))
        if slug.lower() in task_l or slug.replace("-", " ") in task_l:
            bump(mid, 4, "name match")
        if project and slug == project:
            bump(mid, 50, "requested project")
    for rank, (mid, _s) in enumerate(search.search(task, agent.can_read)[:8]):
        if mid != ROOT_ID and not mid.startswith("global/"):
            bump(mid, 1.5 - rank * 0.15, "full-text match")

    ranked = sorted(candidates.items(), key=lambda kv: (-kv[1]["always"], -kv[1]["score"]))
    # compact index of what exists, so the agent can read_memory more if needed
    index = [{"id": r["id"], "summary": r["summary"]} for r in routing if agent.can_read(r["id"])]
    used = estimate_tokens(str(index))
    loaded, skipped = [], []
    for mid, c in ranked:
        doc = files.try_load_doc(mid)
        if not doc:
            continue
        content = _body_for(agent, mid, doc.body)
        cost = estimate_tokens(content)
        remaining = token_budget - used
        if cost <= remaining:
            loaded.append({"id": mid, "version": doc.version, "why": c["why"], "truncated": False, "content": content})
            used += cost
        elif remaining > 300:
            cut = shorten(content, remaining)
            loaded.append({"id": mid, "version": doc.version, "why": c["why"], "truncated": True, "content": cut})
            used += estimate_tokens(cut)
        else:
            skipped.append({"id": mid, "why": c["why"], "tokens": cost})
    related = _possibly_related(agent, task, set(candidates))
    return {"task": task, "token_budget": token_budget, "tokens_used": used,
            "loaded": loaded, "skipped_over_budget": skipped, "index": index,
            **({"possibly_related": {"note": meaning.LABEL, "notes": [
                {k: x[k] for k in ("id", "title", "summary", "snippet")} for x in related]}} if related else {}),
            "hint": "Use read_memory for skipped items, search_memory for anything else. "
                    "At the end of the session call wrap_up_session."}


# ---------------------------------------------------------------- write side
def update_memory(agent: Agent, memory_id: str, content: str, expected_version: int | None = None,
                  mode: str = "replace", title: str | None = None, summary: str | None = None,
                  keywords: list[str] | None = None, domain: str | None = None, status: str | None = None,
                  source: str | None = None) -> dict:
    mid = files.validate_id(memory_id)
    if mode not in ("replace", "append"):
        raise MemoryError_("mode must be 'replace' or 'append'")
    if _settings().is_protected(mid):
        raise MemoryError_(f"{mid} is a long-term rule / index file: agents cannot edit it directly. "
                           "Use propose_memory; a human will approve it.")
    if not agent.can_write(mid):
        raise MemoryError_(f"agent '{agent.name}' has no write access to {mid}")
    if not content or not content.strip():
        raise MemoryError_("content is empty (deleting is not allowed; use status='archived')")
    return _write_doc(agent.name, mid, content, mode=mode, expected_version=expected_version,
                      source=source or f"mcp:{agent.name}",
                      meta_updates={"title": title, "summary": summary, "keywords": keywords,
                                    "domain": domain, "status": status})


# ---------------------------------------------------------------- proposals
def _proposal_path(state: str, pid: str) -> Path:
    if not re.match(r"^p-\d{8}-\d{6}-[a-z0-9-]{1,40}-[0-9a-f]{4}$", pid or ""):
        raise MemoryError_("invalid proposal id")
    return config.MEMORY_DIR / files.PROPOSAL_DIR / state / f"{pid}.md"


def propose_memory(agent: Agent, memory_id: str, content: str, reason: str, mode: str = "replace") -> dict:
    mid = files.validate_id(memory_id)
    if not agent.propose:
        raise MemoryError_(f"agent '{agent.name}' may not propose changes")
    _need_read(agent, mid)
    if mode not in ("replace", "append"):
        raise MemoryError_("mode must be 'replace' or 'append'")
    if not content.strip() or not (reason or "").strip():
        raise MemoryError_("content and reason are required")
    files.check_no_secrets(content + reason)
    import secrets as _s
    pid = f"p-{datetime.now():%Y%m%d-%H%M%S}-{re.sub(r'[^a-z0-9-]', '-', agent.name.lower())[:40]}-{_s.token_hex(2)}"
    cur = files.load_doc(mid)
    meta = {"proposal_id": pid, "target": mid, "mode": mode, "status": "pending", "reason": reason,
            "author_agent": agent.name, "created_at": files.now_iso(),
            "base_version": cur.version if cur else 0}
    path = _proposal_path("pending", pid)
    with files.write_lock():
        files.save({path: files.dump(meta, content)}, agent.name, f"[{agent.name}] propose {mid} ({pid})")
    return {"proposal_id": pid, "target": mid, "status": "pending", "base_version": meta["base_version"],
            "note": "Queued for human approval (python -m app.cli proposals approve <id>)."}


def list_proposals(state: str = "pending") -> list[dict]:
    d = config.MEMORY_DIR / files.PROPOSAL_DIR / state
    out = []
    for p in sorted(d.glob("p-*.md")):
        meta, body = files.parse(p.read_text(encoding="utf-8"))
        out.append({**meta, "content": body})
    return out


def decide_proposal(pid: str, approve: bool, reviewer: str = "human", note: str = "",
                    force: bool = False) -> dict:
    """Human-only (CLI). Approve applies the change as a new version; reject archives the proposal."""
    src = _proposal_path("pending", pid)
    if not src.exists():
        raise MemoryError_(f"no pending proposal {pid}")
    meta, body = files.parse(src.read_text(encoding="utf-8"))
    result = {}
    if approve:
        target = meta["target"]
        with files.write_lock():
            _keep_manual_edit(target)
        cur = files.load_doc(target)
        cur_v = cur.version if cur else 0
        if cur_v != meta["base_version"] and not force:
            raise MemoryError_(f"CONFLICT: {target} changed since proposal (v{meta['base_version']} -> v{cur_v}). "
                               "Review and re-run with --force, or reject.")
        result = _write_doc(f"{reviewer}", target, body, mode=meta["mode"], expected_version=cur_v,
                            source=f"proposal:{pid} by {meta['author_agent']}", action="approve")
    meta.update(status="approved" if approve else "rejected", decided_by=reviewer,
                decided_at=files.now_iso(), decision_note=note)
    dst = _proposal_path("approved" if approve else "rejected", pid)
    with files.write_lock():
        files.save({dst: files.dump(meta, body), src: None}, reviewer,
                   f"[{reviewer}] {'approve' if approve else 'reject'} {pid}")
    return {"proposal_id": pid, "status": meta["status"], **result}


# ---------------------------------------------------------------- wrap-up
def _bullets(items: list[str] | None) -> str:
    return "\n".join(f"- {i.strip()}" for i in (items or []) if i and i.strip())


def wrap_up_session(agent: Agent, summary: str, project: str | None = None, progress: str | None = None,
                    decisions: list[str] | None = None, next_actions: list[str] | None = None,
                    rule_proposals: list[dict] | None = None, title: str | None = None) -> dict:
    if not (summary or "").strip():
        raise MemoryError_("summary is required")
    now = datetime.now()
    slug = re.sub(r"[^a-z0-9-]", "-", agent.name.lower())[:30]
    import secrets as _s
    event_id = f"events/{now:%Y}/{now:%m}/{now:%Y-%m-%d-%H%M%S}-{slug}-{_s.token_hex(2)}"
    if project:
        project = re.sub(r"[^a-z0-9_.-]", "-", project.lower())
    sections = [f"# {title or 'Session ' + now.strftime('%Y-%m-%d %H:%M')}\n", "## Summary\n" + summary.strip()]
    if progress:
        sections.append("## Progress\n" + progress.strip())
    if decisions:
        sections.append("## Decisions\n" + _bullets(decisions))
    if next_actions:
        sections.append("## Next actions\n" + _bullets(next_actions))
    result: dict = {"event": None, "project": None, "proposals": [], "errors": []}

    if not agent.can_write(event_id):
        raise MemoryError_(f"agent '{agent.name}' has no write access to events/*")
    result["event"] = _write_doc(agent.name, event_id, "\n\n".join(sections), mode="replace",
                                 expected_version=0, source=f"wrap_up:{agent.name}", action="wrap_up",
                                 meta_updates={"title": title or summary.strip()[:60], "project": project})
    if project and (progress or decisions or next_actions):
        pid = f"projects/{project}"
        try:
            entry = [f"### {now:%Y-%m-%d %H:%M} · {agent.name}  ([[{event_id}]])"]
            if progress:
                entry.append(progress.strip())
            if decisions:
                entry.append("**Decisions**\n" + _bullets(decisions))
            if next_actions:
                entry.append("**Next**\n" + _bullets(next_actions))
            body = "\n\n".join(entry)
            if files.load_doc(pid) is None:
                body = f"# {project}\n\n## Progress log\n\n" + body
            result["project"] = update_memory(agent, pid, body, mode="append", source=f"wrap_up:{agent.name}")
        except MemoryError_ as e:
            result["errors"].append(str(e))
    for rp in rule_proposals or []:
        try:
            result["proposals"].append(propose_memory(agent, rp.get("target") or rp.get("memory_id", ""),
                                                      rp.get("content", ""), rp.get("reason", ""),
                                                      rp.get("mode", "append")))
        except MemoryError_ as e:
            result["errors"].append(str(e))
    return result


def rollback(memory_id: str, commit_hash: str, reviewer: str = "human") -> dict:
    """Human-only: restore an old version as a NEW version (history is never rewritten)."""
    mid = files.validate_id(memory_id)
    meta, body = files.parse(files.show_at(files.id_to_path(mid), commit_hash))
    cur = files.load_doc(mid)
    return _write_doc(reviewer, mid, body, mode="replace", expected_version=cur.version if cur else 0,
                      source=f"rollback:{commit_hash}", action="rollback",
                      meta_updates={k: meta.get(k) for k in ("title", "summary", "keywords", "domain", "status")})

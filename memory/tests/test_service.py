"""Unit tests for the rules (no network)."""
import threading
import time

import pytest

from app import config, files, service
from app.files import MemoryError_


def test_seed_and_list(env):
    ids = [m["id"] for m in service.list_memory(env["claude-code"], status=None)]
    assert {"MEMORY", "global/rules", "global/profile"} <= set(ids)


@pytest.mark.parametrize("bad", ["../etc/passwd", "/etc/passwd", "projects/../../x", "projects/A", "foo/bar",
                                 "projects/x/../../y", "projects/.hidden", "_proposals/pending/x", "projects/a\x00b"])
def test_path_traversal_rejected(env, bad):
    with pytest.raises(MemoryError_):
        service.read_memory(env["claude-code"], bad)
    with pytest.raises(MemoryError_):
        service.update_memory(env["claude-code"], bad, "x", expected_version=0)


def test_create_update_conflict(env):
    a, b = env["claude-code"], env["codex"]
    r = service.update_memory(a, "projects/demo", "# Demo\nstate: v1", expected_version=0, keywords=["demo"])
    assert r == {**r, "version": 1, "created": True}
    # replace without version is refused
    with pytest.raises(MemoryError_, match="expected_version"):
        service.update_memory(b, "projects/demo", "x")
    service.update_memory(b, "projects/demo", "# Demo\nstate: v2 by codex", expected_version=1)
    # a still thinks it's v1 -> conflict, nothing overwritten
    with pytest.raises(MemoryError_, match="CONFLICT"):
        service.update_memory(a, "projects/demo", "# Demo\nstate: stale", expected_version=1)
    doc = service.read_memory(a, "projects/demo")
    assert doc["version"] == 2 and "codex" in doc["content"] and doc["meta"]["author_agent"] == "codex"
    # creating something that already exists is a conflict too
    with pytest.raises(MemoryError_, match="CONFLICT"):
        service.update_memory(a, "projects/demo", "again", expected_version=0)


def test_concurrent_appends_lose_nothing(env):
    a = env["claude-code"]
    service.update_memory(a, "projects/race", "# race", expected_version=0)
    errs = []

    def worker(i):
        try:
            service.update_memory(a, "projects/race", f"line-{i}", mode="append")
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    doc = service.read_memory(a, "projects/race")
    assert not errs and doc["version"] == 21
    assert all(f"line-{i}" in doc["content"] for i in range(20))


def test_concurrent_replace_exactly_one_wins(env):
    a = env["claude-code"]
    service.update_memory(a, "projects/cas", "v1", expected_version=0)
    results = []

    def worker(i):
        try:
            service.update_memory(a, "projects/cas", f"writer-{i}", expected_version=1)
            results.append("ok")
        except MemoryError_:
            results.append("conflict")

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results.count("ok") == 1 and results.count("conflict") == 9


def test_permissions(env):
    cc, codex, gpt = env["claude-code"], env["codex"], env["chatgpt"]
    with pytest.raises(MemoryError_, match="no write access"):
        service.update_memory(codex, "domains/snowboard", "x", expected_version=0)  # codex: no domains/*
    with pytest.raises(MemoryError_, match="no write access"):
        service.update_memory(gpt, "projects/x", "x", expected_version=0)
    with pytest.raises(MemoryError_, match="no read access"):
        service.read_memory(gpt, "global/profile")
    assert "global/profile" not in [m["id"] for m in service.list_memory(gpt)]
    assert all(r["id"] != "global/profile" for r in service.search_memory(gpt, "Profile"))
    with pytest.raises(MemoryError_, match="may not propose"):
        service.propose_memory(gpt, "global/rules", "x", "y")
    # protected files: even full-write agents must propose
    with pytest.raises(MemoryError_, match="propose_memory"):
        service.update_memory(cc, "global/rules", "x", expected_version=1)
    with pytest.raises(MemoryError_, match="propose_memory"):
        service.update_memory(cc, "MEMORY", "x", expected_version=1)


def test_secrets_refused(env):
    for bad in ["key is sk-ant-abcdefghijklmnopqrstuvwxyz123", "password: hunter2hunter2", "AKIAABCDEFGHIJKLMNOP",
                "-----BEGIN RSA PRIVATE KEY-----", "数据库密码：abc123456"]:
        with pytest.raises(MemoryError_, match="refused"):
            service.update_memory(env["claude-code"], "projects/sec", bad, expected_version=0)


@pytest.mark.parametrize("text", [
    "登录名 bench，口令是 Qingwa-7788-fake", "密码是Tanuki2231", "WiFi 密码是 88123456。", "密码是：Tanuki2231",
    "口令为 `Qingwa_7788`", "密码现在是 “Tanuki#22”", "数据库密码已经改成了 Tanuki2231", "密码就是**Tanuki2231**",
    "パスワードは Tanuki2231 です", "密码是 sha256Tanuki99", "密码是 20261203Tanuki"])
def test_passwords_in_plain_chinese_are_refused(env, text):
    a = env["claude-code"]
    with pytest.raises(MemoryError_, match="refused"):
        service.update_memory(a, "projects/sec", text, expected_version=0)
    with pytest.raises(MemoryError_, match="refused"):
        service.propose_memory(a, "global/rules", text, "r", mode="append")


@pytest.mark.parametrize("text", [
    "密码是必填项，至少 8 位", "口令是 6 位数字", "密码是用 scrypt 哈希保存的", "密码是 sha256 哈希，不存原文", "密码是 argon2id 存的",
    "密码是 1Password 管理的", "密码是 2026-12-03 改的", "密码是 2026/12/03 改的", "密码为空时拒绝登录", "口令是 v0.2.10 才加的功能",
    "密码不是 123456 这种弱口令就行", "owner 密码是 owner.json 里的哈希", "忘记密码的流程是 OAuth2.0 授权页", "パスワードは必須です",
    "密码管理改成 passkey 登录", "密码重置邮件，编号是 T20260101-abc123"])
def test_talking_about_passwords_is_not_refused(env, text):
    assert service.update_memory(env["claude-code"], "projects/sec", text, expected_version=0)["version"] == 1


@pytest.mark.parametrize("text", ["密码是" + " " * 90000, "密码是" + "'" * 90000, "密码" * 45000, "密码是" * 30000,
                                  "密码是 " * 22000, "密码是" + "1." * 45000, "密码是" + "a" * 90000])
def test_secret_check_is_fast_on_long_input(text):
    start = time.perf_counter()
    files.check_no_secrets(text)
    assert time.perf_counter() - start < 2


def test_no_delete_and_archive(env):
    a = env["claude-code"]
    service.update_memory(a, "projects/old", "old", expected_version=0)
    with pytest.raises(MemoryError_, match="empty"):
        service.update_memory(a, "projects/old", "", expected_version=1)
    service.update_memory(a, "projects/old", "old (archived)", expected_version=1, status="archived")
    assert "projects/old" not in [m["id"] for m in service.list_memory(a)]
    assert "projects/old" in [m["id"] for m in service.list_memory(a, status="archived")]


def test_proposal_approve_reject_and_conflict(env):
    a = env["claude-code"]
    p = service.propose_memory(a, "global/rules", "- Always reply in Chinese.", "user said so twice")
    assert p["status"] == "pending" and p["base_version"] == 1
    assert [x["proposal_id"] for x in service.list_proposals()] == [p["proposal_id"]]
    r = service.decide_proposal(p["proposal_id"], approve=True, reviewer="human")
    assert r["status"] == "approved" and r["version"] == 2
    rules = service.read_memory(a, "global/rules")
    assert "Always reply in Chinese" in rules["content"] and rules["meta"]["author_agent"] == "human"
    assert rules["meta"]["source"].startswith("proposal:")
    # two proposals against the same base: second one conflicts after the first is approved
    p1 = service.propose_memory(a, "global/rules", "- rule A", "r")
    p2 = service.propose_memory(env["codex"], "global/rules", "- rule B", "r")
    service.decide_proposal(p1["proposal_id"], approve=True)
    with pytest.raises(MemoryError_, match="CONFLICT"):
        service.decide_proposal(p2["proposal_id"], approve=True)
    assert service.decide_proposal(p2["proposal_id"], approve=False, note="dup")["status"] == "rejected"
    assert service.list_proposals() == []
    assert len(service.list_proposals("rejected")) == 1


def test_history_and_rollback(env):
    a = env["claude-code"]
    service.update_memory(a, "projects/h", "first", expected_version=0)
    service.update_memory(a, "projects/h", "second", expected_version=1)
    h = service.get_memory_history(a, "projects/h")["history"]
    assert len(h) == 2 and h[0]["author"] == "claude-code"
    old = service.read_memory(a, "projects/h", at_commit=h[1]["commit"])
    assert old["content"].strip() == "first"
    r = service.rollback("projects/h", h[1]["commit"])
    assert r["version"] == 3
    assert service.read_memory(a, "projects/h")["content"].strip() == "first"
    assert len(service.get_memory_history(a, "projects/h")["history"]) == 3  # nothing rewritten
    with pytest.raises(MemoryError_):
        service.read_memory(a, "projects/h", at_commit="HEAD; rm -rf /")


def test_search_cjk(env):
    a = env["claude-code"]
    service.update_memory(a, "domains/snowboard", "# 单板滑雪\n刻滑练习：换刃时机，重心前压。", expected_version=0,
                          keywords=["滑雪", "单板"])
    assert service.search_memory(a, "滑雪")[0]["id"] == "domains/snowboard"
    assert service.search_memory(a, "换刃")[0]["id"] == "domains/snowboard"
    assert service.search_memory(a, "carving nothing-here") == []


def test_search_cjk_sentence(env):
    """A Chinese or Japanese question has no spaces; it must still find a note that has no keywords."""
    a = env["claude-code"]
    service.update_memory(a, "domains/plants", "# 阳台\n番茄每天早上浇水一次。", expected_version=0)
    service.update_memory(a, "domains/house", "# 家のこと\n燃えるごみは火曜。ワックスは三回ごとに塗る。", expected_version=0)
    top = lambda q: [r["id"] for r in service.search_memory(a, q)][:1]
    assert top("番茄要多久浇水一次？") == ["domains/plants"]
    assert top("燃えるごみはいつ出しますか？") == ["domains/house"]
    assert top("ワックスはいつ塗りますか？") == ["domains/house"]
    assert "番茄" in service.search_memory(a, "番茄要多久浇水一次？")[0]["snippet"]
    assert service.search_memory(a, "什么时候可以？") == []           # question words alone match nothing
    assert any(x["id"] == "domains/plants" for x in service.get_context(a, "番茄要多久浇水一次？")["loaded"])


def test_get_context_routing_and_budget(env):
    a = env["claude-code"]
    service.update_memory(a, "domains/snowboard", "# 单板\n" + "刻滑要点。" * 300, expected_version=0,
                          keywords=["滑雪", "单板", "snowboard"])
    service.update_memory(a, "projects/demo-app", "# demo-app\n雪场情报系统现状", expected_version=0,
                          keywords=["雪场", "情报"])
    service.update_memory(a, "domains/investing", "# 投资\n" + "回测结论。" * 50, expected_version=0,
                          keywords=["投资", "股票"])
    ctx = service.get_context(a, "今天想练单板刻滑，顺便看看雪场情报", token_budget=2000)
    ids = [x["id"] for x in ctx["loaded"]]
    assert ids[0] == "global/rules"  # always-load first
    assert "domains/snowboard" in ids and "projects/demo-app" in ids
    assert "domains/investing" not in ids  # unrelated memory not loaded
    assert ctx["tokens_used"] <= 2000
    # tiny budget: truncation / skipping instead of overflow
    small = service.get_context(a, "单板 雪场 滑雪", token_budget=500)
    assert small["tokens_used"] <= 520
    assert any(x["truncated"] for x in small["loaded"]) or small["skipped_over_budget"]


def _loaded(ctx, mid):
    return next(x for x in ctx["loaded"] if x["id"] == mid)


def test_a_cut_note_keeps_its_start_and_its_newest_entries(env):
    """Agents append, so the newest facts are at the end. A cut used to drop exactly those."""
    a = env["claude-code"]
    log = "\n\n".join(f"## 2026-10-{d:02d}\n第{d}次训练：" + "基础练习和拉伸。" * 30 for d in range(1, 29))
    service.update_memory(a, "domains/climbing", "# 抱石\n\n现状：稳定 V4。\n\n" + log, expected_version=0, keywords=["抱石"])
    service.update_memory(a, "domains/climbing", "## 2026-12-24\n主攻线路改为北窗。", expected_version=1, mode="append")
    ctx = service.get_context(a, "抱石", token_budget=2000)
    x = _loaded(ctx, "domains/climbing")
    assert x["truncated"] and "read_memory" in x["content"]
    assert x["content"].startswith("# 抱石") and "现状：稳定 V4。" in x["content"]
    assert x["content"].endswith("主攻线路改为北窗。\n")
    assert "第28次" in x["content"] and "第10次" not in x["content"]      # the middle is what goes
    assert ctx["tokens_used"] <= 2000
    full = _loaded(service.get_context(a, "抱石", token_budget=20000), "domains/climbing")
    assert not full["truncated"] and full["content"] == service.read_memory(a, "domains/climbing")["content"]


def test_shorten_edge_cases():
    entry = "2026-12-24 改为北窗。" + "细节" * 400
    out = service.shorten("# 标题\n\n" + "旧" * 900 + "\n\n" + entry, 300)
    assert out.startswith("# 标题") and "2026-12-24 改为北窗。" in out and "旧" not in out   # long last line: keep its start
    one = service.shorten("甲乙" * 2000, 300)
    assert one.count("甲乙") > 100 and one.rstrip().endswith("…")                           # a single line has no newer end
    for text in ("word " * 3000, "中文\n" * 3000, "# t\n" + "中 a\n" * 3000, entry):
        for limit in (120, 300, 1500):
            out = service.shorten(text, limit)
            assert service.estimate_tokens(out) <= limit and "read_memory" in out


def test_wrap_up_session(env):
    a = env["codex"]
    r = service.wrap_up_session(a, summary="Built the MCP server.", project="signoff-memory",
                                progress="MVP tools done", decisions=["Use git for history"],
                                next_actions=["Deploy to the server"],
                                rule_proposals=[{"target": "global/rules", "content": "- Prefer uv.",
                                                 "reason": "used in every project"}])
    assert not r["errors"], r["errors"]
    ev = service.read_memory(a, r["event"]["id"])
    assert "Use git for history" in ev["content"] and ev["meta"]["scope"] == "event"
    proj = service.read_memory(a, "projects/signoff-memory")
    assert "Deploy to the server" in proj["content"] and "## Progress log" in proj["content"]
    assert r["proposals"][0]["status"] == "pending"
    # second wrap-up appends, doesn't overwrite
    service.wrap_up_session(a, summary="s2", project="signoff-memory", progress="second session")
    proj = service.read_memory(a, "projects/signoff-memory")
    assert "MVP tools done" in proj["content"] and "second session" in proj["content"] and proj["version"] == 2


def test_index_rebuild_from_files(env):
    a = env["claude-code"]
    service.update_memory(a, "projects/zzz", "# 独特关键字蘑菇", expected_version=0)
    (config.STATE_DIR / "index.sqlite3").unlink()
    from app import search
    search.rebuild()
    assert service.search_memory(a, "蘑菇")[0]["id"] == "projects/zzz"


def test_git_log_records_agent(env):
    service.update_memory(env["codex"], "projects/g", "x", expected_version=0)
    log = files.git("log", "-1", "--format=%an|%s")
    assert log.startswith("codex|[codex] update projects/g -> v1")


def test_deny_read_cannot_be_bypassed(env):
    """deny_read must hold for every read path: list, read, at_commit, history, search, get_context, MEMORY.md."""
    gpt, cc = env["chatgpt"], env["claude-code"]
    secret = "PROFILE-CANARY-机密画像"
    from app.service import _write_doc
    _write_doc("human", "global/profile", f"# Profile\n{secret}", mode="replace", expected_version=1, source="t",
               meta_updates={"keywords": ["profile", "画像"], "summary": secret})
    commit = service.get_memory_history(cc, "global/profile")["history"][0]["commit"]
    with pytest.raises(MemoryError_):
        service.read_memory(gpt, "global/profile")
    with pytest.raises(MemoryError_):
        service.read_memory(gpt, "global/profile", at_commit=commit)
    with pytest.raises(MemoryError_):
        service.get_memory_history(gpt, "global/profile")
    with pytest.raises(MemoryError_):
        service.propose_memory(env["codex"].__class__(**{**env["chatgpt"].__dict__, "propose": True}),
                               "global/profile", "x", "y")
    assert "global/profile" not in str(service.list_memory(gpt, status=None))
    for q in ["CANARY", "机密画像", "profile", "画像"]:
        assert secret not in str(service.search_memory(gpt, q)), q
    ctx = service.get_context(gpt, "关于我的背景 profile 画像 CANARY", token_budget=20000)
    assert secret not in str(ctx) and "global/profile" not in str(ctx)
    # routing index rows for denied files are redacted
    idx = service.read_memory(gpt, "MEMORY")["content"]
    assert "global/profile" not in idx and "global/rules" in idx
    assert "global/profile" in service.read_memory(cc, "MEMORY")["content"]
    # control: an allowed agent does see it
    assert secret in service.read_memory(cc, "global/profile")["content"]


def test_content_size_cap(env):
    with pytest.raises(MemoryError_, match="too large"):
        service.update_memory(env["claude-code"], "projects/big", "x" * 100_001, expected_version=0)


# ---------------------------------------------------------------- v0.1.1: one note must have exactly one id
@pytest.mark.parametrize("alias", ["global/profile.md.md", "global/profile\n.md", "global/profile.md\n.md",
                                   "MEMORY.md.md", "MEMORY\n.md"])
def test_other_spellings_of_an_id_are_refused(env, alias):
    """Permissions are checked on the id, so a second spelling of it would skip deny_read and protection."""
    for call in (lambda: service.read_memory(env["chatgpt"], alias),
                 lambda: service.get_memory_history(env["chatgpt"], alias),
                 lambda: service.update_memory(env["claude-code"], alias, "x", expected_version=0),
                 lambda: files.id_to_path(alias)):
        with pytest.raises(MemoryError_):
            call()


def test_one_broken_note_does_not_take_the_rest_down(env):
    a = env["claude-code"]
    service.update_memory(a, "domains/good", "about penguins", expected_version=0)
    service.update_memory(a, "domains/bad", "about penguins too", expected_version=0)
    path = files.id_to_path("domains/bad")
    for broken in (b"---\ntitle: [oops\n---\nhello", b"---\nversion: one\n---\nhello", b"\xff\xfe not utf-8"):
        path.write_bytes(broken)
        service.init_storage()  # a restart still works
        notes = {n["id"]: n for n in service.list_memory(a)}
        assert notes["domains/good"]["status"] == "active" and notes["domains/bad"]["status"] == "unreadable"
        assert "domains/good" in [n["id"] for n in service.get_context(a, "penguins")["loaded"]]
        assert [n["id"] for n in service.search_memory(a, "penguins")] == ["domains/good"]
        with pytest.raises(MemoryError_, match="domains/bad"):
            service.read_memory(a, "domains/bad")
        # nobody can write over it until a human has repaired it
        with pytest.raises(MemoryError_, match="domains/bad"):
            service.update_memory(a, "domains/bad", "x", expected_version=0)
        assert path.read_bytes() == broken


def test_broken_note_is_reported_only_to_agents_that_may_read_it(env):
    files.id_to_path("global/profile").write_bytes(b"---\ntitle: [oops\n---\nhello")
    assert "global/profile" not in [n["id"] for n in service.list_memory(env["chatgpt"])]


def test_note_broken_after_indexing_is_skipped(env):
    a = env["claude-code"]
    service.update_memory(a, "domains/bad", "about penguins", expected_version=0)
    files.id_to_path("domains/bad").write_bytes(b"---\ntitle: [oops\n---\nhello")
    assert service.search_memory(a, "penguins") == []
    assert "domains/bad" not in [n["id"] for n in service.get_context(a, "penguins")["loaded"]]


# ---------------------------------------------------------------- v0.1.2
def in_git(text):
    return bool(files.git("log", "--all", "-S", text, "--oneline").strip())


def test_manual_edit_is_not_overwritten(env):
    a = env["claude-code"]
    v = service.update_memory(a, "domains/n", "first", expected_version=0)["version"]
    path = files.id_to_path("domains/n")
    path.write_text(path.read_text().replace("first", "written by hand"))
    with pytest.raises(MemoryError_, match="CONFLICT.*human"):  # the agent has not seen the edit
        service.update_memory(a, "domains/n", "agent text", mode="replace", expected_version=v)
    doc = service.read_memory(a, "domains/n")
    assert doc["version"] == v + 1 and "written by hand" in doc["content"] and in_git("written by hand")
    service.update_memory(a, "domains/n", "agent text", mode="replace", expected_version=v + 1)
    service.update_memory(a, "domains/n", "more", mode="append")
    assert not files.uncommitted()


def test_note_made_by_hand_is_kept(env):
    a = env["claude-code"]
    files.id_to_path("domains/new").write_text("made by hand, without front matter")
    with pytest.raises(MemoryError_, match="CONFLICT"):
        service.update_memory(a, "domains/new", "agent text", mode="replace", expected_version=0)
    service.update_memory(a, "domains/new", "more", mode="append")
    assert "made by hand" in service.read_memory(a, "domains/new")["content"]


def test_manual_edits_are_committed_at_start(env):
    path = files.id_to_path("global/rules")
    path.write_text(path.read_text() + "\nAlways ask about zebras.\n")
    v = files.load_doc("global/rules").version
    service.init_storage()
    assert in_git("zebras") and files.load_doc("global/rules").version == v + 1
    service.init_storage()
    assert files.load_doc("global/rules").version == v + 1


def test_failed_commit_saves_nothing(env):
    a = env["claude-code"]
    service.update_memory(a, "domains/n", "first", expected_version=0)
    before = files.id_to_path("domains/n").read_bytes()
    lock = config.MEMORY_DIR / ".git" / "index.lock"
    lock.touch()
    for call in (lambda: service.update_memory(a, "domains/n", "second", mode="append"),
                 lambda: service.update_memory(a, "domains/other", "x", expected_version=0),
                 lambda: service.propose_memory(a, "global/rules", "x", "y")):
        with pytest.raises(MemoryError_, match="not saved"):
            call()
    lock.unlink()
    assert files.id_to_path("domains/n").read_bytes() == before and not files.id_to_path("domains/other").exists()
    assert service.list_proposals() == [] and not files.git("status", "--porcelain").strip()
    service.update_memory(a, "domains/n", "second", mode="append")
    assert service.read_memory(a, "domains/n")["content"].count("second") == 1


def test_failed_decision_keeps_the_proposal(env):
    pid = service.propose_memory(env["claude-code"], "global/rules", "x", "y")["proposal_id"]
    lock = config.MEMORY_DIR / ".git" / "index.lock"
    lock.touch()
    with pytest.raises(MemoryError_, match="not saved"):
        service.decide_proposal(pid, approve=False)
    lock.unlink()
    assert [p["proposal_id"] for p in service.list_proposals()] == [pid] and service.list_proposals("rejected") == []
    assert service.decide_proposal(pid, approve=True)["status"] == "approved"


def test_denied_notes_do_not_crowd_out_search(env):
    a = env["claude-code"]
    for i in range(45):
        service.update_memory(a, f"projects/secret-{i}", "penguin penguin penguin", expected_version=0)
    service.update_memory(a, "projects/open", "one penguin " + "and many other words " * 50, expected_version=0)
    assert [n["id"] for n in service.search_memory(env["web"], "penguin")] == ["projects/open"]
    assert "projects/open" in [n["id"] for n in service.get_context(env["web"], "penguin")["loaded"]]


def test_history_does_not_lead_to_another_note(env):
    text = "\n".join(f"line {i} of the plan" for i in range(40))
    service.update_memory(env["claude-code"], "projects/secret-plan", text, expected_version=0)
    files.git("mv", "projects/secret-plan.md", "projects/plan.md")
    files.git("commit", "-qm", "renamed by hand")
    messages = [h["message"] for h in service.get_memory_history(env["web"], "projects/plan")["history"]]
    assert messages == ["renamed by hand"]

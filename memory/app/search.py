"""SQLite FTS5 index. A derived cache: it can always be rebuilt from the Markdown files.

CJK text has no spaces, so every CJK character is indexed as its own token and queries
become phrases ("滑雪" -> "滑 雪"). Works for any word length without a segmenter.

A question such as "番茄每天要浇水几次？" is one unbroken run, and as one phrase it would match nothing. So each run
is also searched by its smaller pieces (see `_pieces`), and bm25 ranks notes that share more of them higher.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Callable

from app import config, files, meaning

CJK = r"぀-ヿ㐀-䶿一-鿿가-힯豈-﫿"
_cjk_re = re.compile(f"([{CJK}])")
_HAN = "㐀-䶿一-鿿豈-﫿々"
_run_re = re.compile(f"[{CJK}々ー]+")
_piece_re = re.compile(f"[ァ-ヺー]+|[{_HAN}]+[ぁ-ゖ]?")
# question and filler words: they say how something is asked, not what it is about
_STOP = {"什么", "怎么", "怎样", "多少", "多久", "几次", "哪里", "哪个", "哪些", "哪种", "是否", "可以", "需要", "应该",
         "时候", "我的", "你的", "我们", "一下", "没有", "不是", "这个", "那个", "何時", "何回", "何度", "何年"}
_PARTICLES = set("はがをのにでともへやかなだ")
_lock = threading.Lock()


def _prep(text: str) -> str:
    return _cjk_re.sub(r" \1 ", text or "")


def _conn() -> sqlite3.Connection:
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(config.STATE_DIR / "index.sqlite3", check_same_thread=False)
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5("
              "id UNINDEXED, scope UNINDEXED, domain UNINDEXED, status UNINDEXED, title, keywords, body,"
              " tokenize='unicode61 remove_diacritics 2')")
    return c


def upsert(doc: files.Doc, related: bool = True) -> None:
    m = doc.meta
    kw = m.get("keywords") or []
    kw = " ".join(kw) if isinstance(kw, list) else str(kw)
    with _lock, _conn() as c:
        c.execute("DELETE FROM docs WHERE id = ?", (doc.id,))
        c.execute("INSERT INTO docs VALUES (?,?,?,?,?,?,?)", (
            doc.id, files.scope_of(doc.id), m.get("domain") or "", m.get("status") or "active",
            _prep(str(m.get("title") or "")), _prep(kw), _prep(doc.body + "\n" + str(m.get("summary") or ""))))
    if related:
        meaning.upsert(doc)


def rebuild() -> int:
    with _lock, _conn() as c:
        c.execute("DELETE FROM docs")
    docs = [d for d in map(files.try_load_doc, files.iter_ids()) if d]
    for doc in docs:
        upsert(doc, related=False)
    meaning.rebuild(docs)
    return len(docs)


def _pieces(term: str) -> list[str]:
    """Searchable pieces of the unbroken CJK runs in a term.

    Katakana words stay whole. Runs of Chinese characters give every pair of neighbours, plus the last character with
    its verb ending (燃え). Hiragana alone is mostly grammar and is left out.
    """
    out = []
    for run in _run_re.findall(term):
        for p in _piece_re.findall(run):
            if re.match("[ァ-ヺー]", p):
                out.append(p)
            else:
                out += [p[i:i + 2] for i in range(len(p) - 1) if p[i + 1] not in _PARTICLES]
    return [p for p in dict.fromkeys(out) if len(p) > 1 and p not in _STOP]


def _terms(q: str) -> list[str]:
    terms = [t for t in (re.sub(r'["*^():]', " ", t).strip() for t in q.split()) if t]
    return list(dict.fromkeys(terms + [p for t in terms for p in _pieces(t)]))


def _fts_query(q: str) -> str:
    return " OR ".join('"' + " ".join(_prep(t).split()) + '"' for t in _terms(q))


def search(q: str, allowed: Callable[[str], bool]) -> list[tuple[str, float]]:
    """Returns [(id, score)] of all matches that pass `allowed`, best first. There is no limit before the filter:
    otherwise many matches the caller may not read would push out the ones it may."""
    fq = _fts_query(q)
    if not fq:
        return []
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT id, bm25(docs, 0, 0, 0, 0, 5.0, 3.0, 1.0) AS s FROM docs WHERE docs MATCH ? "
            "ORDER BY s", (fq,)).fetchall()
    return [(r[0], -float(r[1])) for r in rows if allowed(r[0])]


def snippet(body: str, q: str, width: int = 90) -> str:
    low = body.lower()
    for t in sorted(_terms(q), key=len, reverse=True):
        i = low.find(t.lower())
        if i >= 0:
            s, e = max(0, i - width), min(len(body), i + len(t) + width)
            return ("…" if s else "") + body[s:e].replace("\n", " ") + ("…" if e < len(body) else "")
    return body[: width * 2].replace("\n", " ")

"""SQLite FTS5 index. A derived cache: it can always be rebuilt from the Markdown files.

CJK text has no spaces, so every CJK character is indexed as its own token and queries
become phrases ("滑雪" -> "滑 雪"). Works for any word length without a segmenter.
"""
from __future__ import annotations

import re
import sqlite3
import threading

from app import config, files

CJK = r"぀-ヿ㐀-䶿一-鿿가-힯豈-﫿"
_cjk_re = re.compile(f"([{CJK}])")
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


def upsert(doc: files.Doc) -> None:
    m = doc.meta
    kw = m.get("keywords") or []
    kw = " ".join(kw) if isinstance(kw, list) else str(kw)
    with _lock, _conn() as c:
        c.execute("DELETE FROM docs WHERE id = ?", (doc.id,))
        c.execute("INSERT INTO docs VALUES (?,?,?,?,?,?,?)", (
            doc.id, files.scope_of(doc.id), m.get("domain") or "", m.get("status") or "active",
            _prep(str(m.get("title") or "")), _prep(kw), _prep(doc.body + "\n" + str(m.get("summary") or ""))))


def rebuild() -> int:
    with _lock, _conn() as c:
        c.execute("DELETE FROM docs")
    n = 0
    for mid in files.iter_ids():
        doc = files.load_doc(mid)
        if doc:
            upsert(doc)
            n += 1
    return n


def _fts_query(q: str) -> str:
    terms = [t for t in re.split(r"\s+", q.strip()) if t]
    parts = []
    for t in terms:
        t = re.sub(r'["*^():]', " ", t).strip()
        if t:
            parts.append('"' + " ".join(_prep(t).split()) + '"')
    return " OR ".join(parts)


def search(q: str, limit: int = 10) -> list[tuple[str, float]]:
    """Returns [(id, score)] best first. Caller filters by permission."""
    fq = _fts_query(q)
    if not fq:
        return []
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT id, bm25(docs, 0, 0, 0, 0, 5.0, 3.0, 1.0) AS s FROM docs WHERE docs MATCH ? "
            "ORDER BY s LIMIT ?", (fq, limit)).fetchall()
    return [(r[0], -float(r[1])) for r in rows]


def snippet(body: str, q: str, width: int = 90) -> str:
    low = body.lower()
    for t in sorted(q.split(), key=len, reverse=True):
        i = low.find(t.lower())
        if i >= 0:
            s, e = max(0, i - width), min(len(body), i + len(t) + width)
            return ("…" if s else "") + body[s:e].replace("\n", " ") + ("…" if e < len(body) else "")
    return body[: width * 2].replace("\n", " ")

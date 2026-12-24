"""Optional search by meaning. Off unless MEMORY_MODEL_DIR points to an embedding model (see scripts/get-model.sh).

It never decides anything: its results are added after the word matches and labelled as possibly related, because the
nearest note is returned even if nothing fits (eval/MEANING.md shows why a cut-off did not work).

Saving a note only stores its pieces of text. Their vectors are computed later, in the background or by the next search, so
a slow or broken model cannot slow down or break a write. Everything here is derived and can be rebuilt from the files.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

from app import config, files

SHOWN = 3
LABEL = "Similar in meaning, no word match. The nearest notes are always listed, so often none is relevant."
_PREFIX = "passage: "                         # the model was trained with these prefixes
_MAX_CHARS = 600                              # longer paragraphs are cut, the model reads at most 512 tokens
_BATCH = 16                                   # pieces per lock, so a search never waits long for the background work
_lock = threading.RLock()
_model: "Model | None" = None
_failed: Path | None = None


class Model:
    def __init__(self, path: Path):
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"   # since 1.31, onnxruntime reports usage to Microsoft unless this is set first
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
        self.np, self.path = np, path
        opt = ort.SessionOptions()
        opt.intra_op_num_threads = 2
        opt.enable_cpu_mem_arena = False      # keeps memory low between searches
        self.tok = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.net = ort.InferenceSession(str(path / "model.onnx"), opt, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.net.get_inputs()}
        with (path / "model.onnx").open("rb") as f:
            self.name = hashlib.file_digest(f, "sha256").hexdigest()[:16]   # another model means new vectors

    def embed(self, text: str):
        np, ids = self.np, self.tok.encode(text).ids
        ids = np.array([ids if len(ids) <= 512 else ids[:511] + ids[-1:]], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": np.ones_like(ids), "token_type_ids": np.zeros_like(ids)}
        v = self.net.run(None, {k: x for k, x in feed.items() if k in self.inputs})[0][0].mean(0)
        return (v / np.linalg.norm(v)).astype(np.float32)


def _get_model() -> Model | None:
    """The model, or None if the feature is off or does not work. Word search must go on in both cases."""
    global _model, _failed
    path = config.MODEL_DIR
    if path is None or path == _failed:
        return None
    with _lock:
        if _model is None or _model.path != path:
            try:
                _model = Model(path)
            except Exception as e:            # missing package or file, damaged model
                _failed = path
                files.log.error("search by meaning is off, the model in %s cannot be used: %s", path, e)
                return None
        return _model


def _conn() -> sqlite3.Connection:
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(config.STATE_DIR / "meaning.sqlite3", timeout=30)
    c.execute("CREATE TABLE IF NOT EXISTS pieces (id TEXT, hash TEXT, text TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS pieces_id ON pieces (id)")
    c.execute("CREATE TABLE IF NOT EXISTS vectors (model TEXT, hash TEXT, v BLOB, PRIMARY KEY (model, hash))")
    return c


class _db:
    """One transaction; unlike `with sqlite3.connect()` it also closes the connection."""
    def __enter__(self):
        self.c = _conn()
        return self.c

    def __exit__(self, kind, *_):
        try:
            self.c.rollback() if kind else self.c.commit()
        finally:
            self.c.close()


def pieces(doc: files.Doc) -> list[str]:
    """Paragraphs, each with the note's title. A heading stays with the text below it."""
    title, out, head = str(doc.meta.get("title") or ""), [], ""
    for p in re.split(r"\n\s*\n", doc.body):
        p = p.strip()
        if not p or p == f"# {title}":
            continue
        if re.fullmatch(r"#{1,6} [^\n]*", p):
            head += p.lstrip("# ") + "\n"
            continue
        p, head = head + p, ""
        while p:
            cut = len(p) if len(p) <= _MAX_CHARS else max(p.rfind("\n", 200, _MAX_CHARS), 0) or _MAX_CHARS
            out.append(f"{title}\n{p[:cut].strip()}")
            p = p[cut:].strip()
    return out or [title]


def _listed(mid: str) -> bool:
    return mid != "MEMORY" and not mid.startswith("global/")      # get_context routes these itself


def upsert(doc: files.Doc) -> None:
    if config.MODEL_DIR is None or not _listed(doc.id):
        return
    rows = [(doc.id, hashlib.sha256(p.encode()).hexdigest(), p) for p in pieces(doc)]
    try:
        with _db() as c:
            c.execute("DELETE FROM pieces WHERE id = ?", (doc.id,))
            c.executemany("INSERT INTO pieces VALUES (?,?,?)", rows)
    except sqlite3.Error as e:                # the note itself is already saved
        files.log.error("search by meaning: %s was not indexed: %s", doc.id, e)


def rebuild(docs: list[files.Doc]) -> None:
    """Called at start with all notes. Known vectors are kept, new ones are computed in the background."""
    if config.MODEL_DIR is None:
        return
    with _db() as c:
        c.execute("DELETE FROM pieces")
    for d in docs:
        upsert(d)
    with _db() as c:
        c.execute("DELETE FROM vectors WHERE hash NOT IN (SELECT hash FROM pieces)")
    threading.Thread(target=_fill_all, name="meaning-index", daemon=True).start()


def _fill_all() -> None:
    try:
        while (m := _get_model()) and _fill(m):
            pass
    except Exception:
        files.log.exception("search by meaning: the background index stopped")


def _fill(m: Model) -> int:
    """Compute up to one batch of missing vectors; returns how many."""
    with _lock:
        with _db() as c:
            todo = c.execute("SELECT DISTINCT hash, text FROM pieces p WHERE NOT EXISTS "
                             "(SELECT 1 FROM vectors v WHERE v.model = ? AND v.hash = p.hash) LIMIT ?", (m.name, _BATCH)).fetchall()
        new = [(m.name, h, m.embed(_PREFIX + t).tobytes()) for h, t in todo]
        with _db() as c:
            c.executemany("INSERT OR REPLACE INTO vectors VALUES (?,?,?)", new)
    return len(new)


def related(q: str, allowed: Callable[[str], bool], skip: set[str]) -> list[tuple[str, str]]:
    """[(id, best matching text)] of the nearest notes. Only notes that pass `allowed` are compared at all."""
    m = _get_model()
    if m is None or not q.strip():
        return []
    try:
        _fill(m)
        with _db() as c:
            rows = [r for r in c.execute("SELECT p.id, p.text, v.v FROM pieces p JOIN vectors v ON v.hash = p.hash "
                                         "WHERE v.model = ?", (m.name,)) if r[0] not in skip and allowed(r[0])]
        if not rows:
            return []
        scores = m.np.stack([m.np.frombuffer(r[2], dtype=m.np.float32) for r in rows]) @ m.embed("query: " + q[:4000])
    except Exception:
        files.log.exception("search by meaning failed")     # the word matches are still returned
        return []
    out: dict[str, str] = {}
    for i in m.np.argsort(-scores):
        out.setdefault(rows[i][0], rows[i][1])
        if len(out) == SHOWN:
            break
    return list(out.items())

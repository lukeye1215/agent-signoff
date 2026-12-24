"""Measure the optional search by meaning. Local, no AI model besides the embedding model; see MEANING.md.

  MEMORY_MODEL_DIR=./model python -m eval.meaning            both rounds: is the right note in the result?
  MEMORY_MODEL_DIR=./model python -m eval.meaning answers    round 2 with Claude reading the results (needs the `claude` CLI,
                                                             144 short calls on your own account); add a file name to save them
"""
import json
import re
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from app import files, meaning, search, service
from eval.retrieval import setup

HERE = Path(__file__).parent
CUT = 0.86                      # chosen on dataset.yaml and holdout.yaml before round 1 was run
CLAUDE = "claude-sonnet-5-6"
SYSTEM = ("You answer questions about a person's notes. You get the question and the result of a search in the notes. "
          "Use only the search result. If it does not contain the answer, both fields are null. Answer briefly, in the language of the question. "
          'Reply with JSON only: {"answer": string or null, "source": note id or null}')


def prepare(tmp: str, name: str, extra: tuple = ()) -> tuple[dict, list]:
    data, *more = [yaml.safe_load((HERE / f"{n}.yaml").read_text()) for n in (name, *extra)]
    env = setup(Path(tmp), {k: v for d in (data, *more) for k, v in d["notes"].items()})
    m = meaning._get_model() or sys.exit("set MEMORY_MODEL_DIR to a directory made by scripts/get-model.sh")
    while meaning._fill(m):
        pass
    rows = [(kind, x[0], x[1] and "domains/" + x[1], (x + [""])[2]) for kind, xs in data["questions"].items() for x in xs]
    return env, rows


def round1() -> None:
    """The first design: one mixed list, with a cut-off on similarity."""
    with tempfile.TemporaryDirectory() as tmp:
        env, rows = prepare(tmp, "meaning1")
        m, can = meaning._get_model(), env["full"].can_read
        vec = {mid: [m.embed("passage: " + p) for p in meaning.pieces(files.load_doc(mid))] for mid in files.iter_ids()}

        def mixed(q, cut):
            v = m.embed("query: " + q)
            sim = {mid: max(float(v @ x) for x in xs) for mid, xs in vec.items()}
            near = [mid for mid in sorted(sim, key=lambda k: -sim[k]) if sim[mid] >= cut]
            return near + [w for w, _ in search.search(q, can) if w not in near]
        arms = {"words": lambda q: [x for x, _ in search.search(q, can)], f"mixed, cut-off {CUT}": lambda q: mixed(q, CUT),
                "mixed, no cut-off": lambda q: mixed(q, -1)}
        table("Round 1: top 3 of one list", rows, {k: (lambda q, f=f: f(q)[:3]) for k, f in arms.items()})


def round2(extra: tuple = ()) -> None:
    """What the server does now: word matches, then up to 3 possibly related notes."""
    with tempfile.TemporaryDirectory() as tmp:
        env, rows = prepare(tmp, "meaning2", extra)
        find = lambda who, q: service.search_memory(env[who], q, limit=3)
        table(f"Round 2: 3 word matches + 3 possibly related, {sum(1 for _ in files.iter_ids())} notes", [r for r in rows if r[2]],
              {"words": lambda q: [x["id"] for x in find("full", q) if "possibly_related" not in x],
               "+ possibly related": lambda q: [x["id"] for x in find("full", q)]})
        print("restricted notes shown:", sum(x["id"] in env["denied"] for r in rows for x in find("limited", r[1])))
        t = []
        for r in rows:
            t0 = time.perf_counter(); find("full", r[1]); t.append(1000 * (time.perf_counter() - t0))
        print(f"median search {statistics.median(t):.0f} ms")


def table(title: str, rows: list, arms: dict) -> None:
    print(f"\n{title}\n| Question type | " + " | ".join(arms) + " |\n|" + "---|" * (len(arms) + 1))
    for kind in dict.fromkeys(r[0] for r in rows):
        R = [r for r in rows if r[0] == kind]
        print(f"| {kind} | " + " | ".join(f"{sum((w in f(q)) if w else not f(q) for _, q, w, _ in R)}/{len(R)}" for f in arms.values()) + " |")


def ask(q: str, found: list[dict]) -> dict:
    prompt = json.dumps({"question": q, "search_result": found}, ensure_ascii=False)
    cmd = ["claude", "-p", "--model", CLAUDE, "--system-prompt", SYSTEM, "--tools", "", "--strict-mcp-config",
           "--setting-sources", "", "--no-session-persistence", "--output-format", "json"]
    for _ in range(4):                                       # only failed calls are repeated, never answers
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=tempfile.gettempdir())
        try:
            o = json.loads(r.stdout)
        except ValueError:
            continue
        if not o.get("is_error"):
            try:
                return json.loads(re.search(r"\{.*\}", o["result"], re.S)[0])
            except (TypeError, ValueError):
                return {"answer": o["result"], "source": None}
    raise RuntimeError(r.stdout[:300] + r.stderr[:300])


def answers(save: str | None) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        env, rows = prepare(tmp, "meaning2")
        jobs = []
        for r in rows:
            found = service.search_memory(env["full"], r[1], limit=3)
            jobs += [(r, "words", [x for x in found if "possibly_related" not in x]), (r, "+ possibly related", found)]
        with ThreadPoolExecutor(10) as ex:
            got = list(ex.map(lambda j: ask(j[0][1], j[2]), jobs))
    out = []
    for ((kind, q, want, pattern), arm, found), a in zip(jobs, got):
        ans = a.get("answer")
        ok = ans is None if want is None else a.get("source") == want and bool(re.search(pattern, str(ans or ""), re.I))
        out.append({"kind": kind, "question": q, "arm": arm, "want": want, "shown": want in [x["id"] for x in found],
                    "answer": ans, "source": a.get("source"), "right": ok})
    if save:
        Path(save).write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in out))
    print("| Question type | words | + possibly related |\n|---|---|---|")
    for kind in dict.fromkeys(x["kind"] for x in out):
        c = [[x["right"] for x in out if x["kind"] == kind and x["arm"] == arm] for arm in ("words", "+ possibly related")]
        print(f"| {kind} | " + " | ".join(f"{sum(v)}/{len(v)}" for v in c) + " |")
    for x in out:
        if not x["right"] and (x["shown"] or x["answer"]):
            print("check:", x)


if __name__ == "__main__":
    if sys.argv[1:2] == ["answers"]:
        answers((sys.argv + [None])[2])
    else:
        round1(); round2(); round2(extra=("dataset", "holdout", "meaning1"))
        print(f"model {meaning._get_model().name}, peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1e6 if sys.platform == 'darwin' else 1e3):.0f} MB")

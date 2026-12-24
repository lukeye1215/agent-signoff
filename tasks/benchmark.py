"""Measure what the server enforces, through its real REST API, with throwaway data. No AI model is called.

  python benchmark.py                 about 20 seconds
  python benchmark.py --rounds 500    more rounds

Races: 8 clients act on one task at the same moment. The baseline is the same race on a plain SQLite table where
each client reads the status and then writes, with no version check. It shows why the check exists; it is not a
measurement of any other product.
"""
import argparse
import platform
import secrets
import sqlite3
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from demo import CRITERIA, running_server

N = 8
WORKERS = [f"worker-{i}" for i in range(N)]
ROLES = {"planner": ["requester", "manager"], "reviewer": ["reviewer"], **{w: ["worker", "reviewer"] for w in WORKERS}}


def race(pool, fn):
    """Run fn(0..N-1) at the same moment and return the results."""
    barrier = threading.Barrier(N)

    def go(i):
        barrier.wait()
        return fn(i)
    return list(pool.map(go, range(N)))


def baseline(pool, rounds: int, folder: Path) -> int:
    """Rounds in which more than one client believes it claimed the task."""
    db = folder / "baseline.sqlite3"
    with sqlite3.connect(db) as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, status TEXT, by_ TEXT)")
        c.executemany("INSERT INTO t VALUES (?, 'pending', NULL)", [(r,) for r in range(rounds)])
    c.close()
    double = 0
    for r in range(rounds):
        def claim(i):
            conn = sqlite3.connect(db, timeout=10, isolation_level=None)
            try:
                if conn.execute("SELECT status FROM t WHERE id=?", (r,)).fetchone()[0] != "pending":
                    return False
                conn.execute("UPDATE t SET status='claimed', by_=? WHERE id=?", (WORKERS[i], r))
                return True
            finally:
                conn.close()
        double += sum(race(pool, claim)) > 1
    return double


def main(rounds: int, verbose: bool = False) -> None:
    with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(N) as pool, \
            running_server(ROLES) as (base, tokens, password):
        clients = {a: httpx.Client(base_url=base + "/api", headers={"Authorization": f"Bearer {t}"}, timeout=30)
                   for a, t in tokens.items()}

        def post(who, path, **body):
            return clients[who].post("/tasks" + path, json=body)

        def ok(r):
            assert r.status_code in (200, 201), r.text
            return r.json()

        def new(**kw):
            return ok(post("planner", "", title="benchmark", project="demo-app", acceptance_criteria=CRITERIA, **kw))

        def evidence(ids):
            return [{"criterion_id": i, "kind": "note", "description": "benchmark"} for i in ids]

        # 1. claim race
        winners = []
        for _ in range(rounds):
            t = new()
            rs = race(pool, lambda i: post(WORKERS[i], f"/{t['id']}/claim", expected_version=t["version"]))
            assert all(r.status_code in (200, 403, 409) for r in rs), [r.text for r in rs]
            winners.append(sum(r.status_code == 200 for r in rs))
        double = sum(w > 1 for w in winners)
        nobody = sum(w == 0 for w in winners)

        # 2. stale writes: 8 edits based on the same version
        lost = 0
        for _ in range(rounds):
            t = new()
            rs = race(pool, lambda i: clients["planner"].patch(f"/tasks/{t['id']}", json={
                "expected_version": t["version"], "changes": {"next_action": f"edit {i}"}}))
            assert all(r.status_code in (200, 409) for r in rs), [r.text for r in rs]
            lost += sum(r.status_code == 200 for r in rs) != 1

        # 3. retries: 8 creates with one idempotency key
        dup = 0
        for _ in range(rounds):
            key = secrets.token_hex(8)
            dup += len({r["id"] for r in race(pool, lambda i: new(idempotency_key=key))}) != 1

        # 4. rule bypass attempts, each with a valid credential
        refused, w = {}, WORKERS[0]

        def attempt(name, r):
            body = r.json()
            assert "detail" not in body, f"a malformed request proves nothing: {name}: {r.text}"
            refused[name] = (r.status_code >= 400, body.get("error"), body.get("message"))

        def ready(reviewer="reviewer"):
            t = new(assigned_to=w, reviewer_agent=reviewer, requires_human_approval=True)
            t = ok(post(w, f"/{t['id']}/claim", expected_version=t["version"]))
            return ok(post(w, f"/{t['id']}/start", expected_version=t["version"]))

        def passed(ids=("AC1", "AC2")):
            return {"verdict": "pass", "notes": "ok", "criteria_results": [{"criterion_id": i, "met": True} for i in ids]}

        t = ready()
        p = f"/{t['id']}"
        attempt("Submit without evidence for a required criterion", post(w, p + "/submit", expected_version=t["version"],
                result={"result_summary": "done", "evidence": evidence(["AC1"])}))
        attempt("Another worker submits the result", post(WORKERS[1], p + "/submit", expected_version=t["version"],
                result={"result_summary": "done", "evidence": evidence(["AC1", "AC2"])}))
        t = ok(post(w, p + "/submit", expected_version=t["version"],
                    result={"result_summary": "done", "evidence": evidence(["AC1", "AC2"])}))
        own = ready(reviewer=w)
        own = ok(post(w, f"/{own['id']}/submit", expected_version=own["version"],
                      result={"result_summary": "done", "evidence": evidence(["AC1", "AC2"])}))
        attempt("Worker, also named as reviewer, passes its own work",
                post(w, f"/{own['id']}/review", expected_version=own["version"], review=passed()))
        attempt("Agent that is not the assigned reviewer passes it",
                post(WORKERS[1], p + "/review", expected_version=t["version"], review=passed()))
        attempt("Reviewer passes with a required criterion unchecked",
                post("reviewer", p + "/review", expected_version=t["version"], review=passed(["AC1"])))
        human = httpx.Client(base_url=base + "/api")
        csrf = human.post("/login", json={"password": password}).json()["csrf_token"]
        attempt("The owner approves before the review", human.post(f"/tasks{p}/approve", headers={"X-CSRF-Token": csrf},
                json={"expected_version": t["version"], "decision": "approve"}))
        human.close()
        t = ok(post("reviewer", p + "/review", expected_version=t["version"], review=passed()))
        attempt("Agent gives the human approval", post("reviewer", p + "/approve", expected_version=t["version"],
                                                       decision="approve"))
        attempt("Agent turns off the human approval", clients["planner"].patch("/tasks" + p, json={
            "expected_version": t["version"], "changes": {"requires_human_approval": False}}))
        attempt("Agent blanks out the human approval with null", clients["planner"].patch("/tasks" + p, json={
            "expected_version": t["version"], "changes": {"requires_human_approval": None}}))
        spent = new(assigned_to=w, reviewer_agent="reviewer", max_retries=0)
        q = f"/{spent['id']}"
        spent = ok(post(w, q + "/claim", expected_version=spent["version"]))
        spent = ok(post(w, q + "/start", expected_version=spent["version"]))
        spent = ok(post(w, q + "/submit", expected_version=spent["version"],
                        result={"result_summary": "done", "evidence": evidence(["AC1", "AC2"])}))
        spent = ok(post("reviewer", q + "/review", expected_version=spent["version"], review={
            "verdict": "request_revision", "notes": "no", "criteria_results": [{"criterion_id": "AC1", "met": False}]}))
        attempt("Worker carries on after the retry limit", post(w, q + "/start", expected_version=spent["version"]))
        attempt("Agent raises the retry limit after it was reached", clients["planner"].patch("/tasks" + q, json={
            "expected_version": spent["version"], "changes": {"max_retries": 9}}))

        # 5. latency of one claim, one client
        ms = []
        for _ in range(rounds):
            t = new()
            t0 = time.perf_counter()
            ok(post(w, f"/{t['id']}/claim", expected_version=t["version"]))
            ms.append((time.perf_counter() - t0) * 1000)
        naive = baseline(pool, rounds, Path(tmp))
        for c in clients.values():
            c.close()

    print(f"{rounds} rounds, {N} clients at once, {platform.system()} {platform.machine()}, "
          f"Python {platform.python_version()}\n")
    print("| Race | Rounds that went wrong |\n|---|---|")
    print(f"| Two agents both claim the task: read-then-write baseline | {naive} / {rounds} |")
    print(f"| Two agents both claim the task: Task OS | {double} / {rounds} |")
    print(f"| Nobody gets the task: Task OS | {nobody} / {rounds} |")
    print(f"| A stale edit overwrites a newer one: Task OS | {lost} / {rounds} |")
    print(f"| A retried create makes a duplicate: Task OS | {dup} / {rounds} |\n")
    print("| Rule bypass attempt | Refused |\n|---|---|")
    for name, (no, code, _) in refused.items():
        print(f"| {name} | {'yes' if no else 'NO'} (`{code}`) |")
    if verbose:
        print("\n".join(["", *(f"{name}: {msg}" for name, (_, _, msg) in refused.items())]))
    print(f"\nClaim latency over local HTTP: median {statistics.median(ms):.1f} ms, "
          f"95th percentile {statistics.quantiles(ms, n=20)[-1]:.1f} ms")
    if double or nobody or lost or dup or not all(r[0] for r in refused.values()):
        raise SystemExit("a guarantee did not hold")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=200)
    ap.add_argument("--verbose", action="store_true", help="also print why each attempt was refused")
    args = ap.parse_args()
    main(args.rounds, args.verbose)

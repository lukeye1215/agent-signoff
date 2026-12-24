"""Measure retrieval on fictional notes. Local and deterministic: no AI model, no network, no real memory.

  python -m eval.retrieval            first set (it exposed the problem with Chinese and Japanese sentences)
  python -m eval.retrieval holdout    second set (frozen before that problem was fixed)
  add --misses to list every question that failed
"""
import argparse
import hashlib
import tempfile
from pathlib import Path

import yaml

from app import config, files, service

HERE = Path(__file__).parent


def setup(tmp: Path, notes: dict) -> dict:
    denied = [f"domains/{n}" for n in list(notes)[::3]]
    cfg = tmp / "agents.yaml"
    cfg.write_text(yaml.safe_dump({"agents": {
        "full": {"token_sha256": config.hash_token("a"), "read": ["*"], "write": ["domains/*"]},
        "limited": {"token_sha256": config.hash_token("b"), "read": ["*"], "deny_read": denied}}}))
    config.set_paths(tmp / "data", cfg)
    service.init_storage()
    agents = config.load_settings().agents
    for name, (_, title, keywords, text) in notes.items():
        service.update_memory(agents["full"], f"domains/{name}", f"# {title}\n\n{text}", expected_version=0,
                              title=title, keywords=keywords)
    return {"full": agents["full"], "limited": agents["limited"], "denied": set(denied)}


def main(name: str, show_misses: bool) -> None:
    raw = (HERE / f"{name}.yaml").read_bytes()
    data = yaml.safe_load(raw)
    notes, groups = data["notes"], data["questions"]
    with tempfile.TemporaryDirectory() as tmp:
        env = setup(Path(tmp), notes)
        total = sum(service.estimate_tokens(files.load_doc(f"domains/{n}").body) for n in notes)
        misses, leaks, reachable, loaded_n, loaded_tokens = [], 0, 0, [], []
        print(f"{len(notes)} notes, {sum(map(len, groups.values()))} questions, "
              f"{name} {hashlib.sha256(raw).hexdigest()[:12]}\n")
        print("| Question type | search: first | search: top 3 | get_context: loaded |\n|---|---|---|---|")
        for kind, items in groups.items():
            first = top3 = ctx_hit = 0
            for q, want in items:
                ids = [r["id"].removeprefix("domains/") for r in service.search_memory(env["full"], q, limit=3)]
                ctx = [x for x in service.get_context(env["full"], q)["loaded"] if x["id"].startswith("domains/")]
                got = [x["id"].removeprefix("domains/") for x in ctx]
                if want is None:                              # correct means: nothing comes back
                    first += not ids; top3 += not ids; ctx_hit += not got
                    good = not ids
                else:
                    first += ids[:1] == [want]; top3 += want in ids; ctx_hit += want in got
                    good = want in ids
                    if want in got:                           # a miss loads little, which is not a saving
                        loaded_n.append(len(got))
                        loaded_tokens.append(sum(service.estimate_tokens(x["content"]) for x in ctx))
                if not good:
                    misses.append((kind, q, want, ids))
                # the same question from an agent that may not read a third of the notes
                seen = {r["id"] for r in service.search_memory(env["limited"], q, limit=50)}
                c = service.get_context(env["limited"], q)
                seen |= {x["id"] for part in ("loaded", "skipped_over_budget", "index") for x in c[part]}
                leaks += bool(seen & env["denied"])
                found = {r["id"] for r in service.search_memory(env["full"], q, limit=50)} | {x["id"] for x in ctx}
                reachable += bool(found & env["denied"])    # control: full access does reach a denied note
            n = len(items)
            print(f"| {kind} | {first}/{n} | {top3}/{n} | {ctx_hit}/{n} |")
        avg_n, avg_t = sum(loaded_n) / len(loaded_n), sum(loaded_tokens) / len(loaded_tokens)
        print(f"\nWhen get_context found the right note ({len(loaded_n)} questions), it loaded {avg_n:.1f} of {len(notes)} notes, "
              f"about {avg_t:.0f} of {total} estimated tokens")
        print(f"{reachable} questions reach a restricted note with full access; {leaks} do with restricted access")
        if show_misses:
            print("\nFailed in search top 3:")
            for kind, q, want, ids in misses:
                print(f"  {kind:<15} {q}  want={want} got={ids}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("set", nargs="?", default="dataset", choices=["dataset", "holdout"])
    ap.add_argument("--misses", action="store_true")
    args = ap.parse_args()
    main(args.set, args.misses)

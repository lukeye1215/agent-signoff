"""Human admin CLI. Approval, agents, rollback, audit. Run inside the container:

  docker compose exec memory python -m app.cli proposals list
  docker compose exec memory python -m app.cli proposals approve <id>
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
from collections import deque

import yaml

from app import config, files, oauth, search, service


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def cmd_add_agent(a):
    cfg = yaml.safe_load(config.CONFIG_FILE.read_text()) if config.CONFIG_FILE.exists() else {}
    cfg = cfg or {}
    cfg.setdefault("agents", {})
    token = "mem_" + secrets.token_urlsafe(32)
    existed = a.name in cfg["agents"]
    entry = cfg["agents"].get(a.name, {})
    if a.oauth_only:
        entry.pop("token_sha256", None)
        entry["oauth"] = True
    else:
        entry["token_sha256"] = config.hash_token(token)
        if a.oauth:
            entry["oauth"] = True
    entry["read"] = a.read or entry.get("read") or ["*"]
    entry["write"] = a.write if a.write is not None else entry.get("write", ["domains/*", "projects/*", "events/*"])
    if a.deny_read:
        entry["deny_read"] = a.deny_read
    entry.setdefault("propose", True)
    if a.no_propose:
        entry["propose"] = False
    cfg["agents"][a.name] = entry
    config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_FILE.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))
    if a.oauth_only:
        print(f"agent '{a.name}' {'updated' if existed else 'added'} (OAuth only: pick it on the consent page).")
    else:
        print(f"agent '{a.name}' {'rotated' if existed else 'added'}. Token (shown once, store it in the client):\n{token}")


def cmd_owner_password(a):
    import getpass
    pw = getpass.getpass("New owner password (>=12 chars): ")
    if pw != getpass.getpass("Repeat: "):
        sys.exit("passwords differ")
    oauth.set_owner_password(pw)
    print("owner password set")


def cmd_oauth(a):
    if a.action == "list":
        for g in oauth.list_grants():
            print(f"{g['kind']:<8} agent={g['agent']:<14} client={g['client_name']} ({g['client_id']}) expires {g['expires']}")
    else:
        if not (a.client or a.agent):
            sys.exit("--client or --agent required")
        print(f"revoked {oauth.revoke(client_id=a.client, agent=a.agent)} tokens")


def cmd_proposals(a):
    if a.action == "list":
        for p in service.list_proposals(a.state):
            print(f"{p['proposal_id']}  {p['target']:<24} {p['mode']:<7} by {p['author_agent']:<14} base v{p['base_version']}")
            print(f"    reason: {p['reason']}")
    elif a.action == "show":
        for state in ("pending", "approved", "rejected"):
            for p in service.list_proposals(state):
                if p["proposal_id"] == a.id:
                    _print({k: v for k, v in p.items() if k != "content"})
                    print("\n--- proposed content ---\n" + p["content"])
                    cur = files.load_doc(p["target"])
                    print(f"\n--- current {p['target']} (v{cur.version if cur else 0}) ---\n" + (cur.body if cur else "(none)"))
                    return
        sys.exit(f"not found: {a.id}")
    else:
        _print(service.decide_proposal(a.id, approve=a.action == "approve", reviewer=a.reviewer,
                                       note=a.note or "", force=a.force))


def cmd_history(a):
    _print(files.history(files.id_to_path(a.id), a.n))


def cmd_rollback(a):
    _print(service.rollback(a.id, a.commit, reviewer=a.reviewer))


def cmd_audit(a):
    p = config.STATE_DIR / "audit.jsonl"
    if p.exists():
        for line in deque(p.open(encoding="utf-8"), maxlen=a.n):
            print(line.rstrip())


def cmd_seed_test(_):
    from app import testdata
    print("created:", testdata.seed() or "nothing (already present)")


def cmd_reindex(_):
    print(f"indexed {search.rebuild()} files")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m app.cli")
    sub = ap.add_subparsers(required=True)

    s = sub.add_parser("add-agent", help="add an agent or rotate its token")
    s.add_argument("name")
    s.add_argument("--read", nargs="*")
    s.add_argument("--deny-read", nargs="*")
    s.add_argument("--write", nargs="*")
    s.add_argument("--oauth", action="store_true", help="also selectable on the OAuth consent page")
    s.add_argument("--oauth-only", action="store_true", help="no static token; OAuth consent only (web clients)")
    s.add_argument("--no-propose", action="store_true")
    s.set_defaults(fn=cmd_add_agent)

    s = sub.add_parser("set-owner-password", help="password asked on the OAuth consent page")
    s.set_defaults(fn=cmd_owner_password)

    s = sub.add_parser("oauth", help="list / revoke OAuth grants")
    s.add_argument("action", choices=["list", "revoke"])
    s.add_argument("--client"); s.add_argument("--agent")
    s.set_defaults(fn=cmd_oauth)

    s = sub.add_parser("proposals")
    s.add_argument("action", choices=["list", "show", "approve", "reject"])
    s.add_argument("id", nargs="?")
    s.add_argument("--state", default="pending", choices=["pending", "approved", "rejected"])
    s.add_argument("--note")
    s.add_argument("--reviewer", default="human")
    s.add_argument("--force", action="store_true", help="approve even if the target changed since proposal")
    s.set_defaults(fn=cmd_proposals)

    s = sub.add_parser("history"); s.add_argument("id"); s.add_argument("-n", type=int, default=20); s.set_defaults(fn=cmd_history)
    s = sub.add_parser("rollback", help="restore an old version as a new commit")
    s.add_argument("id"); s.add_argument("commit"); s.add_argument("--reviewer", default="human"); s.set_defaults(fn=cmd_rollback)
    s = sub.add_parser("audit"); s.add_argument("-n", type=int, default=50); s.set_defaults(fn=cmd_audit)
    s = sub.add_parser("reindex"); s.set_defaults(fn=cmd_reindex)
    s = sub.add_parser("seed-test", help="create fictional test memory for client checks")
    s.set_defaults(fn=cmd_seed_test)

    a = ap.parse_args(argv)
    if a.fn is cmd_proposals and a.action != "list" and not a.id:
        ap.error("proposal id required")
    files.ensure_repo()
    try:
        a.fn(a)
    except files.MemoryError_ as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()

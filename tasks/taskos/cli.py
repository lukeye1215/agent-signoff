"""Owner/admin CLI (run on the server; never exposed to agents).

  python -m taskos.cli add-agent claude-code --roles worker reviewer --projects demo-app task-os
  python -m taskos.cli add-agent chatgpt --roles requester --oauth-only
  python -m taskos.cli set-owner-password
  python -m taskos.cli oauth list | oauth revoke --agent chatgpt
  python -m taskos.cli audit -n 50
"""
from __future__ import annotations

import argparse
import getpass
import json
import secrets
import sys

import yaml

from taskos import auth, config, database


def cmd_add_agent(a):
    cfg = (yaml.safe_load(config.CONFIG_FILE.read_text()) if config.CONFIG_FILE.exists() else None) or {}
    agents = cfg.setdefault("agents", {})
    existed = a.name in agents
    e = agents.get(a.name, {})
    if a.roles is not None:
        bad = set(a.roles) - config.ROLES
        if bad:
            sys.exit(f"unknown roles {bad}; valid: {sorted(config.ROLES)}")
        e["roles"] = a.roles
    if a.projects is not None:
        e["projects"] = a.projects
    if a.categories is not None:
        e["categories"] = a.categories
    if a.description:
        e["description"] = a.description
    token = None
    if a.oauth_only:
        e.pop("token_sha256", None)
        e["oauth"] = True
    elif not a.no_token:
        token = "tos_" + secrets.token_urlsafe(32)
        e["token_sha256"] = config.hash_token(token)
        if a.oauth:
            e["oauth"] = True
    agents[a.name] = e
    config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_FILE.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))
    print(f"agent '{a.name}' {'updated' if existed else 'added'}: roles={e.get('roles')} "
          f"projects={e.get('projects')} categories={e.get('categories')} oauth={e.get('oauth', False)}")
    if token:
        print("token (shown once, give it only to this agent):")
        print(token)


def cmd_owner_password(_):
    pw = getpass.getpass("New owner password (>=12 chars): ")
    if pw != getpass.getpass("Repeat: "):
        sys.exit("passwords differ")
    auth.set_owner_password(pw)
    print("owner password set")


def cmd_oauth(a):
    if a.action == "list":
        for g in auth.list_grants():
            print(f"{g['kind']:<8} agent={g['agent']:<14} client={g['client_name']} ({g['client_id']}) expires {g['expires']}")
    else:
        if not (a.client or a.agent):
            sys.exit("--client or --agent required")
        print(f"revoked {auth.revoke(client_id=a.client, agent=a.agent)} tokens")


def cmd_audit(a):
    with database.read() as c:
        rows = c.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (a.n,)).fetchall()
    for r in reversed(rows):
        print(json.dumps(dict(r), ensure_ascii=False))


def cmd_backup(a):
    """Consistent online backup (SQLite backup API) of task DB + OAuth DB + owner hash + agents.yaml."""
    import io
    import sqlite3
    import tarfile
    import tempfile
    from datetime import datetime, timezone
    from pathlib import Path
    out_dir = Path(a.out); out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = out_dir / f"taskos-{ts}.tar.gz"
    state = config.DATA_DIR / "state"
    with tempfile.TemporaryDirectory(dir=config.DATA_DIR) as tmp:
        files = {}
        for name, src in (("taskos.sqlite3", config.db_path()), ("state/oauth.sqlite3", state / "oauth.sqlite3")):
            if src.exists():
                dst = Path(tmp) / name.replace("/", "_")
                s_, d_ = sqlite3.connect(src), sqlite3.connect(dst)
                with d_:
                    s_.backup(d_)
                s_.close(); d_.close()
                files[name] = dst
        for name, src in (("state/owner.json", state / "owner.json"), ("agents.yaml", config.CONFIG_FILE)):
            if src.exists():
                files[name] = src
        with tarfile.open(out, "w:gz") as tar:
            for name, path in files.items():
                tar.add(path, arcname=name)
    out.chmod(0o600)
    with sqlite3.connect(config.db_path()) as c:
        n = c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    print(f"{out} ({n} tasks)")


def cmd_migrate(_):
    print("applied:", database.migrate() or "nothing (up to date)")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m taskos.cli")
    sub = ap.add_subparsers(required=True)
    s = sub.add_parser("add-agent", help="add/update an agent; prints a new static token unless --oauth-only/--no-token")
    s.add_argument("name")
    s.add_argument("--roles", nargs="*")
    s.add_argument("--projects", nargs="*")
    s.add_argument("--categories", nargs="*")
    s.add_argument("--description")
    s.add_argument("--oauth", action="store_true", help="also selectable on the OAuth consent page")
    s.add_argument("--oauth-only", action="store_true")
    s.add_argument("--no-token", action="store_true", help="don't issue/rotate a static token")
    s.set_defaults(fn=cmd_add_agent)
    sub.add_parser("set-owner-password").set_defaults(fn=cmd_owner_password)
    s = sub.add_parser("oauth"); s.add_argument("action", choices=["list", "revoke"])
    s.add_argument("--client"); s.add_argument("--agent"); s.set_defaults(fn=cmd_oauth)
    s = sub.add_parser("audit"); s.add_argument("-n", type=int, default=50); s.set_defaults(fn=cmd_audit)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    s = sub.add_parser("backup"); s.add_argument("--out", default="/data/backups"); s.set_defaults(fn=cmd_backup)
    a = ap.parse_args(argv)
    database.migrate()
    a.fn(a)


if __name__ == "__main__":
    main()

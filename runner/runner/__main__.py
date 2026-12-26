"""python -m runner {run,once,status,stop,resume} --config runner.yaml"""
from __future__ import annotations

import argparse
import json
import logging

from runner import config as rconfig
from runner.runner import Runner


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m runner")
    ap.add_argument("command", choices=["run", "once", "status", "stop", "resume"])
    ap.add_argument("--config", default="config/runner.yaml")
    ap.add_argument("--now", action="store_true", help="with stop: also kill the running execution")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = rconfig.load(a.config)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    if a.command == "stop":
        cfg.stop_file.touch()
        if a.now:
            cfg.stop_now_file.touch()
        print(f"stop requested ({'now' if a.now else 'after current task'}): {cfg.stop_file}")
        return
    if a.command == "resume":
        cfg.stop_file.unlink(missing_ok=True)
        cfg.stop_now_file.unlink(missing_ok=True)
        print("stop switch cleared")
        return
    if a.command == "status":
        from runner.journal import Journal
        hb = cfg.state_dir / "heartbeat.json"
        print(json.dumps({"runner_id": cfg.runner_id, "env": cfg.env, "executors": cfg.executors,
                          "projects": sorted(cfg.repos), "stopped": cfg.stop_file.exists(),
                          "stop_now": cfg.stop_now_file.exists(), "current": Journal(cfg.state_dir).read(),
                          "last_heartbeat": json.loads(hb.read_text()) if hb.exists() else None},
                         indent=2, ensure_ascii=False))
        return
    r = Runner(cfg)
    if a.command == "once":
        r.acquire_lock()
        for n in r.recover():
            print("recovery:", n)
        print(r.run_once())
    else:
        r.loop()


if __name__ == "__main__":
    main()

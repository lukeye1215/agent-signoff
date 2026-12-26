"""Task OS REST client. Every call is appended to the runner's JSONL audit log (no tokens, no bodies)."""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx


class TaskOSError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.details = status, code, message, details or {}


class TaskOS:
    def __init__(self, base_url: str, token: str, audit_path: Path, runner_id: str):
        self.api = base_url.rstrip("/") + "/api"
        self.h = {"Authorization": f"Bearer {token}"}
        self.audit_path = audit_path
        self.runner_id = runner_id
        self._lock = threading.Lock()
        audit_path.parent.mkdir(parents=True, exist_ok=True)

    def _audit(self, action, task_id, expected_version, ok, result):
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "runner": self.runner_id,
               "action": action, "task_id": task_id, "expected_version": expected_version, "ok": ok, **result}
        try:   # an audit-file problem must never turn a server-accepted mutation into a local failure
            with self._lock:
                fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            import logging
            logging.getLogger("runner").error("audit write failed: %s", e)

    def _call(self, method, path, action, task_id=None, body=None, params=None):
        ev = (body or {}).get("expected_version")
        t0 = time.monotonic()
        try:
            r = httpx.request(method, self.api + path, headers=self.h, json=body, params=params, timeout=30,
                              trust_env=False)   # no implicit proxies for the bearer token
        except httpx.HTTPError as e:
            self._audit(action, task_id, ev, False, {"error": "NETWORK", "detail": type(e).__name__})
            raise TaskOSError(0, "NETWORK", str(e)) from None
        ms = int((time.monotonic() - t0) * 1000)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 300:
            code = data.get("error") or str(r.status_code)
            self._audit(action, task_id, ev, False, {"http": r.status_code, "error": code, "ms": ms,
                                                    "message": str(data.get("message", ""))[:200]})
            raise TaskOSError(r.status_code, code, str(data.get("message") or data), data.get("details"))
        res = {"http": r.status_code, "ms": ms}
        if isinstance(data, dict):
            res.update({k: data[k] for k in ("version", "status") if k in data})
        self._audit(action, task_id, ev, True, res)
        return data

    # --- reads
    def me(self):
        return self._call("GET", "/me/tasks", "get_my_tasks")

    def get(self, task_id):
        return self._call("GET", f"/tasks/{task_id}", "get_task", task_id)

    # --- writes (all go through Task OS policies + state machine)
    def claim(self, task_id, version, lease):
        return self._call("POST", f"/tasks/{task_id}/claim", "claim", task_id,
                          {"expected_version": version, "lease_seconds": lease})

    def start(self, task_id, version):
        return self._call("POST", f"/tasks/{task_id}/start", "start", task_id, {"expected_version": version})

    def renew(self, task_id, lease):
        return self._call("POST", f"/tasks/{task_id}/renew", "renew_lease", task_id, {"lease_seconds": lease})

    def progress(self, task_id, summary, state="running", blocker=None, error_message=None, next_action=None,
                 completed_items=None):
        body = {"summary": summary[:4000], "state": state, "blocker": blocker, "error_message": error_message,
                "next_action": next_action, "completed_items": completed_items}
        return self._call("POST", f"/tasks/{task_id}/progress", f"progress:{state}", task_id,
                          {k: v for k, v in body.items() if v is not None})

    def submit(self, task_id, version, result):
        return self._call("POST", f"/tasks/{task_id}/submit", "submit", task_id,
                          {"expected_version": version, "result": result})

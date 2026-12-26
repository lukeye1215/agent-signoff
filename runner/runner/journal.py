"""Crash-safe record of the task currently being executed, for restart recovery."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class JournalCorrupt(RuntimeError):
    pass


class Journal:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "current.json"

    def _sync_dir(self):
        fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def start(self, **data) -> None:
        """Begin a new record. Refuses to overwrite an unresolved one."""
        if self.read():
            raise RuntimeError("journal has an unresolved record; reconcile it first")
        self._dump(data)

    def write(self, **data) -> None:
        cur = self.read() or {}
        cur.update(data)
        self._dump(cur)

    def _dump(self, cur: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent)
        with os.fdopen(fd, "w") as f:
            json.dump(cur, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self._sync_dir()

    def read(self) -> dict | None:
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            # never treat a corrupt journal as "nothing in flight": refuse to start until an operator looks
            raise JournalCorrupt(f"journal {self.path} is corrupt; inspect it and move it away to continue") from None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
        self._sync_dir()

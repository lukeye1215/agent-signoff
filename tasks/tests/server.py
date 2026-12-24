"""Start a real Task OS server process for integration tests."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Server:
    def __init__(self, tmp: Path, cfg: Path, port: int | None = None):
        self.port = port or free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.url = self.base + "/mcp"
        self.env = {**os.environ, "TASKOS_DATA_DIR": str(tmp / "data"), "TASKOS_CONFIG": str(cfg),
                    "HOST": "127.0.0.1", "PORT": str(self.port), "TASKOS_PUBLIC_URL": self.base}
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "taskos.app"], cwd=ROOT, env=self.env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                if httpx.get(self.base + "/ready").status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError(self.proc.stdout.read().decode())

    def stop(self):
        self.proc.terminate(); self.proc.wait(5)

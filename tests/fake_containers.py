"""A stand-in container backend for offline tests: no Docker. `exec` runs the command on the host in the
job's workspace (tests only ever pass scripted commands), and tests can append proxy log lines by hand."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from ao.outside.containers import ExecResult


class FakeBackend:
    def __init__(self, *, available: str | None = None):
        self._available = available
        self.runs: list[tuple[str, Path, str]] = []
        self.started: dict[str, dict] = {}  # container id -> {name, image, workspace, env, command}
        self.execs: list[tuple[str, list[str]]] = []
        self.stopped: list[str] = []
        self.run_dir: Path | None = None

    def available(self):
        return self._available

    def start_run(self, run_id, run_dir, *, openai_key):
        self.runs.append((run_id, run_dir))
        self.run_dir = run_dir
        (run_dir / "egress").mkdir(exist_ok=True)

    def start_container(self, run_id, name, *, image, workspace, env, command=None, user=None):
        cid = f"fake-{name}"
        if workspace is not None:
            workspace.mkdir(parents=True, exist_ok=True)
        self.started[cid] = {"name": name, "image": image, "workspace": workspace, "env": env, "command": command,
                             "user": user}
        return cid

    def exec(self, container, command, *, timeout, workdir="/work"):
        self.execs.append((container, command))
        ws = self.started[container]["workspace"]
        cmd = [sys.executable if c == "python" else c for c in command]
        try:
            p = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            return ExecResult(None, e.stdout or "", e.stderr or "", timed_out=True)
        return ExecResult(p.returncode, p.stdout, p.stderr)

    def container_ip(self, run_id, container):
        return f"172.30.0.{list(self.started).index(container) + 2}"

    def image_digest(self, image):
        return f"{image}@sha256:fake"

    def remove(self, container):
        self.removed = getattr(self, "removed", []) + [container]

    def stop_run(self, run_id):
        self.stopped.append(run_id)

    def egress(self, **entry):
        """Pretend the proxy logged a request."""
        with open(self.run_dir / "egress" / "egress.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": 0, "method": "GET", "scheme": "https", "path": "/", "status": 200, **entry}) + "\n")

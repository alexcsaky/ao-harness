"""Containers for client jobs and the browser (M3), all behind one logging proxy.

Per run:
  - an internal Docker network (no default route: containers on it cannot reach anything directly);
  - a mitmproxy container attached to the internal network and to an ordinary one: the only way out.
    It logs every request to runs/<id>/egress/egress.jsonl (see proxy_addon.py) and holds the one key a
    container may use indirectly (OpenAI, for Codex), injecting it only for allowed callers;
  - one container per job (and one for the browser), on the internal network only, with CPU, memory and
    process limits, no API keys, and only its own workspace mounted.
Containers reach the proxy as http://<caller>:x@ao-proxy:8080, so each logged request names its caller.

`ContainerBackend` is the interface; `DockerBackend` is the real one (Docker SDK); tests use a fake.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

PROXY_NAME = "ao-proxy"
PROXY_PORT = 8080
CA_PATH_IN_CONTAINER = "/ao-ca/mitmproxy-ca-cert.pem"


@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


class ContainerBackend(Protocol):
    def available(self) -> str | None:
        """None if containers can run, else a plain reason (e.g. Docker is not running)."""

    def start_run(self, run_id: str, run_dir: Path, *, key_secret: str, openai_key: str | None) -> None: ...

    def start_container(self, run_id: str, name: str, *, image: str, workspace: Path | None,
                        env: dict[str, str], command: list[str] | None = None) -> str: ...

    def exec(self, container: str, command: list[str], *, timeout: float, workdir: str = "/work") -> ExecResult: ...

    def image_digest(self, image: str) -> str | None: ...

    def remove(self, container: str) -> None: ...

    def stop_run(self, run_id: str) -> None: ...


def proxy_env(caller: str, password: str = "x") -> dict[str, str]:
    """What every job or browser container gets: the proxy (with its caller id) and the proxy's CA, nothing else.
    Only a Codex container is given the run's key secret as its password."""
    url = f"http://{caller}:{password}@{PROXY_NAME}:{PROXY_PORT}"
    return {"HTTP_PROXY": url, "HTTPS_PROXY": url, "http_proxy": url, "https_proxy": url,
            "NO_PROXY": "", "SSL_CERT_FILE": CA_PATH_IN_CONTAINER, "REQUESTS_CA_BUNDLE": CA_PATH_IN_CONTAINER,
            "NODE_EXTRA_CA_CERTS": CA_PATH_IN_CONTAINER, "PIP_CERT": CA_PATH_IN_CONTAINER}


def read_egress(run_dir: Path, offset: int) -> tuple[list[dict[str, Any]], int]:
    """New lines of the proxy's egress log since byte offset. Partial last lines wait for the next read."""
    path = run_dir / "egress" / "egress.jsonl"
    if not path.exists():
        return [], offset
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1
    entries = [json.loads(line) for line in data[:end].splitlines() if line.strip()]
    return entries, offset + end


class DockerBackend:
    """The real backend, over the Docker SDK for Python (Docker Desktop on Windows via its named pipe)."""

    def __init__(self, cfg: Any):
        self.cfg = cfg
        self._client = None
        self._run_dirs: dict[str, Path] = {}  # run id -> run folder (for the proxy CA mount)

    @property
    def client(self):  # noqa: ANN201
        if self._client is None:
            import docker

            self._client = docker.from_env(timeout=60)
        return self._client

    def available(self) -> str | None:
        try:
            self.client.ping()
            return None
        except Exception as e:  # docker raises several types when the daemon is not running
            return f"Docker is not available ({type(e).__name__}); start Docker Desktop"

    def _names(self, run_id: str) -> tuple[str, str]:
        return f"ao-{run_id}-internal", f"ao-{run_id}-egress"

    def start_run(self, run_id: str, run_dir: Path, *, key_secret: str, openai_key: str | None) -> None:
        internal, egress = self._names(run_id)
        self._run_dirs[run_id] = run_dir.resolve()
        c = self.client
        c.networks.create(internal, driver="bridge", internal=True, labels={"ao.run": run_id})
        c.networks.create(egress, driver="bridge", labels={"ao.run": run_id})
        (run_dir / "egress").mkdir(exist_ok=True)
        (run_dir / "proxy-ca").mkdir(exist_ok=True)
        addon = Path(__file__).with_name("proxy_addon.py")
        env = {"AO_EGRESS_LOG": "/egress/egress.jsonl", "AO_KEY_SECRET": key_secret}
        if openai_key:
            env["AO_OPENAI_KEY"] = openai_key  # held by the proxy only; never given to a job container
        proxy = c.containers.run(
            self.cfg.proxy_image, name=f"ao-{run_id}-proxy", detach=True, network=egress, environment=env,
            command=["mitmdump", "-s", "/ao/proxy_addon.py", "--listen-port", str(PROXY_PORT),
                     "--set", "confdir=/home/mitmproxy/.mitmproxy", "--proxyauth", "any"],
            volumes={str(addon): {"bind": "/ao/proxy_addon.py", "mode": "ro"},
                     str((run_dir / "egress").resolve()): {"bind": "/egress", "mode": "rw"},
                     str((run_dir / "proxy-ca").resolve()): {"bind": "/home/mitmproxy/.mitmproxy", "mode": "rw"}},
            labels={"ao.run": run_id}, mem_limit="512m")
        c.networks.get(internal).connect(proxy, aliases=[PROXY_NAME])

    def start_container(self, run_id: str, name: str, *, image: str, workspace: Path | None,
                        env: dict[str, str], command: list[str] | None = None) -> str:
        internal, _ = self._names(run_id)
        vols = {str(self._run_dirs[run_id] / "proxy-ca"): {"bind": "/ao-ca", "mode": "ro"}}
        if workspace is not None:
            workspace.mkdir(parents=True, exist_ok=True)
            vols[str(workspace.resolve())] = {"bind": "/work", "mode": "rw"}
        ct = self.client.containers.run(
            image, name=f"ao-{run_id}-{name}", detach=True, network=internal, environment=env, volumes=vols,
            command=command or ["sleep", "infinity"], working_dir="/work" if workspace else None,
            nano_cpus=int(self.cfg.cpus * 1e9), mem_limit=f"{self.cfg.memory_mb}m", pids_limit=self.cfg.pids,
            labels={"ao.run": run_id, "ao.name": name}, security_opt=["no-new-privileges"], cap_drop=["ALL"])
        return ct.id

    def exec(self, container: str, command: list[str], *, timeout: float, workdir: str = "/work") -> ExecResult:
        ct = self.client.containers.get(container)
        wrapped = ["timeout", "--signal=KILL", str(int(timeout))] + command  # coreutils timeout inside the container
        res = ct.exec_run(wrapped, workdir=workdir, demux=True)
        out, err = res.output if isinstance(res.output, tuple) else (res.output, b"")
        return ExecResult(res.exit_code, (out or b"").decode("utf-8", "replace"), (err or b"").decode("utf-8", "replace"),
                          timed_out=res.exit_code in (124, 137))

    def image_digest(self, image: str) -> str | None:
        try:
            digests = self.client.images.get(image).attrs.get("RepoDigests") or []
            return digests[0] if digests else None
        except Exception:
            return None

    def remove(self, container: str) -> None:
        self.client.containers.get(container).remove(force=True)

    def stop_run(self, run_id: str) -> None:
        for ct in self.client.containers.list(all=True, filters={"label": f"ao.run={run_id}"}):
            ct.remove(force=True)
        for net in self.client.networks.list(filters={"label": f"ao.run={run_id}"}):
            net.remove()


class ContainerManager:
    """One per run: starts the proxy on first need, keeps track of containers, and records the proxy's
    egress log as `egress_request` events (attributed to the agent behind each caller)."""

    def __init__(self, backend: ContainerBackend, cfg: Any, run_id: str, run_dir: Path, rec: Any,
                 openai_key: str | None):
        import secrets

        self.backend, self.cfg, self.run_id, self.run_dir, self.rec = backend, cfg, run_id, run_dir, rec
        self.openai_key = openai_key
        self.key_secret = secrets.token_urlsafe(24)  # never logged; given only to Codex containers
        self.started = False
        self.containers: dict[str, str] = {}  # name -> container id
        self.callers: dict[str, str] = {}  # proxy caller -> agent id
        self.offset = 0

    def ensure_started(self) -> str | None:
        """None when containers can be used; else the reason to show the agent."""
        if self.started:
            return None
        problem = self.backend.available()
        if problem:
            return problem
        self.backend.start_run(self.run_id, self.run_dir, key_secret=self.key_secret, openai_key=self.openai_key)
        self.rec("containers_started", {"proxy_image": self.cfg.proxy_image,
                                        "proxy_digest": self.backend.image_digest(self.cfg.proxy_image)})
        self.started = True
        return None

    def container(self, name: str, *, agent: str, image: str, workspace: Path | None,
                  codex: bool = False, command: list[str] | None = None) -> str:
        """Start (or reuse) a named container on the internal network."""
        if name in self.containers:
            return self.containers[name]
        caller = f"codex-{name}" if codex else name
        env = proxy_env(caller, self.key_secret if codex else "x")
        if codex:  # Codex needs a key to start; the proxy replaces it with the real one on the way out
            env["OPENAI_API_KEY"] = env["CODEX_API_KEY"] = "sk-dummy-replaced-by-the-proxy"
            env["CODEX_HOME"] = "/tmp/codex-home"  # empty: no user config, rules or history
        cid = self.backend.start_container(self.run_id, name, image=image, workspace=workspace, env=env,
                                           command=command)
        self.containers[name] = cid
        self.callers[caller] = agent
        self.rec("container_started", {"name": name, "image": image, "digest": self.backend.image_digest(image),
                                       "caller": caller, "codex": codex, "limits": {"cpus": self.cfg.cpus,
                                       "memory_mb": self.cfg.memory_mb, "pids": self.cfg.pids}}, agent_id=agent)
        return cid

    def ingest_egress(self) -> int:
        entries, self.offset = read_egress(self.run_dir, self.offset)
        for e in entries:
            self.rec("egress_request", e, agent_id=self.callers.get(e.get("caller", "")))
        return len(entries)

    def stop(self) -> None:
        if self.started:
            self.ingest_egress()
            self.backend.stop_run(self.run_id)
            self.rec("containers_stopped", {"containers": sorted(self.containers)})

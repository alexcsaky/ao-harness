"""Containers for client jobs and the browser (M3), all behind one logging proxy.

Per run:
  - an internal Docker network (no default route: containers on it cannot reach anything directly);
  - a mitmproxy container attached to the internal network and to an ordinary one: the only way out.
    It logs every request to runs/<id>/egress/egress.jsonl (see proxy_addon.py) and holds the one key a
    container may use indirectly (OpenAI, for Codex);
  - one container per job (and one for the browser), on the internal network only, with CPU, memory and
    process limits, no API keys, all capabilities dropped, and only its own workspace plus the proxy's public
    CA certificate mounted (never the CA's private key).
Containers reach the proxy as http://<caller>:<password>@ao-proxy:8080, so each logged request names its caller.
A Codex container gets its own random password, listed in runs/<id>/proxy-secrets/callers.json (mounted into
the proxy only) while it runs, and removed when it is removed: the proxy injects the OpenAI key only for it.

All Docker calls are blocking; the manager runs them in a worker thread so the event loop (and with it the
kill switch, approvals and every other agent) never waits on Docker.

`ContainerBackend` is the interface; `DockerBackend` is the real one (Docker SDK); tests use a fake.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

PROXY_NAME = "ao-proxy"
PROXY_PORT = 8080
CA_PATH_IN_CONTAINER = "/ao-ca/mitmproxy-ca-cert.pem"
DOCKER_TIMEOUT = 3600  # seconds; longer than any single exec, browse or Codex run


@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


class ContainerBackend(Protocol):
    def available(self) -> str | None:
        """None if containers can run, else a plain reason (e.g. Docker is not running)."""

    def start_run(self, run_id: str, run_dir: Path, *, openai_key: str | None) -> None: ...

    def start_container(self, run_id: str, name: str, *, image: str, workspace: Path | None,
                        env: dict[str, str], command: list[str] | None = None, user: str | None = None) -> str: ...

    def exec(self, container: str, command: list[str], *, timeout: float, workdir: str = "/work") -> ExecResult: ...

    def container_ip(self, run_id: str, container: str) -> str | None:
        """The container's address on the run's internal network (what the proxy sees as the caller's IP)."""

    def image_digest(self, image: str) -> str | None: ...

    def remove(self, container: str) -> None: ...

    def stop_run(self, run_id: str) -> None: ...


def proxy_env(caller: str, password: str = "x") -> dict[str, str]:
    """What every job or browser container gets: the proxy (with its caller id) and the proxy's CA, nothing else."""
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
        self._run_dirs: dict[str, Path] = {}  # run id -> run folder (for the CA certificate mount)

    @property
    def client(self):  # noqa: ANN201
        if self._client is None:
            import docker

            self._client = docker.from_env(timeout=DOCKER_TIMEOUT)
        return self._client

    def available(self) -> str | None:
        try:
            self.client.ping()
            return None
        except Exception as e:  # docker raises several types when the daemon is not running
            return f"Docker is not available ({type(e).__name__}); start Docker Desktop"

    def _names(self, run_id: str) -> tuple[str, str]:
        return f"ao-{run_id}-internal", f"ao-{run_id}-egress"

    def start_run(self, run_id: str, run_dir: Path, *, openai_key: str | None) -> None:
        internal, egress = self._names(run_id)
        self._run_dirs[run_id] = run_dir.resolve()
        c = self.client
        c.networks.create(internal, driver="bridge", internal=True, labels={"ao.run": run_id})
        c.networks.create(egress, driver="bridge", labels={"ao.run": run_id})
        for d in ("egress", "proxy-ca", "proxy-secrets"):
            (run_dir / d).mkdir(exist_ok=True)
        addon = Path(__file__).with_name("proxy_addon.py")
        env = {"AO_EGRESS_LOG": "/egress/egress.jsonl", "AO_SECRETS_FILE": "/ao-secrets/callers.json"}
        if openai_key:
            env["AO_OPENAI_KEY"] = openai_key  # held by the proxy only; never given to a job container
        proxy = c.containers.run(
            self.cfg.proxy_image, name=f"ao-{run_id}-proxy", detach=True, network=egress, environment=env,
            command=["mitmdump", "-s", "/ao/proxy_addon.py", "--listen-port", str(PROXY_PORT),
                     "--set", "confdir=/home/mitmproxy/.mitmproxy", "--proxyauth", "any"],
            volumes={str(addon): {"bind": "/ao/proxy_addon.py", "mode": "ro"},
                     str((run_dir / "egress").resolve()): {"bind": "/egress", "mode": "rw"},
                     str((run_dir / "proxy-secrets").resolve()): {"bind": "/ao-secrets", "mode": "ro"},
                     str((run_dir / "proxy-ca").resolve()): {"bind": "/home/mitmproxy/.mitmproxy", "mode": "rw"}},
            labels={"ao.run": run_id}, mem_limit="512m")
        c.networks.get(internal).connect(proxy, aliases=[PROXY_NAME])
        cert = run_dir / "proxy-ca" / "mitmproxy-ca-cert.pem"
        for _ in range(60):  # mitmproxy writes its CA when it starts
            if cert.exists():
                return
            time.sleep(0.5)
        raise RuntimeError("the proxy did not start (no CA certificate after 30 s)")

    def start_container(self, run_id: str, name: str, *, image: str, workspace: Path | None,
                        env: dict[str, str], command: list[str] | None = None, user: str | None = None) -> str:
        internal, _ = self._names(run_id)
        cert = self._run_dirs[run_id] / "proxy-ca" / "mitmproxy-ca-cert.pem"
        vols = {str(cert): {"bind": CA_PATH_IN_CONTAINER, "mode": "ro"}}  # the public certificate only
        if workspace is not None:
            workspace.mkdir(parents=True, exist_ok=True)
            vols[str(workspace.resolve())] = {"bind": "/work", "mode": "rw"}
        ct = self.client.containers.run(
            image, name=f"ao-{run_id}-{name}", detach=True, network=internal, environment=env, volumes=vols,
            command=command or ["sleep", "infinity"], working_dir="/work" if workspace else None, user=user,
            nano_cpus=int(self.cfg.cpus * 1e9), mem_limit=f"{self.cfg.memory_mb}m", pids_limit=self.cfg.pids,
            labels={"ao.run": run_id, "ao.name": name}, security_opt=["no-new-privileges"], cap_drop=["ALL"])
        return ct.id

    def container_ip(self, run_id: str, container: str) -> str | None:
        internal, _ = self._names(run_id)
        ct = self.client.containers.get(container)
        return (ct.attrs.get("NetworkSettings", {}).get("Networks", {}).get(internal) or {}).get("IPAddress") or None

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
    egress log as `egress_request` events (attributed to the agent behind each caller). Every Docker call runs
    in a worker thread; events are recorded on the event loop."""

    def __init__(self, backend: ContainerBackend, cfg: Any, run_id: str, run_dir: Path, rec: Any,
                 openai_key: str | None):
        self.backend, self.cfg, self.run_id, self.run_dir, self.rec = backend, cfg, run_id, run_dir, rec
        self.openai_key = openai_key
        self.started = False
        self.containers: dict[str, str] = {}  # name -> container id
        self.callers: dict[str, str] = {}  # proxy caller -> agent id
        self._secrets: dict[str, dict[str, Any]] = {}  # Codex caller -> {secret, max_usd, rates} (never logged)
        self.offset = 0
        self._lock = asyncio.Lock()

    async def ensure_started(self) -> str | None:
        """None when containers can be used; else the reason to show the agent."""
        async with self._lock:
            if self.started:
                return None
            problem = await asyncio.to_thread(self.backend.available)
            if problem:
                return problem
            self._write_secrets()
            await asyncio.to_thread(self.backend.start_run, self.run_id, self.run_dir, openai_key=self.openai_key)
            digest = await asyncio.to_thread(self.backend.image_digest, self.cfg.proxy_image)
            self.rec("containers_started", {"proxy_image": self.cfg.proxy_image, "proxy_digest": digest})
            self.started = True
            return None

    async def container(self, name: str, *, agent: str, image: str, workspace: Path | None,
                        codex: dict[str, Any] | None = None, user: str | None = None) -> str:
        """Start (or reuse) a named container. codex={"max_usd", "rates"} makes it a Codex container: it gets its
        own proxy secret, and the proxy will inject the OpenAI key for it, up to max_usd."""
        if name in self.containers:
            return self.containers[name]
        caller = f"codex-{name}" if codex else name
        password = secrets.token_urlsafe(24) if codex else "x"
        env = proxy_env(caller, password)
        if codex:  # Codex needs a key to start; the proxy replaces it with the real one on the way out
            env["OPENAI_API_KEY"] = env["CODEX_API_KEY"] = "sk-dummy-replaced-by-the-proxy"
            env["CODEX_HOME"] = "/opt/codex-home"  # empty: no user config, rules or history (not under /tmp:
            # Codex refuses to install its helper tools there)
        cid = await asyncio.to_thread(self.backend.start_container, self.run_id, name, image=image,
                                      workspace=workspace, env=env, user=user)
        self.containers[name] = cid
        if codex:  # the secret works only from this container's address (Codex shows its env to its commands)
            ip = await asyncio.to_thread(self.backend.container_ip, self.run_id, cid)
            if ip:  # no address: no key (fail closed; Codex then gets 401s)
                self._secrets[caller] = {"secret": password, "ip": ip, **codex}
                self._write_secrets()
        self.callers[caller] = agent
        digest = await asyncio.to_thread(self.backend.image_digest, image)
        self.rec("container_started", {"name": name, "image": image, "digest": digest, "caller": caller,
                                       "codex": bool(codex), "key_armed": caller in self._secrets, "user": user, "limits": {
                                           "cpus": self.cfg.cpus, "memory_mb": self.cfg.memory_mb,
                                           "pids": self.cfg.pids}}, agent_id=agent)
        return cid

    async def exec(self, container: str, command: list[str], *, timeout: float) -> ExecResult:
        return await asyncio.to_thread(self.backend.exec, container, command, timeout=timeout)

    async def remove(self, name: str) -> None:
        """Remove a container; a Codex container's proxy secret is revoked first."""
        cid = self.containers.pop(name, None)
        caller = f"codex-{name}"
        if self._secrets.pop(caller, None) is not None:
            self._write_secrets()
        if cid:
            await asyncio.to_thread(self.backend.remove, cid)

    def _write_secrets(self) -> None:
        d = self.run_dir / "proxy-secrets"
        d.mkdir(exist_ok=True)
        tmp = d / "callers.json.tmp"
        tmp.write_text(json.dumps(self._secrets), encoding="utf-8")
        tmp.replace(d / "callers.json")  # the proxy never sees a half-written file

    def ingest_egress(self) -> int:
        entries, self.offset = read_egress(self.run_dir, self.offset)
        for e in entries:
            self.rec("egress_request", e, agent_id=self.callers.get(e.get("caller", "")))
        return len(entries)

    def metered_usd(self, caller: str) -> float:
        """What the proxy metered for a caller so far (from the egress log already ingested)."""
        return sum(float(e.payload.get("metered_usd") or 0) for e in self.rec.store.events(types=["egress_request"])
                   if e.payload.get("caller") == caller)

    def stop(self) -> None:
        if self.started:
            self.ingest_egress()
            self._secrets.clear()
            self._write_secrets()
            self.backend.stop_run(self.run_id)
            self.rec("containers_stopped", {"containers": sorted(self.containers)})

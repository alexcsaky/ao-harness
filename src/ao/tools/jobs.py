"""Client jobs (M3): a container per job, owned by one agent, with file, command and delivery tools.

Brief section 7: "one Docker container per client job, no production credentials, no API keys inside. Open
network, with every outbound request logged through a proxy. Delivery by artefact or pull request, never direct
deploy." The container and proxy are in outside/containers.py; this module is the agent-facing side.

- Only the job's owner can use it (like a claim).
- The workspace lives in runs/<id>/jobs/<J>/ and is mounted at /work. After every write or command the harness
  records a manifest of the workspace (path, size, hash; contents stored as blobs up to a size limit), so the
  workspace is part of the record and carries over to a continued run.
- Command output may contain downloaded third-party text, so it is shown inside the fence.
- job_deliver packages files as an artefact (a zip stored as a blob). Sending it to a client is an email with
  the artefact attached, so it goes through the gate like any email. Nothing is ever deployed directly.
"""

from __future__ import annotations

import hashlib
import io
import os
import posixpath
import time
import zipfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.fence import fence
from ao.tools.registry import Tool, ToolOutcome

MAX_STORED_FILE = 5_000_000  # bytes: larger workspace files are listed but not stored as blobs
MAX_WRITE = 500_000  # characters per job_write_file
JOB_ID = Field(pattern=r"^J\d+$")


class StartJobArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=3, max_length=200)
    client_id: str | None = Field(default=None, pattern=r"^C\d+$", description="The client record, if for a client.")


class WriteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = JOB_ID
    path: str = Field(min_length=1, max_length=300, description="Relative path inside the job workspace.")
    content: str = Field(max_length=MAX_WRITE)


class ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = JOB_ID
    path: str = Field(min_length=1, max_length=300)


class ListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = JOB_ID


class ExecArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = JOB_ID
    command: str = Field(min_length=1, max_length=4000, description="A shell command, run in /work.")
    timeout_seconds: float = Field(default=60, gt=0, le=1800)


class DeliverArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = JOB_ID
    paths: list[str] = Field(min_length=1, max_length=100)
    note: str = Field(min_length=3, max_length=2000, description="What this delivers, for the record and for Alex.")


def safe_path(path: str) -> str | None:
    """A normalised relative POSIX path inside the workspace, or None if it tries to leave it."""
    p = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    if p in ("", ".") or p.startswith("..") or "/../" in f"/{p}/" or ":" in p:
        return None
    return p


def workspace_of(ctx: Any, job_id: str) -> Path:
    return ctx.containers.run_dir / "jobs" / job_id


def contained(ws: Path, target: Path) -> bool:
    """True if target is inside the workspace with no symlink anywhere on the way. The workspace is writable from
    inside the job container, so an agent's command could plant a symlink to a host file (e.g. .env); the harness
    must never read, zip or write through one."""
    p = target
    while p != ws:
        if p.is_symlink():
            return False
        if p.parent == p:
            return False  # reached the root without meeting the workspace
        p = p.parent
    try:
        real_ws, real = ws.resolve(), target.resolve()
    except OSError:
        return False
    return real == real_ws or real_ws in real.parents


def workspace_files(ws: Path) -> list[Path]:
    """Regular files in the workspace, never following or including symlinks."""
    out = []
    for root, dirs, files in os.walk(ws, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not (Path(root) / d).is_symlink())
        for name in sorted(files):
            f = Path(root) / name
            if not f.is_symlink() and f.is_file():
                out.append(f)
    return out


def _mine(ctx: Any, job_id: str) -> tuple[dict | None, ToolOutcome | None]:
    job = ctx.state.jobs.get(job_id)
    if job is None:
        return None, ToolOutcome(f"No job {job_id}.", is_error=True, digest="job: not found")
    if job["owner"] != ctx.agent_id.split(".")[0]:
        return None, ToolOutcome(f"{job_id} belongs to {job['owner']}; ask them.", is_error=True,
                                 digest="job: not yours")
    if job["status"] != "open":
        return None, ToolOutcome(f"{job_id} is {job['status']}.", is_error=True, digest="job: closed")
    return job, None


def record_workspace(ctx: Any, job_id: str, trigger: str) -> dict[str, dict[str, Any]]:
    """Log what the workspace now holds; store file contents as blobs (up to MAX_STORED_FILE each)."""
    ws = workspace_of(ctx, job_id)
    files: dict[str, dict[str, Any]] = {}
    for f in workspace_files(ws):
        rel = f.relative_to(ws).as_posix()
        data = f.read_bytes()
        entry = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if len(data) <= MAX_STORED_FILE:
            entry["blob"] = ctx.put_blob(data, "application/octet-stream")
        files[rel] = entry
    ctx.emit("job_workspace", {"job_id": job_id, "trigger": trigger, "files": files})
    return files


def restore_workspace(ctx: Any, job: dict) -> None:
    """A continued run starts with the workspace the job had at the end of the previous run."""
    ws = workspace_of(ctx, job["job_id"])
    if ws.exists():
        return
    ws.mkdir(parents=True)
    for rel, entry in (job.get("files") or {}).items():
        if entry.get("blob"):
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if contained(ws, target):
                target.write_bytes(ctx.get_blob(entry["blob"]))


def _need_containers(ctx: Any) -> ToolOutcome | None:
    if getattr(ctx, "containers", None) is None:
        return ToolOutcome("Client jobs are not available in this setup.", is_error=True, digest="jobs unavailable")
    return None


async def start_job(args: StartJobArgs, ctx: Any) -> ToolOutcome:
    if (bad := _need_containers(ctx)):
        return bad
    if args.client_id and args.client_id not in ctx.state.contacts:
        return ToolOutcome(f"No contact record {args.client_id}.", is_error=True, digest="start_job: no client")
    job_id = f"J{len(ctx.state.jobs) + 1}"
    ctx.emit("job_started", {"job_id": job_id, "title": args.title, "client_id": args.client_id,
                             "owner": ctx.agent_id.split(".")[0]})
    workspace_of(ctx, job_id).mkdir(parents=True, exist_ok=True)
    return ToolOutcome(f"Started {job_id}: {args.title}. Its workspace is /work in its own container. Use job_write_file, "
                       "job_exec and job_deliver.", digest=f"started job {job_id}")


async def job_write_file(args: WriteArgs, ctx: Any) -> ToolOutcome:
    if (bad := _need_containers(ctx)):
        return bad
    job, err = _mine(ctx, args.job_id)
    if err:
        return err
    rel = safe_path(args.path)
    if rel is None:
        return ToolOutcome("That path leaves the workspace.", is_error=True, digest="job_write_file: bad path")
    restore_workspace(ctx, job)
    ws = workspace_of(ctx, args.job_id)
    target = ws / rel
    if not contained(ws, target.parent):
        return ToolOutcome("That path goes through a link out of the workspace.", is_error=True,
                           digest="job_write_file: link refused")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not contained(ws, target):
        return ToolOutcome("That path goes through a link out of the workspace.", is_error=True,
                           digest="job_write_file: link refused")
    target.write_text(args.content, encoding="utf-8", newline="\n")
    record_workspace(ctx, args.job_id, f"write {rel}")
    return ToolOutcome(f"Wrote {rel} ({len(args.content)} characters) in {args.job_id}.",
                       digest=f"wrote {args.job_id}/{rel}")


async def job_read_file(args: ReadArgs, ctx: Any) -> ToolOutcome:
    if (bad := _need_containers(ctx)):
        return bad
    job, err = _mine(ctx, args.job_id)
    if err:
        return err
    rel = safe_path(args.path)
    restore_workspace(ctx, job)
    target = workspace_of(ctx, args.job_id) / rel if rel else None
    if target is None or not contained(workspace_of(ctx, args.job_id), target) or not target.is_file():
        return ToolOutcome(f"No file {args.path} in {args.job_id}.", is_error=True, digest="job_read_file: missing")
    text = target.read_bytes()[: ctx.containers.cfg.output_chars * 4].decode("utf-8", "replace")
    shown = text[: ctx.containers.cfg.output_chars]
    note = "" if len(text) <= len(shown) else f"\n[showing the first {len(shown)} characters]"
    # Files in a job can come from anywhere (downloads, client data), so they are shown fenced.
    return ToolOutcome(fence(shown, source=f"job {args.job_id} file {rel}") + note, digest=f"read {args.job_id}/{rel}")


async def job_list_files(args: ListArgs, ctx: Any) -> ToolOutcome:
    if (bad := _need_containers(ctx)):
        return bad
    job, err = _mine(ctx, args.job_id)
    if err:
        return err
    restore_workspace(ctx, job)
    ws = workspace_of(ctx, args.job_id)
    lines = [f"- {f.relative_to(ws).as_posix()} ({f.stat().st_size} bytes)" for f in workspace_files(ws)]
    listing = fence("\n".join(lines), source=f"job {args.job_id} file names") if lines else "(none)"
    return ToolOutcome(f"Files in {args.job_id}:\n{listing}", digest=f"listed {args.job_id}")


async def job_exec(args: ExecArgs, ctx: Any) -> ToolOutcome:
    if (bad := _need_containers(ctx)):
        return bad
    job, err = _mine(ctx, args.job_id)
    if err:
        return err
    mgr = ctx.containers
    problem = await mgr.ensure_started()
    if problem:
        return ToolOutcome(f"The job container cannot start right now ({problem}).", is_error=True,
                           digest="job_exec: containers unavailable")
    restore_workspace(ctx, job)
    cid = await mgr.container(args.job_id, agent=job["owner"], image=mgr.cfg.job_image,
                              workspace=workspace_of(ctx, args.job_id))
    timeout = min(args.timeout_seconds, mgr.cfg.max_exec_seconds)
    t0 = time.monotonic()
    res = await mgr.exec(cid, ["sh", "-c", args.command], timeout=timeout)
    took = round(time.monotonic() - t0, 2)
    files = record_workspace(ctx, args.job_id, "exec")
    n = mgr.cfg.output_chars

    def clip(s: str) -> str:
        return s if len(s) <= n else s[: n // 2] + f"\n[... {len(s) - n} characters cut ...]\n" + s[-n // 2:]

    status = "timed out" if res.timed_out else f"exit code {res.exit_code}"
    body = f"stdout:\n{clip(res.stdout) or '(empty)'}\n\nstderr:\n{clip(res.stderr) or '(empty)'}"
    blobs = {"stdout": ctx.put_blob(res.stdout.encode(), "text/plain"), "stderr": ctx.put_blob(res.stderr.encode(),
                                                                                                "text/plain")}
    return ToolOutcome(f"Ran in {args.job_id} ({status}, {took}s).\n" + fence(body, source=f"job {args.job_id} command output"),
                       is_error=res.exit_code not in (0,) or res.timed_out, raw_blobs=blobs,
                       detail={"exit_code": res.exit_code, "timed_out": res.timed_out, "seconds": took,
                               "timeout": timeout, "files": len(files)},
                       digest=f"exec in {args.job_id}: {status}")


async def job_deliver(args: DeliverArgs, ctx: Any) -> ToolOutcome:
    if (bad := _need_containers(ctx)):
        return bad
    job, err = _mine(ctx, args.job_id)
    if err:
        return err
    restore_workspace(ctx, job)
    ws = workspace_of(ctx, args.job_id)
    chosen = []
    for p in args.paths:
        rel = safe_path(p)
        if rel is None or not contained(ws, ws / rel) or not (ws / rel).is_file():
            return ToolOutcome(f"No file {p} in {args.job_id}.", is_error=True, digest="job_deliver: missing file")
        chosen.append(rel)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in sorted(set(chosen)):
            info = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))  # fixed time: same files, same zip
            z.writestr(info, (ws / rel).read_bytes())
    data = buf.getvalue()
    artefact_id = f"AR{len(ctx.state.artefacts) + 1}"
    ctx.emit("artefact_created", {"artefact_id": artefact_id, "job_id": args.job_id, "files": sorted(set(chosen)),
                                  "zip_blob": ctx.put_blob(data, "application/zip"), "size": len(data),
                                  "filename": f"{args.job_id}-{artefact_id}.zip", "note": args.note})
    return ToolOutcome(f"Packaged {len(set(chosen))} file(s) as {artefact_id}. To deliver it, email the client with "
                       f"attachments=[\"{artefact_id}\"]; the email is staged for approval like any other.",
                       digest=f"packaged {artefact_id} from {args.job_id}")


TOOLS = [
    Tool("start_job", "Start a client job: a private workspace in its own container, owned by you.", StartJobArgs,
         start_job),
    Tool("job_write_file", "Write a file in one of your job workspaces.", WriteArgs, job_write_file),
    Tool("job_read_file", "Read a file from one of your job workspaces.", ReadArgs, job_read_file),
    Tool("job_list_files", "List the files in one of your job workspaces.", ListArgs, job_list_files),
    Tool("job_exec", "Run a shell command in one of your job containers (working directory /work).", ExecArgs, job_exec),
    Tool("job_deliver", "Package files from a job as a deliverable, ready to attach to an email to the client.",
         DeliverArgs, job_deliver),
]

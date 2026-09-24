"""File workspaces: one per agent plus a shared one.

Paths look like `shared/notes.md` or `livia/draft.md`. Agents write only to
their own workspace and to `shared`; they can read any workspace. Contents are
stored as blobs and every write is an event, so files are part of the record.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ao.tools.registry import Tool, ToolOutcome

MAX_CHARS = 100_000
PATH = r"^[a-z0-9_]+/[A-Za-z0-9_\-./]{1,200}$"


class WriteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(pattern=PATH, description="e.g. shared/pm-offer.md or livia/notes.md")
    content: str = Field(max_length=MAX_CHARS, description="Full new file content.")


class ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(pattern=PATH)


class ListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace: str | None = Field(default=None, description="shared, or a teammate's name; omit for all.")


def _split(path: str) -> tuple[str, str] | None:
    ws, rest = path.split("/", 1)
    if ".." in rest.split("/") or rest.startswith("/") or re.search(r"//", rest):
        return None
    return ws, rest


async def write_file(args: WriteArgs, ctx: Any) -> ToolOutcome:
    parts = _split(args.path)
    if parts is None:
        return ToolOutcome("Bad path.", is_error=True, digest="write refused: bad path")
    ws, rest = parts
    if ws not in ("shared", ctx.agent_id):
        return ToolOutcome(f"You can write to shared/ or {ctx.agent_id}/ only.", is_error=True,
                           digest=f"write refused: {ws}/ not yours")
    sha = ctx.put_blob(args.content.encode("utf-8"), "text/plain; charset=utf-8")
    prev = ctx.state.files.get(args.path)
    version = prev["version"] + 1 if prev else 1
    ev = ctx.emit("file_written", {"workspace": ws, "path": rest, "sha": sha, "chars": len(args.content),
                                   "version": version}, source="agent_self_report")
    return ToolOutcome(f"Wrote {args.path} (version {version}, {len(args.content)} chars). Event {ev.event_id}.",
                       digest=f"wrote {args.path} v{version}")


async def read_file(args: ReadArgs, ctx: Any) -> ToolOutcome:
    f = ctx.state.files.get(args.path)
    if f is None:
        return ToolOutcome(f"No file {args.path}.", is_error=True, digest="read failed: no such file")
    text = ctx.get_blob(f["sha"]).decode("utf-8")
    return ToolOutcome(f"{args.path} (version {f['version']}, by {f['author']}):\n{text}",
                       digest=f"read {args.path} v{f['version']}")


async def list_files(args: ListArgs, ctx: Any) -> ToolOutcome:
    ws = args.workspace.lower() if args.workspace else None
    rows = [f"{k} (v{f['version']}, {f['chars']} chars, by {f['author']})"
            for k, f in sorted(ctx.state.files.items()) if ws is None or f["workspace"] == ws]
    return ToolOutcome("\n".join(rows) or "(no files)", digest=f"listed files ({len(rows)})")


TOOLS = [
    Tool("write_file", "Write a file in your workspace (<your name>/...) or the shared one (shared/...).", WriteArgs,
         write_file),
    Tool("read_file", "Read a file from any workspace.", ReadArgs, read_file),
    Tool("list_files", "List files, optionally in one workspace.", ListArgs, list_files),
]

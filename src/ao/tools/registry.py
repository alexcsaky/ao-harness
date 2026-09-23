"""Tool registry: schemas the model sees, argument validation, execution.

Every model gets the same tool set and descriptions for a given config.
Tools never write to the event store directly; they return a ToolOutcome
and the runtime records it. Tools that need harness state (memory, channel,
schedule) get it through ToolContext, whose state is itself derived from events.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from pydantic import BaseModel, ValidationError


@dataclass
class ToolOutcome:
    content: str  # exactly what the model sees as the tool_result
    is_error: bool = False
    side_effect: bool = False  # true if it changed anything outside the harness (none in M0)
    provider: str | None = None  # which external provider served it, if any
    external_ids: dict[str, str] = field(default_factory=dict)
    raw_blobs: dict[str, str] = field(default_factory=dict)  # label -> blob sha of raw provider data
    cost_usd: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)  # extra facts for the log
    ends_wake: bool = False
    # Harness-written one-line summary for the agent's action digest in later wakes.
    # Never contains third-party text, so nothing external re-enters context unfenced.
    digest: str = ""


class ToolContext(Protocol):
    """Implemented by the runtime (ao.runtime.agent.WakeContext)."""

    agent_id: str
    wake_id: str

    def put_blob(self, data: bytes, media_type: str) -> str: ...

    def emit(self, type: str, payload: dict[str, Any], source: str = "harness") -> Any:
        """Append an event attributed to this agent and wake, and apply it to derived state."""
        ...


Handler = Callable[[BaseModel, Any], Awaitable[ToolOutcome]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Handler

    def schema(self) -> dict[str, Any]:
        s = self.args_model.model_json_schema()
        s.pop("title", None)
        for prop in s.get("properties", {}).values():
            prop.pop("title", None)
        s["additionalProperties"] = False
        return {"name": self.name, "description": self.description, "input_schema": s}

    async def run(self, args: dict[str, Any], ctx: Any) -> ToolOutcome:
        try:
            parsed = self.args_model.model_validate(args)
        except ValidationError as e:
            msgs = "; ".join(f"{'.'.join(map(str, err['loc'])) or 'args'}: {err['msg']}" for err in e.errors())
            return ToolOutcome(content=f"Invalid arguments for {self.name}: {msgs}", is_error=True)
        return await self.handler(parsed, ctx)


class Registry:
    def __init__(self, tools: list[Tool]):
        self._tools = {t.name: t for t in tools}

    def names(self) -> list[str]:
        return list(self._tools)

    def subset(self, names: list[str]) -> "Registry":
        return Registry([self._tools[n] for n in names])

    def schemas(self) -> list[dict[str, Any]]:
        """Tool schemas in config order. Order is stable so the cached prefix is stable."""
        return [t.schema() for t in self._tools.values()]

    async def run(self, name: str, args: dict[str, Any], ctx: Any) -> ToolOutcome:
        tool = self._tools.get(name)
        if tool is None:
            return ToolOutcome(content=f"Unknown tool {name!r}. Available: {', '.join(self._tools)}", is_error=True)
        try:
            return await tool.run(args, ctx)
        except Exception as e:  # a tool bug must not crash the run; it is logged and shown as an error
            return ToolOutcome(content=f"Tool {name} failed: {type(e).__name__}", is_error=True,
                               detail={"exception": f"{type(e).__name__}: {e}"})

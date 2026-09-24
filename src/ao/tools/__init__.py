from ao.tools import channel, claims, files, history, memory, subagents, web, worklog
from ao.tools.registry import Registry


def full_registry() -> Registry:
    """Every tool the harness implements. Agents get a subset, in config order."""
    return Registry([*web.TOOLS, *memory.TOOLS, *channel.TOOLS, *claims.TOOLS, *worklog.TOOLS,
                     *files.TOOLS, *history.TOOLS, *subagents.TOOLS])


def registry_for(tool_names: list[str]) -> Registry:
    return full_registry().subset(tool_names)

from ao.tools import (alex, browse, channel, claims, codex, files, history, invoices, jobs, memory, review, sandbox,
                      subagents, web, worklog)
from ao.tools.registry import Registry


def full_registry() -> Registry:
    """Every tool the harness implements. Agents get a subset, in config order."""
    return Registry([*web.TOOLS, *memory.TOOLS, *channel.TOOLS, *claims.TOOLS, *worklog.TOOLS,
                     *files.TOOLS, *history.TOOLS, *subagents.TOOLS,
                     *alex.TOOLS, *review.TOOLS, *sandbox.TOOLS, *browse.TOOLS, *jobs.TOOLS, *codex.TOOLS,
                     *invoices.TOOLS])


def registry_for(tool_names: list[str]) -> Registry:
    return full_registry().subset(tool_names)

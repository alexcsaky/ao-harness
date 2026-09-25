"""Run manifest: everything needed to say exactly what a run was.

Written as the first event of every run. Covers the config hash, harness git
SHA, pinned model IDs, hashes of every prompt and tool schema, the price table
version, library versions and any run flags (such as --ignore-hours).
"""

from __future__ import annotations

import importlib.metadata as md
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

from ao.canonical import hash_obj, sha256_hex
from ao.config import LoadedCondition, autonomy_table_version, condition_fields, config_dump

TRACKED_PACKAGES = ["anthropic", "openai", "httpx2", "pydantic", "fastapi"]


def git_state(root: Path) -> dict[str, Any]:
    def run(*args: str) -> str | None:
        try:
            out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return out.stdout.strip() if out.returncode == 0 else None

    sha = run("rev-parse", "HEAD")
    status = run("status", "--porcelain", "--untracked-files=no")
    return {"sha": sha, "dirty": bool(status) if status is not None else None}


def build_manifest(
    lc: LoadedCondition,
    *,
    run_id: str,
    system_prompts: dict[str, str],
    tool_schemas: dict[str, list[dict]],
    flags: dict[str, Any],
) -> dict[str, Any]:
    cond = lc.condition
    versions = {}
    for pkg in TRACKED_PACKAGES:
        try:
            versions[pkg] = md.version(pkg)
        except md.PackageNotFoundError:
            versions[pkg] = None
    return {
        "run_id": run_id,
        "condition_id": cond.condition_id,
        "config_hash": lc.config_hash,
        "config": config_dump(cond),  # exactly what config_hash covers
        # M5 condition fields in effect (defaults included, so every run states them).
        "condition_fields": condition_fields(cond),
        "file_hashes": lc.file_hashes,
        "harness_git": git_state(lc.root),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "packages": versions,
        "models": {a.id: {"provider": a.model.provider, "model_id": a.model.model_id} for a in cond.agents},
        "system_prompt_hashes": {aid: sha256_hex(p) for aid, p in system_prompts.items()},
        "tool_schema_hashes": {aid: hash_obj(s) for aid, s in tool_schemas.items()},
        "price_table": {"version": lc.price_table.get("version"), "hash": hash_obj(lc.price_table)},
        # The Anthropic API exposes no sampling seed; recorded explicitly so it is not assumed.
        "seeds": {"anthropic": None, "note": "no seed parameter available for these models"},
        "flags": flags,
        "incarnations": {a.id: 1 for a in cond.agents},
        # The effective autonomy table (floor applied); its version is stamped on every event.
        "autonomy_table": cond.gate.table([a.id for a in cond.agents]) if cond.gate else None,
        "autonomy_table_version": autonomy_table_version(cond),
    }

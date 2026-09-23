"""Command line: ao run | verify | reconstruct | cost | ui."""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from datetime import timedelta
from pathlib import Path

APPROVAL_LIMIT_USD = 5.0  # Alex's rule: runs that could spend more than this need his explicit approval


def parse_duration(s: str) -> timedelta:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd])", s.strip())
    if not m:
        raise argparse.ArgumentTypeError("duration like 90s, 10m, 1h or 2d")
    n, unit = float(m.group(1)), m.group(2)
    return timedelta(**{"s": {"seconds": n}, "m": {"minutes": n}, "h": {"hours": n}, "d": {"days": n}}[unit])


def load_keys(env_file: Path) -> dict[str, str]:
    """Keys from the git-ignored .env file only; never the process environment, so a
    globally set key can't silently be used. Values are never printed or logged."""
    from dotenv import dotenv_values

    from ao.runtime.run import KEY_NAMES

    file_vals = dotenv_values(env_file) if env_file.exists() else {}
    return {k: v for k in KEY_NAMES if (v := (file_vals.get(k) or "").strip())}


def cmd_run(args: argparse.Namespace) -> int:
    from ao.clock import RealClock
    from ao.config import load_condition
    from ao.models.anthropic_client import AnthropicClient
    from ao.runtime.run import run

    lc = load_condition(args.config, root=Path.cwd())
    cond = lc.condition
    if cond.budget.run_cap_usd > APPROVAL_LIMIT_USD and not args.approved_over_5:
        print(f"Refusing: run cap is ${cond.budget.run_cap_usd:.2f}, above the ${APPROVAL_LIMIT_USD:.0f} limit that "
              "needs Alex's approval. Re-run with --approved-over-5 once approved.")
        return 2
    keys = load_keys(Path(args.env_file))
    models = {}
    for a in cond.agents:
        if a.model.provider != "anthropic":
            print(f"Refusing: agent {a.id} uses provider {a.model.provider}, which is a stub in milestone 0.")
            return 2
        if "ANTHROPIC_API_KEY" not in keys:
            print("Refusing: ANTHROPIC_API_KEY is not set in .env.")
            return 2
    print(f"condition:   {cond.condition_id}  (config hash {lc.config_hash[:16]})")
    for a in cond.agents:
        print(f"agent:       {a.id}  model {a.model.provider}/{a.model.model_id}  effort {a.model.effort}  "
              f"heartbeat {a.schedule.heartbeat_minutes:g} min")
    print(f"caps:        run ${cond.budget.run_cap_usd:.2f}, day ${cond.budget.daily_cap_usd:.2f}")
    print(f"duration:    {args.duration}   ignore working hours: {args.ignore_hours}")
    print(f"keys set:    {', '.join(sorted(keys)) or 'none'}")
    sys.stdout.flush()

    async def go():
        clients = {a.id: AnthropicClient(api_key=keys["ANTHROPIC_API_KEY"]) for a in cond.agents}
        try:
            return await run(lc, runs_root=Path(args.runs_dir), duration=args.duration, clock=RealClock(),
                             models=clients, keys=keys, ignore_hours=args.ignore_hours)
        finally:
            for c in clients.values():
                await c.close()

    result = asyncio.run(go())
    print(f"run:         {result.run_id}")
    print(f"run dir:     {result.run_dir}")
    print(f"stopped:     {result.stop_reasons}")
    print(f"spent:       ${result.spent_usd:.4f} (harness computed)")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    from ao.store.eventstore import verify

    rep = verify(Path(args.run_dir))
    print(rep.summary())
    return 0 if rep.ok else 1


def cmd_reconstruct(args: argparse.Namespace) -> int:
    from ao.reconstruct import reconstruct

    rep = reconstruct(Path(args.run_dir))
    print(rep.summary())
    return 0 if rep.ok else 1


def cmd_cost(args: argparse.Namespace) -> int:
    from ao.cost import cost_report

    print(cost_report(Path(args.run_dir)).text(args.console_usd))
    return 0


def cmd_cost_by_day(args: argparse.Namespace) -> int:
    from ao.cost import cost_by_utc_day

    grand = 0.0
    for day, models in cost_by_utc_day(Path(args.runs_dir)).items():
        day_total = sum(models.values())
        grand += day_total
        print(f"{day} (UTC)  ${day_total:.5f}   " + ", ".join(f"{m} ${v:.5f}" for m, v in sorted(models.items())))
    print(f"all days          ${grand:.5f}")
    print("Calls made outside runs (e.g. the live smoke test) are not included.")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    import uvicorn

    from ao.ui.app import create_app

    uvicorn.run(create_app(Path(args.runs_dir)), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ao", description="AO harness")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="start a run of a condition")
    r.add_argument("config")
    r.add_argument("--duration", type=parse_duration, default=parse_duration("1h"))
    r.add_argument("--ignore-hours", action="store_true", help="allow wakes outside working hours (logged)")
    r.add_argument("--runs-dir", default="runs")
    r.add_argument("--env-file", default=".env")
    r.add_argument("--approved-over-5", action="store_true", help="Alex approved a run cap above $5")
    r.set_defaults(func=cmd_run)

    v = sub.add_parser("verify", help="check hash chain, JSONL mirror and blobs of a run")
    v.add_argument("run_dir")
    v.set_defaults(func=cmd_verify)

    rc = sub.add_parser("reconstruct", help="re-derive every model request from the log and compare")
    rc.add_argument("run_dir")
    rc.set_defaults(func=cmd_reconstruct)

    c = sub.add_parser("cost", help="cost report from the log")
    c.add_argument("run_dir")
    c.add_argument("--console-usd", type=float, default=None, help="provider console figure to compare with")
    c.set_defaults(func=cmd_cost)

    cd = sub.add_parser("cost-by-day", help="model spend per UTC day across all runs (for console reconciliation)")
    cd.add_argument("--runs-dir", default="runs")
    cd.set_defaults(func=cmd_cost_by_day)

    u = sub.add_parser("ui", help="read-only operator interface on 127.0.0.1")
    u.add_argument("--runs-dir", default="runs")
    u.add_argument("--port", type=int, default=8765)
    u.set_defaults(func=cmd_ui)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

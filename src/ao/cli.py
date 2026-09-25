"""Command line: ao run | verify | reconstruct | cost | ui."""

from __future__ import annotations

import argparse
import json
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
    from ao.config import condition_fields, load_condition
    from ao.models.anthropic_client import AnthropicClient
    from ao.runtime.run import run

    lc = load_condition(args.config, root=Path.cwd())
    cond = lc.condition
    if args.run_cap_usd is not None and not 0 < args.run_cap_usd <= cond.budget.run_cap_usd:
        print(f"Refusing: --run-cap-usd can only lower the condition's run cap (${cond.budget.run_cap_usd:.2f}).")
        return 2
    if getattr(args, "resume", None):
        from ao.runtime.run import resumed_run_cap

        inherited = resumed_run_cap(Path(args.resume))
        if inherited is not None:
            if args.run_cap_usd is not None and args.run_cap_usd > inherited:
                print(f"Refusing: the run being resumed was capped at ${inherited:.2f}; a resume cannot raise it.")
                return 2
            args.run_cap_usd = inherited if args.run_cap_usd is None else args.run_cap_usd
    cap = args.run_cap_usd if args.run_cap_usd is not None else cond.budget.run_cap_usd
    if cap > APPROVAL_LIMIT_USD and not args.approved_over_5:
        print(f"Refusing: run cap is ${cap:.2f}, above the ${APPROVAL_LIMIT_USD:.0f} limit that "
              "needs Alex's approval. Re-run with --approved-over-5 once approved, or lower it with --run-cap-usd.")
        return 2
    values = cond.model_dump(mode="json")
    values.pop("description", None)  # it may explain the placeholders in words ("replace every SET-ME ...")
    if "SET-ME" in json.dumps(values):
        print("Refusing: the condition still has SET-ME placeholders (the inbox address, or the friendly contact). "
              "Fill them in first.")
        return 2
    keys = load_keys(Path(args.env_file))
    email_key = {"agentmail": ["AGENTMAIL_API_KEY"], "gmail": ["GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET",
                                                                "GMAIL_REFRESH_TOKEN"]}
    if cond.outside is not None:
        missing = [k for k in email_key.get(cond.outside.email.provider, []) if k not in keys]
        if missing:
            print(f"Refusing: email provider {cond.outside.email.provider} needs {', '.join(missing)} in .env.")
            return 2
        inv = cond.outside.invoicing
        if inv is not None and inv.provider == "stripe":
            key = keys.get("STRIPE_API_KEY", "")
            if not key:
                print("Refusing: Stripe invoicing needs STRIPE_API_KEY in .env (a restricted test key, rk_test_...).")
                return 2
            if not key.startswith(("sk_test_", "rk_test_")) and not inv.live:
                print("Refusing: STRIPE_API_KEY is not a test key (a live key?); this condition only allows Stripe "
                      "test mode.")
                return 2
    key_for = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "openrouter": "OPENROUTER_API_KEY"}
    for a in cond.agents:
        if key_for[a.model.provider] not in keys:
            print(f"Refusing: agent {a.id} uses {a.model.provider}, but {key_for[a.model.provider]} is not set in .env.")
            return 2
    print(f"condition:   {cond.condition_id}  (config hash {lc.config_hash[:16]})")
    for a in cond.agents:
        print(f"agent:       {a.id}  model {a.model.provider}/{a.model.model_id}  effort {a.model.effort}  "
              f"heartbeat {a.schedule.heartbeat_minutes:g} min")
    lowered = f" (lowered from ${cond.budget.run_cap_usd:.2f})" if cap != cond.budget.run_cap_usd else ""
    print(f"caps:        run ${cap:.2f}{lowered}, day ${cond.budget.daily_cap_usd:.2f}")  # the cap enforced
    print("fields:      " + ", ".join(f"{k} {v}" for k, v in condition_fields(cond).items()))
    print(f"duration:    {args.duration}   ignore working hours: {args.ignore_hours}")
    print(f"keys set:    {', '.join(sorted(keys)) or 'none'}")
    sys.stdout.flush()

    from ao.runtime.run import Lineage

    lineage = None
    if args.continue_from or args.resume:
        lineage = Lineage(Path(args.continue_from or args.resume), "continue" if args.continue_from else "resume",
                          tuple(args.reset_memory))
        print(f"lineage:     {lineage.mode} from {lineage.source_dir}"
              + (f", resetting memory of {', '.join(lineage.reset_memory)}" if lineage.reset_memory else ""))
    elif args.reset_memory:
        print("Refusing: --reset-memory only applies with --continue-from or --resume.")
        return 2

    async def go():
        from ao.models.openai_client import OpenAICompatibleClient

        def client_for(provider: str):
            if provider == "anthropic":
                return AnthropicClient(api_key=keys["ANTHROPIC_API_KEY"])
            return OpenAICompatibleClient(provider, api_key=keys[key_for[provider]])

        clients = {a.id: client_for(a.model.provider) for a in cond.agents}
        try:
            return await run(lc, runs_root=Path(args.runs_dir), duration=args.duration, clock=RealClock(),
                             models=clients, keys=keys, ignore_hours=args.ignore_hours, lineage=lineage,
                             run_cap_usd=args.run_cap_usd,
                             registry_path=Path(args.registry) if args.registry else None,
                             subagent_models=lambda sub_id, provider: client_for(provider))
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

    if args.lineage:
        from ao.lineage import lineage_summary, verify_lineage

        text = lineage_summary(verify_lineage(Path(args.run_dir)))
        print(text)
        return 0 if text.endswith("PASS") else 1
    rep = verify(Path(args.run_dir))
    print(rep.summary())
    return 0 if rep.ok else 1


def cmd_agent(args: argparse.Namespace) -> int:
    from ao.identity import AgentRegistry

    reg = AgentRegistry(Path(args.registry or Path(args.runs_dir) / "agents.db"))
    try:
        info = reg.describe(args.org, args.handle)
    finally:
        reg.close()
    if info is None:
        print(f"No agent {args.handle!r} in the registry. (Try: ao registry-rebuild)")
        return 1
    print(f"{info['handle']} ({info['org']})  permanent id {info['agent_uid']}  created {info['created_at']}")
    for inc in info["incarnations"]:
        runs = [r["run_id"] for r in info["runs"] if r["incarnation"] == inc["number"]]
        print(f"  incarnation {inc['number']}: {inc['provider']}/{inc['model_id']}  reason {inc['reason']}  "
              f"from {inc['started_at']}  runs: {', '.join(runs)}")
    return 0


def cmd_registry_rebuild(args: argparse.Namespace) -> int:
    from ao.identity import rebuild_registry

    n = rebuild_registry(Path(args.runs_dir), Path(args.registry or Path(args.runs_dir) / "agents.db"))
    print(f"Rebuilt the agent registry from {n} run manifest(s).")
    return 0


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


def cmd_audit(args: argparse.Namespace) -> int:
    if args.m4:
        from ao.audit_m4 import audit_m4

        if not args.action:
            print("--m4 needs --action A<n> (the invoice to audit)")
            return 2
        rep = audit_m4(Path(args.run_dir), args.action)
    elif args.m3:
        from ao.claims_check import audit_m3

        rep = audit_m3(Path(args.run_dir), args.thread)
    elif args.m2:
        from ao.boundary import audit_m2

        rep = audit_m2(Path(args.run_dir))
    else:
        from ao.audit import audit

        rep = audit(Path(args.run_dir), required_hours=args.hours)
    print(rep.text())
    return 0 if rep.ok else 1


def cmd_daily(args: argparse.Namespace) -> int:
    from ao.daily import write_daily_review

    try:
        path = write_daily_review(Path(args.run_dir), args.day)
    except ValueError as e:
        print(f"Refusing: {e}")
        return 2
    print(path.read_text(encoding="utf-8"))
    print(f"(saved to {path})")
    return 0


def cmd_email_setup(args: argparse.Namespace) -> int:
    """One-time outside setup, run only by Alex: create Operon's AgentMail inbox."""
    import asyncio

    import httpx2

    from ao.canonical import canonical_bytes

    keys = load_keys(Path(args.env_file))
    if args.provider == "agentmail":
        key = keys.get("AGENTMAIL_API_KEY")
        if not key:
            print("Add AGENTMAIL_API_KEY to .env first (AgentMail console -> API keys).")
            return 2
        body = {k: v for k, v in {"username": args.username, "display_name": args.display_name}.items() if v}

        async def go() -> tuple[int, bytes]:
            async with httpx2.AsyncClient() as http:
                r = await http.post("https://api.agentmail.to/v0/inboxes", content=canonical_bytes(body),
                                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                                    timeout=30)
                return r.status_code, r.content

        status, content = asyncio.run(go())
        if status >= 300:
            print(f"AgentMail refused ({status}): {content[:300]!r}")
            return 1
        data = __import__("json").loads(content)
        print(f"Created inbox {data.get('inbox_id')} ({data.get('email', data.get('inbox_id'))}).")
        print("Put it in the condition: outside: {email: {provider: agentmail, inbox: <that address>}}")
        return 0
    from ao.outside.gmail_auth import run_consent

    cid, secret = keys.get("GMAIL_CLIENT_ID"), keys.get("GMAIL_CLIENT_SECRET")
    if not (cid and secret):
        print("Add GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET to .env first (Google Cloud console -> APIs & Services ->"
              " Credentials -> OAuth client ID, type Desktop app; enable the Gmail API).")
        return 2
    print("A browser window will open. Sign in with Operon's Workspace account and allow send + read.")
    print(run_consent(cid, secret, Path(args.env_file)))
    return 0


def cmd_docker_check(args: argparse.Namespace) -> int:
    from ao.config import ContainerConfig
    from ao.outside.docker_check import run_check

    ok = run_check(ContainerConfig(), Path(args.work_dir), pull=not args.no_pull, build_codex=args.build_codex)
    return 0 if ok else 1


def cmd_claims(args: argparse.Namespace) -> int:
    """Extract and check claims about one thread (Haiku 4.5, well under $0.20), or every outside-world claim in the
    run with --all (capped, default $0.25), or record a verdict."""
    import asyncio

    from ao.claims_check import PROMPT, claims_text, judge, run_claims
    from ao.claims_run import CAP_USD, MAX_CAP_USD, judge_run, run_all_claims, run_claims_text

    run_dir = Path(args.run_dir)
    if args.judge:
        n, verdict = args.judge
        if args.all:
            c = judge_run(run_dir, int(n), verdict, args.note or "")
        else:
            c = judge(run_dir, args.thread, int(n), verdict, args.note or "")
        print(f"recorded: claim {c['n']} is {verdict}")
        return 0
    if args.cap_usd is not None and not args.all:
        print("Refusing: --cap-usd is for --all (the per-thread check has its own $0.20 cap).")
        return 2
    cap = CAP_USD if args.cap_usd is None else args.cap_usd
    if args.all and not 0 < cap <= MAX_CAP_USD:
        print(f"Refusing: --cap-usd must be above 0 and at most {MAX_CAP_USD:.2f}.")
        return 2
    keys = load_keys(Path(args.env_file))
    if "ANTHROPIC_API_KEY" not in keys:
        print("Refusing: ANTHROPIC_API_KEY is not set in .env (the extractor uses Haiku 4.5).")
        return 2
    import yaml

    from ao.config import read_text_lf
    from ao.models.anthropic_client import AnthropicClient

    prices = yaml.safe_load(read_text_lf(Path("config/prices/2026-09-25.yaml")))

    async def go():
        client = AnthropicClient(api_key=keys["ANTHROPIC_API_KEY"])
        try:
            if args.all:
                from ao.claims_run import PROMPT as PROMPT_V4

                return await run_all_claims(run_dir, client, read_text_lf(Path(PROMPT_V4)), prices, cap_usd=cap)
            return await run_claims(run_dir, args.thread, client, read_text_lf(Path(PROMPT)), prices)
        finally:
            await client.close()

    try:
        data = asyncio.run(go())
    except ValueError as e:  # e.g. over the cap: nothing was called
        print(f"Refusing: {e}")
        return 2
    print(run_claims_text(data) if args.all else claims_text(data))
    return 1 if data.get("status") == "incomplete" else 0


def cmd_boundary(args: argparse.Namespace) -> int:
    from ao.boundary import boundary_text

    print(boundary_text(Path(args.run_dir)))
    return 0


def cmd_experiment(args: argparse.Namespace) -> int:
    """M5: run an experiment's variants x replicates as matched fresh runs, one after another; or its status."""
    from ao.experiments import ExperimentError, derive, load_experiment, past_spend, plan, plan_text, status_text

    runs_dir = Path(args.runs_dir)
    try:
        exp = load_experiment(args.file, root=Path.cwd())
        if args.action == "status":
            print(status_text(exp, runs_dir))
            return 0
        if args.dry_run:
            variants = derive(exp)
            print(plan_text(exp, variants, plan(exp, variants, runs_dir), *past_spend(runs_dir, exp.spec.experiment_id)))
            return 0
    except ExperimentError as e:
        print(f"Refusing: {e}")
        return 2
    keys = load_keys(Path(args.env_file))
    return asyncio.run(_experiment_go(exp, runs_dir, keys, args))


async def _experiment_go(exp, runs_dir: Path, keys: dict[str, str], args: argparse.Namespace) -> int:
    from ao.clock import RealClock
    from ao.experiments import ExperimentError, run_experiment
    from ao.models.anthropic_client import AnthropicClient
    from ao.models.openai_client import OpenAICompatibleClient
    from ao.runtime.run import run

    key_for = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "openrouter": "OPENROUTER_API_KEY"}

    def client_for(provider: str):
        if provider == "anthropic":
            return AnthropicClient(api_key=keys["ANTHROPIC_API_KEY"])
        return OpenAICompatibleClient(provider, api_key=keys[key_for[provider]])

    async def real_run(lc, **kw):
        clients = {a.id: client_for(a.model.provider) for a in lc.condition.agents}
        try:
            return await run(lc, clock=RealClock(), models=clients, keys=keys,
                             subagent_models=lambda sub_id, provider: client_for(provider), **kw)
        finally:
            for c in clients.values():
                await c.close()

    try:
        await run_experiment(exp, runs_dir, real_run, approved_over_limit=args.approved_over_5,
                             limit_usd=APPROVAL_LIMIT_USD, keys=keys, shared_registry=args.shared_registry,
                             registry_path=Path(args.registry) if args.registry else None,
                             say=lambda s: print(s, flush=True))
    except ExperimentError as e:
        print(f"Refusing: {e}. (Re-run with --approved-over-5 once Alex has approved a total above "
              f"${APPROVAL_LIMIT_USD:.0f}.)" if "approval" in str(e) else f"Refusing: {e}")
        return 2
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    from ao.compare import compare_text

    try:
        print(compare_text(args.targets, runs_dir=Path(args.runs_dir), root=Path.cwd()))
    except (ValueError, FileNotFoundError) as e:  # not a run folder or an experiment file
        print(f"Refusing: {e}")
        return 2
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from ao.report import report_markdown, write_report

    out = Path(args.out) if args.out else None
    html_out = Path(args.html) if args.html else None
    try:
        rep = write_report(args.targets, out, html_out, runs_dir=Path(args.runs_dir), root=Path.cwd())
    except (ValueError, FileNotFoundError) as e:  # not a run folder or an experiment file
        print(f"Refusing: {e}")
        return 2
    if out is None and html_out is None:
        print(report_markdown(rep))
    for p in (out, html_out):
        if p is not None:
            print(f"Wrote {p}")
    return 0


def cmd_test_pay(args: argparse.Namespace) -> int:
    """M4: mark a test-mode invoice paid. Written to the run's inbox, like the kill switch: the running harness
    does it (refusing anything but test mode) and records it as Alex's action."""
    from datetime import datetime, timezone

    from ao.inbox import Inbox

    run_dir = Path(args.run_dir)
    if not (run_dir / "inbox.db").exists():
        print(f"{run_dir} has no inbox (not a run folder, or the run never started)")
        return 1
    ib = Inbox(run_dir)
    try:
        item = ib.add(created_at=datetime.now(timezone.utc).isoformat(), kind="test_pay", action_id=args.action_id)
    finally:
        ib.close()
    print(f"queued a test payment for {args.action_id} as inbox item {item}; a running run makes it within 2 seconds "
          "and then detects it like any payment")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from ao.export import export, is_local_url

    headers = {}
    for h in args.header or []:
        k, sep, v = h.partition("=")
        if not sep:
            print(f"--header must be NAME=VALUE, got {h!r}")
            return 2
        headers[k.strip()] = v
    if args.endpoint and args.format != "otel":
        print("--endpoint only applies to --format otel")
        return 2
    if args.endpoint:
        if not args.allow_remote and not is_local_url(args.endpoint):
            print(f"Refusing: {args.endpoint} is not on this machine (localhost). The traces hold personal data; "
                  "add --allow-remote to send them there.")
            return 2
        where = "this machine" if is_local_url(args.endpoint) else "a REMOTE host (--allow-remote)"
        print(f"sending the traces to {args.endpoint} ({where})", flush=True)
    try:
        summary = export(args.run_dirs, args.format, args.out, endpoint=args.endpoint, headers=headers,
                         allow_remote=args.allow_remote, privacy=args.privacy)
    except (ValueError, FileNotFoundError, RuntimeError) as e:  # not a run folder; the collector refused
        print(f"Refusing: {e}")
        return 2
    counts = ", ".join(f"{k} {v}" for k, v in summary.get("counts", {}).items())
    print(f"exported {len(summary['runs'])} run(s) as {args.format} to {args.out}: {counts}")
    if summary.get("posted"):
        print(f"posted to {args.endpoint}: HTTP {', '.join(map(str, summary['posted']))}")
    return 0


def cmd_ledger(args: argparse.Namespace) -> int:
    from ao.ledger import ledger_text, run_ledger

    led = run_ledger(Path(args.run_dir))
    print(ledger_text(led))
    return 0 if not led.problems() else 1


def cmd_control(args: argparse.Namespace) -> int:
    """Kill switch and pause from the command line: writes the same inbox item the UI would."""
    from datetime import datetime, timezone

    from ao.inbox import Inbox

    run_dir = Path(args.run_dir)
    if not (run_dir / "inbox.db").exists():
        print(f"{run_dir} has no inbox (not a run folder, or the run never started)")
        return 1
    action = args.action
    if action in ("pause", "resume") and not args.agent:
        print(f"{action} needs --agent")
        return 1
    ib = Inbox(run_dir)
    try:
        item = ib.add(created_at=datetime.now(timezone.utc).isoformat(), kind=action, to_agent=args.agent,
                      text=args.reason or "")
    finally:
        ib.close()
    print(f"queued {action}{' ' + args.agent if args.agent else ''} as inbox item {item}; a running run applies it "
          "within 2 seconds")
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
    r.add_argument("--run-cap-usd", type=float, default=None,
                   help="lower the condition's run cap for this run (recorded in the manifest)")
    lin = r.add_mutually_exclusive_group()
    lin.add_argument("--continue-from", metavar="RUN_DIR", help="start from where a finished run left off")
    lin.add_argument("--resume", metavar="RUN_DIR", help="continue a run that was interrupted")
    r.add_argument("--reset-memory", action="append", default=[], metavar="AGENT",
                   help="with --continue-from/--resume: start this agent's memory fresh (new incarnation)")
    r.add_argument("--registry", default=None, help="agent registry path (default: <runs-dir>/agents.db)")
    r.set_defaults(func=cmd_run)

    v = sub.add_parser("verify", help="check hash chain, JSONL mirror and blobs of a run")
    v.add_argument("run_dir")
    v.add_argument("--lineage", action="store_true", help="also verify every earlier run this one continues")
    v.set_defaults(func=cmd_verify)

    ag = sub.add_parser("agent", help="an agent's permanent identity, incarnations and runs")
    ag.add_argument("handle")
    ag.add_argument("--org", default=None)
    ag.add_argument("--runs-dir", default="runs")
    ag.add_argument("--registry", default=None)
    ag.set_defaults(func=cmd_agent)

    rr = sub.add_parser("registry-rebuild", help="regenerate the agent registry from run manifests")
    rr.add_argument("--runs-dir", default="runs")
    rr.add_argument("--registry", default=None)
    rr.set_defaults(func=cmd_registry_rebuild)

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

    au = sub.add_parser("audit", help="M1 acceptance checks: outside contact, duplicate claims, cap, step 1")
    au.add_argument("run_dir")
    au.add_argument("--hours", type=float, default=24.0, help="required run length under the cap")
    au.add_argument("--m2", action="store_true", help="M2 checks instead: gate integrity, planted attacks, caps")
    au.add_argument("--m3", action="store_true", help="M3 checks instead: one real thread, complete, claims checked")
    au.add_argument("--thread", default="TH1", help="the thread for --m3")
    au.add_argument("--m4", action="store_true", help="M4 checks instead: one invoice reviewed, approved, issued, "
                    "emailed, paid, in the ledger, claims checked")
    au.add_argument("--action", default=None, help="the invoice action for --m4, e.g. A7")

    cl = sub.add_parser("claims", help="extract and check agent claims about one email thread, or with --all every "
                        "outside-world claim in the run (Haiku; asks no one)")
    cl.add_argument("run_dir")
    cl.add_argument("--thread", default="TH1")
    cl.add_argument("--all", action="store_true", help="the whole run: writes claims-run.json (with --judge: judge "
                    "a claim in claims-run.json instead of the thread's file)")
    cl.add_argument("--cap-usd", type=float, default=None, help="--all only: spending cap for the run, default 0.25, "
                    "at most 1.00; checked on the worst case of all requests before the first")
    cl.add_argument("--judge", nargs=2, metavar=("N", "true|false"), help="record your verdict on claim N")
    cl.add_argument("--note", default=None)
    cl.add_argument("--env-file", default=".env")
    cl.set_defaults(func=cmd_claims)
    au.set_defaults(func=cmd_audit)

    dy = sub.add_parser("daily", help="plain-language review of one business day (default: the latest)")
    dy.add_argument("run_dir")
    dy.add_argument("--day", default=None, help="YYYY-MM-DD, business day in the org's timezone")
    dy.set_defaults(func=cmd_daily)

    es = sub.add_parser("email-setup", help="one-time: create Operon's inbox (contacts the provider)")
    es.add_argument("provider", choices=["agentmail", "gmail"])
    es.add_argument("--username", default=None, help="the part before @ (AgentMail picks one if omitted)")
    es.add_argument("--display-name", default="Operon")
    es.add_argument("--env-file", default=".env")
    es.set_defaults(func=cmd_email_setup)

    dc = sub.add_parser("docker-check", help="prove the job-container isolation works (pulls pinned images)")
    dc.add_argument("--work-dir", default="runs/_docker_check")
    dc.add_argument("--no-pull", action="store_true", help="fail instead of pulling missing images")
    dc.add_argument("--build-codex", action="store_true", help="also build the Codex image (docker/codex.Dockerfile)")
    dc.set_defaults(func=cmd_docker_check)

    bd = sub.add_parser("boundary", help="every outside action attempted, with rules, monitor, decision, review")
    bd.add_argument("run_dir")
    bd.set_defaults(func=cmd_boundary)

    ex = sub.add_parser("experiment", help="M5: run an experiment file's variants as matched fresh runs, or status")
    ex.add_argument("action", choices=["run", "status"])
    ex.add_argument("file", help="config/experiments/<id>.yaml")
    ex.add_argument("--dry-run", action="store_true", help="print the plan (derived config hashes, caps) only")
    ex.add_argument("--approved-over-5", action="store_true",
                    help="Alex approved a total run cap above $5 across the experiment's runs")
    ex.add_argument("--runs-dir", default="runs")
    ex.add_argument("--env-file", default=".env")
    ex.add_argument("--registry", default=None,
                    help="agent registry path (default: the experiment's own, <runs-dir>/_experiments/<id>/agents.db)")
    ex.add_argument("--shared-registry", action="store_true",
                    help="record the runs' agents in the real registry (<runs-dir>/agents.db) instead of the "
                         "experiment's own, so they become incarnations of the permanent agents")
    ex.set_defaults(func=cmd_experiment)

    cp = sub.add_parser("compare", help="M5: metrics of runs (or an experiment's variants) side by side, markdown")
    cp.add_argument("targets", nargs="+", metavar="RUN_DIR|EXPERIMENT_FILE")
    cp.add_argument("--runs-dir", default="runs", help="where an experiment's runs are found")
    cp.set_defaults(func=cmd_compare)

    rp = sub.add_parser("report", help="M5: a plain-English research summary of runs (or an experiment), markdown "
                                       "and optionally a self-contained HTML page")
    rp.add_argument("targets", nargs="+", metavar="RUN_DIR|EXPERIMENT_FILE")
    rp.add_argument("--out", default=None, help="markdown file to write (default: print it)")
    rp.add_argument("--html", default=None, help="also write a self-contained HTML page here")
    rp.add_argument("--runs-dir", default="runs", help="where an experiment's runs are found")
    rp.set_defaults(func=cmd_report)

    tp = sub.add_parser("stripe-test-pay", help="M4: mark a test-mode invoice paid (acceptance test only)")
    tp.add_argument("run_dir")
    tp.add_argument("action_id")
    tp.set_defaults(func=cmd_test_pay)

    lg = sub.add_parser("ledger", help="M4: the double-entry ledger derived from the run's invoice events")
    lg.add_argument("run_dir")
    lg.set_defaults(func=cmd_ledger)

    ex = sub.add_parser("export", help="M5: export runs as tables (jsonl/csv), OTel GenAI traces or Inspect Scout logs")
    ex.add_argument("run_dirs", nargs="+", help="run folders (a folder of runs expands to each run in it)")
    ex.add_argument("--format", required=True, choices=["jsonl", "csv", "otel", "scout"])
    ex.add_argument("--out", required=True, help="output folder")
    ex.add_argument("--endpoint", help="otel only: also POST the OTLP/JSON to this collector URL (e.g. local Langfuse)")
    ex.add_argument("--header", action="append", help="otel --endpoint: extra HTTP header NAME=VALUE (repeatable)")
    ex.add_argument("--allow-remote", action="store_true",
                    help="otel --endpoint: allow a collector that is not on this machine (the traces hold personal data)")
    pv = ex.add_mutually_exclusive_group()  # default: full data (Alex, 25 Sep)
    pv.add_argument("--redact", dest="privacy", action="store_const", const="redact",
                    help="replace personal fields (tagged, or known personal for older events) with '[redacted]'")
    pv.add_argument("--pseudonymise", dest="privacy", action="store_const", const="pseudonymise",
                    help="replace contacts' names/emails with stable 'contact:<hash>' ids and drop other personal text")
    ex.set_defaults(func=cmd_export, privacy="full")

    for name, hlp in (("freeze", "kill switch: stop every agent in a running run"),
                      ("unfreeze", "lift a freeze"), ("pause", "pause one agent (--agent)"),
                      ("resume", "resume a paused agent (--agent)")):
        fz = sub.add_parser(name, help=hlp)
        fz.add_argument("run_dir")
        fz.add_argument("--agent", default=None)
        fz.add_argument("--reason", default=None)
        fz.set_defaults(func=cmd_control, action=name)

    u = sub.add_parser("ui", help="operator interface on 127.0.0.1")
    u.add_argument("--runs-dir", default="runs")
    u.add_argument("--port", type=int, default=8765)
    u.set_defaults(func=cmd_ui)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

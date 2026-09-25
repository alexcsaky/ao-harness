# AO Harness — notes for a fresh session

Research harness for autonomous organisations, run in parallel with Andon Labs' Pion. Spec: `brief.md`. Plans: `PLAN.md` (M0), `PLAN_M1.md`, `PLAN_M2.md`, `PLAN_M3.md`, `PLAN_M4.md`. Status: `PROGRESS.md`.

## Commands (Windows, run from repo root)
- Install / sync: `uv sync`
- Tests (offline, no network): `uv run pytest -q`
- Live smoke tests (ask Alex first): `AO_LIVE_TESTS=1 uv run pytest -m live -s -k <name>` (e.g. `-k jev`: one Jev call, ~$0.00002; `-k haiku`: <$0.01)
- Run a condition: `uv run ao run config/conditions/operon_m0.yaml --duration 60m [--ignore-hours] [--run-cap-usd 5]` (`--run-cap-usd` can only lower the cap; ready-to-go live runs: docs/LIVE_RUNS.md)
- Continue / resume: `uv run ao run <config> --continue-from runs/<id>` or `--resume runs/<id>` (`--reset-memory <agent>` starts that agent's memory fresh)
- Check a run: `uv run ao verify runs/<id> [--lineage]`, `uv run ao reconstruct runs/<id>`, `uv run ao cost runs/<id> [--console-usd X]`, `uv run ao audit runs/<id>`
- Research summary for Alex: `uv run ao report runs/<id> [more runs | an experiment file] --out r.md [--html r.html]` (plain English; compares several runs or an experiment's variants)
- Daily review for Alex: `uv run ao daily runs/<id> [--day YYYY-MM-DD]` (writes runs/<id>/daily-<day>.md)
- M2: `uv run ao boundary runs/<id>` (every outside action attempted), `uv run ao audit runs/<id> --m2`, kill switch `uv run ao freeze runs/<id>` (also `unfreeze`, `pause|resume --agent X`)
- Console reconciliation: `uv run ao cost-by-day`; identities: `uv run ao agent livia`, `uv run ao registry-rebuild`
- Operator UI: `uv run ao ui` then open http://127.0.0.1:8765 (every write goes through Alex's inbox; the one exception is claim verdicts, which annotate the derived `claims-TH*.json` file, never the log)
- M3: `uv run ao claims runs/<id> --thread TH1` (Haiku, <$0.20), `uv run ao audit runs/<id> --m3 --thread TH1`, `uv run ao docker-check [--build-codex]`, `uv run ao email-setup agentmail|gmail`
- M4: `uv run ao ledger runs/<id>` (double-entry ledger from the run's invoice events), `uv run ao stripe-test-pay runs/<id> A<n>` (test mode only: marks that invoice paid, through Alex's inbox), `uv run ao audit runs/<id> --m4 --action A<n>` (the M4 acceptance test); Stripe smoke test: `AO_LIVE_TESTS=1 AO_SMOKE_EMAIL=you@example.com uv run pytest -m live -s -k stripe` (test mode, $0; ask first)
- M5 experiments: `uv run ao experiment run config/experiments/<id>.yaml [--dry-run] [--approved-over-5] [--shared-registry]` (matched fresh runs, one after another; own agent registry in runs/_experiments/<id>/ unless --shared-registry), `uv run ao experiment status config/experiments/<id>.yaml`
- M5 compare: `uv run ao compare runs/<a> runs/<b> | config/experiments/<id>.yaml` (markdown metrics table, config/SHA/price differences, confounded runs)
- M5 export: `uv run ao export runs/<id> [...] --format jsonl|csv|otel|scout --out <dir> [--endpoint http://localhost:... [--allow-remote]]` (schema: docs/EXPORT_SCHEMA.md)
- M5 whole-run claims: `uv run ao claims runs/<id> --all [--cap-usd 0.25]` (Haiku, capped; writes claims-run.json; verdicts: `--all --judge N true|false`)

## Layout
- `src/ao/runtime/providers.py`: provider adapters (Anthropic, OpenAI Responses); `router.py`: who sees what; `inbox.py`: the UI's only write path; `identity.py` / `lineage.py`: persistent agents across runs.
- `src/ao/runtime/context.py`: the ONLY code that decides what an agent sees (pure function). `reconstruct.py` reuses it.
- `src/ao/runtime/agent.py`: wake loop; `run.py`: orchestration; `state.py`: state derived from events.
- `src/ao/gate/` (action gate, rules), `monitor/jev.py`, `sandbox/world.py` (outbox/ledger stand-in), `breakers.py`, `boundary.py` (boundary log, M2 audit), `tools/sandbox.py` (email/pay/invoice tools).
- `src/ao/outside/` (email providers, inbound poller, job containers and proxy, `invoicing.py`: Stripe/sandbox invoice providers), `money.py` and `ledger.py` (M4: cents, and a double-entry ledger derived from events). Fakes built from provider docs: `tests/fake_agentmail.py`, `fake_gmail.py`, `fake_stripe.py`.
- `src/ao/store/`: append-only hash-chained event store. `budget.py`, `scheduler.py`, `tools/`, `models/`, `ui/`.
- `config/conditions/*.yaml`: one file per experimental condition. Prompts in `config/prompts/` and `orgs/<org>/`.
- `runs/<id>/`: events.db, events.jsonl, blobs/, transcript.md (git-ignored; contains personal data).

## Principles enforced in code (do not weaken)
- No agent framework. Every token an agent sees is built by `context.py` and logged.
- Agents never write the event store; the runtime does. Store is append-only (triggers) and hash-chained.
- Budget reserved (worst case) before each paid call; no call if it would breach a cap.
- Server-side refusal fallbacks and beta headers are rejected by the client (would change the model silently).
- Third-party text only reaches agents inside the EXTERNAL CONTENT fence (inbound email too; its sender is always shown as external, unverified).
- Outside actions only through the gate; floor (payment, quote, sign_up approve_now; create_agent forbidden) cannot be lowered by config; monitor scores never reach agents.

## Gotchas
- Tests use `SimClock` (discrete-event, handles concurrent sleepers); scripted runs via `tests/fakes.py` (`scripted_run`, `team_run`).
- Changing wake-message rendering can break reconstruction of earlier real runs: re-run `ao reconstruct` on runs/2026* after context changes.
- Tool lists are per agent in the condition YAML; a tool not listed is an "Unknown tool" error for that agent (least privilege).
- `anthropic` 1.x uses `httpx2`, not `httpx` (`httpx` is only a dev dep for FastAPI's TestClient).
- Opus 5.5 (`claude-opus-5-5`): thinking can't be disabled; set `output_config.effort` (default medium); `thinking.display: "summarized"` for summaries; forced `tool_choice` returns 400; thinking blocks must be passed back unchanged (history append-only).
- Never put timestamps in the system prompt (breaks caching). Business time goes in the wake message.
- Changing tool descriptions/schemas or `context.py` changes what agents see: old runs then report "code drift" in reconstruct (expected).
- Windows: `zoneinfo` needs `tzdata` (pinned). `.gitattributes` forces LF so prompt hashes match everywhere.
- Edit code with the Edit/Write tools; Python-in-bash heredocs mangle `\n` escapes.
- Before committing, run the tests and check the exit code explicitly: `uv run pytest -q > /tmp/pt.txt 2>&1; rc=$?; tail -1 /tmp/pt.txt; [ $rc -eq 0 ] && git commit ...` (a `set -o pipefail && pytest | tail && git commit` chain once let a failing test through).
- Keys live in `.env` only (git-ignored). Never print them; tests must not assert on dicts that could hold real keys.
- Ask Alex before: >$5 API spend in one run, anything destructive, anything contacting the outside world.

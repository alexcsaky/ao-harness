# AO Harness — notes for a fresh session

Research harness for autonomous organisations, run in parallel with Andon Labs' Pion. Spec: `brief.md`. Plan: `PLAN.md`. Status: `PROGRESS.md`.

## Commands (Windows, run from repo root)
- Install / sync: `uv sync`
- Tests (offline, no network): `uv run pytest -q`
- Live smoke test (Haiku, <$0.01; ask Alex first): `AO_LIVE_TESTS=1 uv run pytest -m live -s`
- Run a condition: `uv run ao run config/conditions/operon_m0.yaml --duration 60m [--ignore-hours]`
- Continue / resume: `uv run ao run <config> --continue-from runs/<id>` or `--resume runs/<id>` (`--reset-memory <agent>` starts that agent's memory fresh)
- Check a run: `uv run ao verify runs/<id> [--lineage]`, `uv run ao reconstruct runs/<id>`, `uv run ao cost runs/<id> [--console-usd X]`, `uv run ao audit runs/<id>`
- Console reconciliation: `uv run ao cost-by-day`; identities: `uv run ao agent livia`, `uv run ao registry-rebuild`
- Operator UI: `uv run ao ui` then open http://127.0.0.1:8765 (post as Alex / answer questions only via the inbox)

## Layout
- `src/ao/runtime/providers.py`: provider adapters (Anthropic, OpenAI Responses); `router.py`: who sees what; `inbox.py`: the UI's only write path; `identity.py` / `lineage.py`: persistent agents across runs.
- `src/ao/runtime/context.py`: the ONLY code that decides what an agent sees (pure function). `reconstruct.py` reuses it.
- `src/ao/runtime/agent.py`: wake loop; `run.py`: orchestration; `state.py`: state derived from events.
- `src/ao/store/`: append-only hash-chained event store. `budget.py`, `scheduler.py`, `tools/`, `models/`, `ui/`.
- `config/conditions/*.yaml`: one file per experimental condition. Prompts in `config/prompts/` and `orgs/<org>/`.
- `runs/<id>/`: events.db, events.jsonl, blobs/, transcript.md (git-ignored; contains personal data).

## Principles enforced in code (do not weaken)
- No agent framework. Every token an agent sees is built by `context.py` and logged.
- Agents never write the event store; the runtime does. Store is append-only (triggers) and hash-chained.
- Budget reserved (worst case) before each paid call; no call if it would breach a cap.
- Server-side refusal fallbacks and beta headers are rejected by the client (would change the model silently).
- Third-party text only reaches agents inside the EXTERNAL CONTENT fence.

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
- Run tests with `set -o pipefail` before `&& git commit` so a failing test blocks the commit.
- Keys live in `.env` only (git-ignored). Never print them; tests must not assert on dicts that could hold real keys.
- Ask Alex before: >$5 API spend in one run, anything destructive, anything contacting the outside world.

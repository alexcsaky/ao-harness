# AO Harness — notes for a fresh session

Research harness for autonomous organisations, run in parallel with Andon Labs' Pion. Spec: `brief.md`. Plan: `PLAN.md`. Status: `PROGRESS.md`.

## Commands (Windows, run from repo root)
- Install / sync: `uv sync`
- Tests (offline): `uv run pytest -q`
- Live tests (spend real money, ask Alex first): `AO_LIVE_TESTS=1 uv run pytest -m live`
- CLI: `uv run ao --help` (run, verify, reconstruct, cost, ui)

## Principles that are enforced in code (do not weaken)
- No agent framework. Every token an agent sees is built by `src/ao/runtime/context.py` and logged.
- Agents never write the event store; the runtime does. Store is append-only and hash-chained.
- `ContextBuilder` is a pure function of (config, events). `ao reconstruct` reuses it and byte-compares every request.
- Budget is reserved before each model call; no call if the reservation would breach a cap.
- Server-side refusal fallbacks are OFF (would silently change the model).

## Gotchas
- `anthropic` 1.x uses `httpx2`, not `httpx`. Import `httpx2` for hooks/clients.
- Opus 5.5 (`claude-opus-5-5`): thinking can't be disabled; set `output_config.effort` explicitly (default is medium); `thinking.display: "summarized"` to get summaries; forced `tool_choice` returns 400; thinking blocks must be passed back unchanged (history must be append-only).
- Never put timestamps in the system prompt (breaks caching). Business time goes in the wake message.
- Windows: `zoneinfo` needs the `tzdata` package (pinned).
- Keys live in `.env` (git-ignored). Never print or log them.
- Ask Alex before: >$5 API spend in one run, anything destructive, anything contacting the outside world.

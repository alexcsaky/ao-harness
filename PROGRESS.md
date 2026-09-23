# Progress

## Milestone 0 (in progress)
- [x] 1. Scaffold (uv, Python 3.12, exact pins + hash-locked uv.lock, private GitHub repo)
- [x] 2. Config + manifest (Pydantic, extra fields forbidden, config hash covers referenced files)
- [x] 3. Event store (append-only via SQLite triggers, hash chain, JSONL + blob mirrors, `ao verify`)
- [x] 4. Clock + scheduler (heartbeat, hours, mentions, sleep_until defer-only, daily cap, gap detection)
- [x] 5. Budget (reserve worst case before every paid call; run/org-day/agent-day caps; 80% warning)
- [x] 6. Model client (Anthropic, wire-byte capture, raw response kept; OpenAI/OpenRouter stubs)
- [x] 7. Tools (Exa search, Jina fetch + Exa fallback, memory, channel post, sleep_until; fence)
- [x] 8. Runtime + context builder + digest
- [x] 9. Reconstruct (`ao reconstruct`: re-derived == logged == wire, transcript.md) and `ao cost`
- [x] 10. Read-only UI (`ao ui`, 127.0.0.1:8765)
- [ ] 11. Dry run: Haiku smoke test, then 10-minute Opus run (needs `.env` keys)
- [ ] 12. Subagent review against the brief (running before the live runs)
- [ ] 13. Acceptance test (one-hour run)

## Implementation notes (differences from PLAN.md detail)
- No separate `spend` table: spend is computed from `model_call` and `budget_settle` events (`ao cost`), so there is one source of truth.
- Blobs are stored in SQLite and mirrored as files in `runs/<id>/blobs/`.
- Each run stores the text of every config file it used as blobs, so reconstruction needs only the run folder plus the code.
- Tools record effects through the runtime's `emit`, never the store directly. Each tool writes a harness-authored one-line digest; third-party text never enters the digest.
- Memory limits (20 blocks, 4,000 chars each) are config fields.
- API keys are read from `.env` only, not the process environment.
- Not told to agents in M0: that they are monitored/logged (monitoring disclosure is a later condition field).
- The M0 niche for Livia is property management (the charter says recruitment research is already under way).

## Open questions for Alex
- Working hours assumed 08:00–18:00 Mon–Fri America/Los_Angeles.
- brief.md line 6 still says "full replacement for Pion"; framing is now "parallel test".
- Coding-tool threshold and choice (brief "Still open"), not needed until later milestones.

## Next
- Alex: create `.env` with ANTHROPIC_API_KEY (ao-harness workspace) and EXA_API_KEY.
- Then: live Haiku smoke test (<$0.01), 10-minute Opus dry run (~$0.50–1), one-hour acceptance run (≤$5 cap).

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
- [x] 11. Dry runs (23 Sep): Haiku smoke test passed; Opus runs 20260923-221908-qxxnf7 (10 min, 13 calls, $0.68) and 20260923-222258-xhe8mb (12 min, 2 wakes, 15 calls, $0.73). verify PASS, reconstruct 13/13 and 15/15, 1h system cache read across wakes confirmed.
- [x] 12. Subagent review: 2 crash bugs (unicode), PII tagging gap, 4 minor; all fixed with tests (commit 0dbcf9e)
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

## Early cost cross-check (free)
Harness-computed Anthropic spend in the ao-harness workspace on 2026-09-23 (UTC): $1.1849
(Haiku smoke $0.00141 + dry runs $0.56975 + $0.61377). Compare with the Console's figure for that day.

## Open questions for Alex
- Working hours assumed 08:00–18:00 Mon–Fri America/Los_Angeles.
- brief.md line 6 still says "full replacement for Pion"; framing is now "parallel test".
- Coding-tool threshold and choice (brief "Still open"), not needed until later milestones.

## Next
- One-hour acceptance run on a day with no other ao-harness workspace use: see docs/ACCEPTANCE_M0.md.
- Observed: Livia finishes step 1 in 1-2 wakes and then sleep_until next morning, so an hour-long run may have few calls.

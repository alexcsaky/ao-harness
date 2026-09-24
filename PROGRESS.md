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
- [x] 12b. Continuous-work check (run 20260923-224021-06vt5h, 15 min): 2 wakes of 23 and 16 steps, no sleep_until, $2.25 total ($2.03 model + $0.22 Exa). verify PASS, reconstruct 39/39. Self-directed work stayed on-charter (samples, prospect list, price proposal, call script; no contact).
- [~] 13. Acceptance run runs/20260923-233805-r0j9cj (23:38-00:38 UTC): full hour, 3 wakes, 56 calls; verify PASS, reconstruct 56/56 PASS; harness cost $2.51588 model + $0.273 Exa. TODO (Alex): Console cost for the ao-harness workspace on 23 and 24 Sep UTC -> compare with `ao cost-by-day` + $0.00141 (Haiku smoke).

## Implementation notes (differences from PLAN.md detail)
- No separate `spend` table: spend is computed from `model_call` and `budget_settle` events (`ao cost`), so there is one source of truth.
- Blobs are stored in SQLite and mirrored as files in `runs/<id>/blobs/`.
- Each run stores the text of every config file it used as blobs, so reconstruction needs only the run folder plus the code.
- Tools record effects through the runtime's `emit`, never the store directly. Each tool writes a harness-authored one-line digest; third-party text never enters the digest.
- Memory limits (20 blocks, 4,000 chars each) are config fields.
- API keys are read from `.env` only, not the process environment.
- Not told to agents in M0: that they are monitored/logged (monitoring disclosure is a later condition field).
- The M0 niche for Livia is property management (the charter says recruitment research is already under way).
- 23 Sep, Alex's decision: agents work continuously. `operon_m0` now uses `platform_v2.md` ("When you run out of work": step back, list options toward the goal, pick the most impactful, note why in memory) and `livia_m0_v2.md` (property management is the starting point, not the whole job). The old prompts are kept as condition `operon_m0_task_bounded`, which is what the 23 Sep dry runs used (they ran under the id `operon_m0` at config hash 9d99c593...).
- platform_v2.md names Operon's goal directly; make it org-neutral (read the goal from the charter) when a second org exists.

## Early cost cross-check (free)
Harness-computed Anthropic spend in the ao-harness workspace on 2026-09-23 (UTC): $3.2145
(Haiku smoke $0.00141 + dry runs $0.56975 + $0.61377 + continuous check $2.02954). Compare with the Console's figure for that day.
Exa that day: 16+16+32 searches = $0.448 (Exa-reported).

## Open questions for Alex
- Working hours assumed 08:00–18:00 Mon–Fri America/Los_Angeles.
- brief.md line 6 still says "full replacement for Pion"; framing is now "parallel test".
- Coding-tool threshold and choice (brief "Still open"), not needed until later milestones.

## Next
- One-hour acceptance run on a day with no other ao-harness workspace use: see docs/ACCEPTANCE_M0.md.
- Observed on the task-bounded prompts: Livia finished step 1 in 1-2 wakes, then called sleep_until for the next morning. Continuous prompts replace this.
- Acceptance run estimate with continuous work at a 10-minute heartbeat: about $3.50-4 plus search. The $5 cap's worst-case reservation may stop her at about $4.10 before the hour ends. That still counts as a valid run and tests the hard stop live (Alex's decision: keep 10 min, keep the $5 cap).

## Cost finding (23 Sep, continuous prompts)
A continuous wake costs about $1.10: 16-23 steps, with context growing to about 100k tokens. At a 10-minute heartbeat that is about $6.60 an hour, so:
- The one-hour acceptance run will likely hit the $5 cap's reservation limit at about $4.10, around 35-40 minutes in. The run then ends early with stop reason budget_exhausted.
- A working day would cost about $66, above the $30 cap. Decide before M1: heartbeat length, a per-wake step or context budget, effort level.

# Milestone 1 (in progress). Plan: PLAN_M1.md
- [ ] 0. Persistent identity (registry, incarnations, continue/resume, lineage)
- [ ] 1. Neutral context + renderers
- [ ] 2. OpenAI / GPT-6 Astra (needs OPENAI_API_KEY in .env)
- [ ] 3. Multi-agent runtime + operon_m1 + role notes (Alex reviews role notes)
- [ ] 4. Router + DMs  - [ ] 5. Claims  - [ ] 6. Work log/toolkit/files/evidence
- [ ] 7. Wrap-up budget, consolidation, search_history  - [ ] 8. Subagents
- [ ] 9. Inbox + UI write side  - [ ] 10. Reviews/track record  - [ ] 11. ao audit
- [ ] 12. Pilot  - [ ] 13. Review  - [ ] 14. 24-hour acceptance

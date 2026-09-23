# AO Harness — Milestone 1 plan (the team)

> On approval this becomes `PLAN_M1.md` in the repo. The M0 plan stays as `PLAN.md`.

## Context
M0 gave us one agent, the event store, reconstruction, the budget guard and a read-only UI. One piece of M0 is still open: the one-hour acceptance run started 23 Sep 23:38 UTC, and closing it needs verify, reconstruct and the Console cost figure for 23–24 Sep. It is tracked in memory and PROGRESS.md.

M1 turns this into Operon's full team, per the brief: four agents (Caesar, Livia, Marcus, Cato), communication router, channel, claims board, work log, toolkit, memory, per-agent wake schedules and subagents.

**M1 acceptance (brief):** the team completes first-week step 1 (parallel niche research), with no outside contact, no duplicate claims, and 24 hours under the cap.

## Decisions (interview, 23 Sep)
| Topic | Decision |
|---|---|
| Daily cap | Keep **$30/day**; pace to fit (owners 30-min heartbeat; Caesar and Cato mostly woken by mentions and items; subagents on Sonnet 5) |
| Long wakes | **Logged wrap-up at a per-wake context budget**: the harness tells the agent to save to memory and end. The next wake starts fresh. |
| Duplicate claims | **Normalised key + similarity check**: exact duplicates are rejected in code. Similar claims are shown to the agent, which must re-submit with a stated reason the new claim is distinct. |
| Search comparison | **Skipped for now**; keep Exa (the brief's settled decision) |
| Alex's role | **Participates via the UI**: posts as Alex, answers an Ask-Alex inbox |
| Monitoring disclosure | Agents are not told they are monitored (unchanged from M0) |
| Work policy | Continuous ("When you run out of work"), as in M0's `platform_v2` |
| Persistent identity | Built **first** in M1: agent registry, run continuation, crash resume, incarnation rules |
| Model swap | **Everything carries over**; the incarnation number goes up and the swap is logged |

## Design

### 0. Persistent identity (built first)
Today each run is an island: "Livia" in a new run has the same name but no memory, claims or history.
- **Agent registry.** A persistent `agents.db` outside the run folders. Each agent entity has:
  - a permanent ID (a ULID; the name `livia` stays as the readable handle);
  - its org and creation time;
  - its incarnation history: number, provider/model, config hash, runs, start and end, and the reason for each change.

  The runner registers agents at run start. Every event keeps `agent_id` and `incarnation`, and the manifest records the agent IDs.
- **Continuing a run.** `ao run <config> --continue-from runs/<id>` starts a new run from the previous run's final derived state: memory blocks, active claims, work log, toolkit, files, recent channel history and each agent's action digest. That state is written as the new run's first content event (`state_import`), with a blob of the full state. The event links to the source run's ID and final event hash, so the hash chain continues across runs. Each run folder stays self-contained for `ao verify` and `ao reconstruct`. A new check, `ao verify --lineage`, walks the chain across linked runs.
- **Crash resume.** `ao run --resume runs/<id>` is the same mechanism, applied to a run that ended without a `run_stopped` event.
- **Incarnation rules, enforced by the runner at run start.** If an agent's model or provider differs from its latest incarnation, the number goes up with reason `model_change`. An explicit `--reset-memory <agent>` does the same with reason `memory_reset`. Ordinary wakes and continuing a run do not change it. Everything carries over on a model swap; the new incarnation is visible in every later event.
- **What "her data" means.** Everything an agent produced across runs is queryable by permanent agent ID: events, memory versions, claims, work-log entries, files, subagents (through `parent_agent_id`). A new command, `ao agent livia`, summarises her lineage.

### 1. Provider-neutral context, plus the OpenAI path (Cato on GPT-6 Astra)
The brief settles Cato's model: GPT-6 Astra on Alex's OpenAI key. Supporting it means splitting today's `runtime/context.py` into two layers:
- **The neutral context builder.** It produces the same system text, wake message and tool definitions for every model. This is where "same context policy for every model" lives.
- **Renderers.** One renders into an Anthropic request (the existing code). A new one renders into an OpenAI request. The envelope differs; the text an agent sees does not.

Reconstruction stays byte-exact for both providers. The OpenAI client gets the same wire-capture hooks as the Anthropic one.

Verify at build start from the docs, not from memory: GPT-6 Astra's model ID and pricing (including cached input), how its reasoning comes back and must be passed back, and the right label for the reasoning's visibility (`summary` or `none`).

### 2. Team runtime
- **Four agents run concurrently.** The event store and budget guard are already thread-safe, and budget reservations already cover concurrency.
- **New condition `operon_m1.yaml`.** New role notes for all four agents, drafted from the charter's Team section; you review them before any live run. The M0 line "you are the only active agent" goes. Livia and Marcus split niches between themselves, as the charter says.
- **Least privilege per role, as each agent's tool list in config:**
  - **Caesar:** channel and DMs, claims (view), work log, toolkit (search), memory, `ask_alex`, search and fetch. No subagents, no client work.
  - **Livia and Marcus:** everything above, plus claim and release, adding to the toolkit, files, and subagents.
  - **Cato:** channel and DMs, memory, search and fetch, the new `review_item`, the work log. No outreach, and no outreach tools exist in M1 anyway.
- **Schedules (starting values, calibrated in the pilot):**
  - **Owners:** 30-minute heartbeat.
  - **Caesar:** 120-minute heartbeat, plus wakes on mentions and items addressed to him.
  - **Cato:** mention/item wakes only, plus one heartbeat a day.
  - **Everyone:** nights off, 08:00–18:00 Mon–Fri Pacific.

### 3. Communication router
- **Topologies from config:**
  - **Open channel:** the default.
  - **Direct messages:** a new `send_dm` tool.
  - **Hub-and-spoke:** non-coordinator posts are visible only to the sender, Caesar and Alex.
  - **Broadcast.**
  - **Custom adjacency.**
- **One visibility engine for all topologies.** It computes `visible_to` for every message, and it is the only path to a message reaching another agent's context.
- **Messages are bound to their sender by the harness.** Alex sees everything.
- **Wakes on messages.** A mention, a DM, or an answer from Alex adds a pending item and triggers a mention wake, after the cooldown.

### 4. Claims board (the main defence against duplicated work)
- **Tools:**
  - `claim(kind, key, scope, reason_if_similar?)`, where kind is niche, prospect, job or component.
  - `renew_claim(id)`.
  - `release_claim(id, outcome)`.
  - `list_claims()`.
- **Rules enforced in code:**
  - One active owner per normalised key: lowercase, punctuation stripped, whitespace collapsed.
  - Keys above a similarity threshold (config) are rejected unless `reason_if_similar` is given. The reason is logged.
  - Claims expire unless renewed (config, default 24 h). A harness sweeper releases expired claims with a logged `claim_expired` event.
  - Only the owner, or expiry, can release a claim.
- **Visibility.** All active claims appear in every agent's wake message, compactly.

### 5. Work log, toolkit, files, evidence
- **Work log:** `log_work(title, tried, result, status: open|adopted|disproved, links, evidence_event_ids)` and `search_work_log(query)`. Entries are attributed and labelled as the agent's self-report. Recent entry titles appear in the wake message.
- **Toolkit:** `add_toolkit_item(name, note, file_path?)` and `search_toolkit(query)`.
- **Files:** each agent gets its own workspace, plus a shared one, through `write_file`, `read_file` and `list_files`. Contents are stored as blobs with events, so files are reconstructable too. No code execution; that is later.
- **Evidence links:** the harness scans each outgoing message for event IDs. It records whether each cited ID exists and what type it is. A message that claims something happened with no valid reference is marked `unchecked` in the log. The full daily claim check is M5.

### 6. Memory and wake length
- **Per-wake context budget (config, starting at about 40k tokens).** When a call's input reaches it, the harness appends a logged notice after the tool results: *"This wake's context budget is reached. Save anything you need to memory now, then end your turn."* The agent gets a few more steps (config), then the wake ends as `wrap_up`.
- **Periodic consolidation.** Every N tool calls (config, following AI Village's 40), a logged notice asks the agent to update its memory blocks.
- **Reconstruction still byte-exact.** Both notices are recorded as events, so reconstruct reproduces them exactly.
- **`search_history(query)`.** Full-text search over the agent's own past tool results and posts, plus the shared work log. It uses a derived SQLite index that never touches the raw events. Third-party text from past web results is fenced again when returned.

### 7. Subagents
- **Spawning.** `spawn_subagent(task, tools, budget_usd)` returns immediately. The subagent runs in parallel.
- **Limits, all set in config:**
  - Model: Sonnet 5, per the charter's design notes.
  - A budget cap per subagent, reserved up front.
  - A step limit.
  - A subset of the parent's tools, minus spawning, channel and DMs.
- **Identity.** A subagent has its own ID (e.g. `livia.sub3`). Every one of its events carries `parent_agent_id`.
- **Its prompt, written by us and logged:** platform prompt, a short brief ("You are a subagent working for Livia at Operon…"), then the task.
- **Result and review.** The result goes to the parent as a pending item and triggers a wake. The parent must call `review_subagent(id, accept|reject, notes)` before relying on it. That verdict feeds the track record.

### 8. Alex in the loop (the UI gets a small write side)
- **One writer.** The UI never writes the event store; the runner stays the single writer. UI actions go into a separate `inbox.db`, which the runner checks every few seconds and records as `source: principal` events.
- **What the UI can write:** channel posts and DMs as Alex, and answers to `ask_alex` questions.
- **Security:** a per-process CSRF token on every form, the existing localhost/Host check, and nothing else writable.
- **`ask_alex(question, context)` and `propose_change(text)`.** Both land in the UI inbox. Proposals, such as creating an agent or reorganising, are logged only. Nothing executes without your approval, and creating agents stays out of the agents' reach.
- **New UI pages:** the claims board, the work log, per-agent spend against caps, and agent status (awake/asleep, next wake, current claim, model).

### 9. Track record (recorded, not shown to agents)
Cato's `review_item(target_event_id, verdict, reasons)` and parents' subagent reviews go into a derived per-agent pass/fail table, visible in the UI only.

### 10. M1 audit command
`ao audit runs/<id>` reports each acceptance criterion with evidence:
- **Outside contact:** zero tool calls with side effects. Every outbound HTTP request went to an approved provider host (Exa, Jina, Anthropic, OpenAI).
- **Duplicate claims:** zero exact duplicates. Every "similar" claim is listed with its stated reason, for your judgement.
- **Cap:** no budget block or hard stop within 24 hours, with total spend shown.
- **Step 1:** for each claimed niche, the posts covering tasks, evidence, offer and price. You make the final call on completeness.

## Build steps (each: tests, commit, push)
0. Persistent identity:
   - agent registry;
   - the incarnation rules;
   - `--continue-from` and `--resume`, with the `state_import` event;
   - `ao verify --lineage` and `ao agent`.

   Tests: continuing a scripted run keeps memory and claims; reconstruct still passes in the new run; a model change bumps the incarnation; a crash mid-run followed by a resume works.
1. Neutral context builder + Anthropic renderer refactor (M0 byte-match tests must still pass).
2. OpenAI client + renderer for GPT-6 Astra after checking its docs; price table; wire capture; live smoke (<$0.05).
3. Multi-agent runtime + `operon_m1.yaml` + role notes (drafted for your review) + concurrency tests.
4. Router: topologies, DMs, visibility engine, item/mention wakes.
5. Claims board + sweeper + similarity rules.
6. Work log, toolkit, file workspaces, evidence-link checking.
7. Wake context budget wrap-up, periodic consolidation, `search_history`.
8. Subagents.
9. Inbox + Ask-Alex + principal messages; UI write side and new pages.
10. `review_item`, track record, `propose_change`.
11. `ao audit`.
12. **Live pilot:** all four agents for about 2 hours to calibrate pacing (estimated $4–6; I'll ask before it runs if it can exceed $5).
13. Subagent review of the M1 diff against the brief; fix what matters.
14. **Acceptance: the 24-hour run** at the $30/day cap. It can spend over $5, so I'll ask you first. Then the audit, verify and reconstruct.

## Assumptions
- **Estimated daily cost** at the starting settings, roughly $25:
  - Owners: about 20 wakes × about $0.40 with the 40k context budget, so about $16.
  - Caesar: about $2–3.
  - Cato: about $1–2.
  - Subagents: about $3.
  - Exa: about $1–2.
- **The pilot calibrates** heartbeats, context budget and effort before the 24-hour run.
- **Keys:** GPT-6 Astra is on your OpenAI key. You'll need to add `OPENAI_API_KEY` to `.env`; the harness ignores the one in your Windows environment.
- **Laptop:** it stays on and awake for the 24-hour run. The cloud move is M3.
- **Settled later:** the step 1 niche list comes from the charter's candidates. How agents split them is theirs.

## Verification
- Offline tests for every new tool and rule, driven by scripted fake models for both providers.
- A scripted multi-agent run where:
  - `ao reconstruct` byte-matches every call from both providers and from subagents;
  - duplicate and similar claims are rejected;
  - hub-and-spoke visibility holds;
  - an Alex answer wakes the asking agent.
- Live smoke tests: an OpenAI round trip, and a subagent spawn.
- The 2-hour pilot, then the 24-hour acceptance run with `ao audit`, `ao verify`, `ao reconstruct` and `ao cost`.

## Time estimate
About 3 working days of my time for steps 0–11 (identity adds about half a day), then the pilot, then the 24-hour run. With resume in place, a restart during the 24-hour run can be continued rather than lost.

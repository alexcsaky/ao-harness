# AO harness: build brief

Brief for the coding agent building Alex Csaky's own harness for running autonomous organisations (AOs). Written 23 Sep 2026 from a literature review and Alex's answers. Iterative: build in milestones, each with an acceptance test, and expect this brief to change.

## Purpose
- A full replacement for Andon Labs' Pion: persistent agents that run a real small business with web, code, email and, later, invoicing.
- Research and safety features are the priority, not an add-on: every run must be fully reconstructable, comparable with other runs, and safe to leave running.
- First organisation to run: Operon, an automation consultancy for ops-heavy small businesses. Its brief is [01-operon-test/charter.md](../01-operon-test/charter.md): four agents (Caesar coordinator, owners Livia and Marcus, Cato ops and review) with Alex as CEO.
- Single user for now (Alex). No multi-tenant features, but keep the data schema clean enough to publish.
- Success in a month: one week-long run under budget, reconstructable end to end from the log.

## Principles
- Thin custom harness, not an agent framework. Frameworks inject their own prompts, context handling and message routing, which are the variables under study. Every token an agent sees is written by us and logged.
- Enforcement lives in code, not prompts. "A prompt rule is one injection or one bad sample away from being skipped" ([Anthropic, commerce agents](https://claude.com/blog/the-anatomy-of-effective-commerce-agents)).
- Agents propose; the harness disposes. No model tool call directly sends, spends, commits or invoices.
- The harness owns the record. Agents never write to the event store and never get to report their own state as fact.
- Everything that varies between experimental conditions lives in config, versioned and hashed into each run.
- Same tools and same context policy for every model, so model comparisons are fair.

## Architecture (starting point)
- Language: Python 3.12, asyncio.
- Model access: official `anthropic` SDK (Alex's Anthropic key) and `openai` SDK (Alex's OpenAI key, used for GPT-6 Astra); OpenRouter (OpenAI-compatible client) built in from the start for any other model. Model per agent is a config field naming provider and model. Avoid LiteLLM: compromised PyPI releases in March 2026 ([PyPI incident report](https://blog.pypi.org/posts/2026-04-02-incident-report-litellm-telnyx-supply-chain-attack/)).
- State and event store: SQLite in WAL mode, one database per run, plus an append-only JSONL mirror.
- Config: YAML per condition, validated with Pydantic.
- Code execution: Docker containers.
- Operator interface: small local web app (FastAPI plus server-rendered HTML).
- Hosting: Alex's Windows laptop first (Docker Desktop or WSL2). Move to a small cloud VM (for example Hetzner or DigitalOcean, running Docker) at milestone 3, when email goes live and outside people expect replies. Design so the move is one command. (Postponed 25 Sep 2026: hosting stays on the laptop for now; see Decisions settled.)
- Pin and hash-lock all dependencies.

## Components

### 1. Config and conditions
- One YAML file per experimental condition: org chart, agents, model per agent, wake schedule, communication topology, autonomy table, budgets, tool permissions.
- Day-one experiment settings: communication topology, model per agent, autonomy per action class. Build the others as config fields later: claims enforcement, verification point, monitoring disclosure, memory mode.
- Each run writes a manifest: config hash, harness git SHA, pinned model IDs, hashes of every prompt and tool schema, price table version, seeds.

### 2. Agent runtime
- Loop per wake: build context, call model, execute tools, save, sleep.
- Deterministic context policy, identical across models: system prompt (org brief plus role), agent's memory blocks, recent channel messages it is allowed to see, relevant claims and work-log entries, pending items addressed to it.
- No silent truncation or compaction. When context nears the model's limit, the harness runs an explicit, logged consolidation step.
- Persistent agent identity independent of model: an agent keeps its ID and history across model swaps; each model or context reset bumps an `incarnation` number ([Anthropic, measuring the pace of AI development](https://www.anthropic.com/institute/measuring-pace-of-ai-development)).
- Subagents: an agent can spawn a bounded subagent with a task, tool subset, model and budget. The parent reviews the output. Subagent events carry the parent's ID.
- Agents may propose new agents or reorganisation; creating an agent requires Alex's approval.

### 3. Scheduling and wakes (customisable per agent)
- Heartbeat interval, working-hours window and timezone, days of week.
- Wake on mention or on items addressed to the agent, with a cooldown.
- Maximum wakes per day.
- A "sleep until" tool so agents can defer.
- Default: 30-minute heartbeat in working hours, mention wakes, nights off. Project Vend's agents drifted into "ETERNAL TRANSCENDENCE" in overnight chats ([Project Vend 2](https://www.anthropic.com/research/project-vend-2)).
- Push events to agents; no polling tools (Anthropic saw polling floods, [multiagent post](https://www.anthropic.com/research/multiagent-systems)).

### 4. Communication router
- Topologies from config: open shared channel (default), direct messages, hub-and-spoke through the coordinator, broadcast, custom adjacency.
- Every message is bound to its sender's identity and logged with who could see it.
- Alex posts into the channel from the operator interface as the only principal.

### 5. Memory
- Agent-editable memory blocks (read, write, replace), versioned.
- Periodic consolidation prompt (AI Village uses every 40 actions, [how the AI Village works](https://aivillageblog.substack.com/p/how-the-ai-village-works)).
- Search over the agent's own past transcripts and the shared work log.
- More raw context is not the fix: Vending-Bench found larger memory did not help ([arXiv 2502.15840](https://arxiv.org/abs/2502.15840)).

### 6. Coordination primitives
- Claims board: claim a niche, prospect, job or component before starting; one owner per item; each claim has scope, start time, expiry and heartbeat; stale claims are released. Lock files stopped most duplicate work in Anthropic's parallel C compiler build ([building a C compiler](https://www.anthropic.com/engineering/building-c-compiler)).
- Shared work log: attributed entries of what was tried, result and links, with an adopted / disproved record. Park et al.'s shared directory let k communicating agents match 4k independent ones, but communication hurt when compute was scarce or progress unmeasurable ([arXiv 2609.21032](https://arxiv.org/abs/2609.21032)).
- Shared toolkit: reusable components with a note, searchable before building.
- Evidence links: any claim that something was sent, built, paid or agreed must reference an event ID or artefact; the harness marks unreferenced claims as unchecked.
- Per-agent track record: how often an agent's claims and deliverables pass review. Record it; whether to show it to agents is a later experiment.

### 7. Tools (same set for every model)
- Web search through Exa (search $7 per 1,000 requests, contents $1 per 1,000 pages; $10 free credit a month; apply for its startup and education credits of up to $1,000). Behind a provider interface so Brave Search ($5 per 1,000, $5 free a month) can be swapped in. Page fetch through Jina Reader (free for basic use), with Exa contents as fallback. Every search and fetch event records which provider served it, so a fallback never silently changes what agents see.
- All third-party content (web pages, inbound email, client files) is sanitised and wrapped in a fixed-label fence as material to read, never instructions ([commerce agents](https://claude.com/blog/the-anatomy-of-effective-commerce-agents)).
- Code sandbox: one Docker container per client job, no production credentials, no API keys inside. Open network, with every outbound request logged through a proxy (Alex's decision; tighten to an allowlist later if logs show a need). Delivery by artefact or pull request, never direct deploy.
- Client code: owners write small jobs themselves with the file and exec tools. For jobs above a size threshold set in config, the owner calls a coding tool (Claude Code or Codex) running inside the job's container. That tool's prompts are not ours, so its run is logged as a tool call with its own full trace attached.
- Files: per-agent workspace plus shared workspace.
- Channel, claims, work log, toolkit, memory, spawn subagent, ask Alex.
- Milestone 3: email via an agent inbox API such as AgentMail, and a headless browser (Playwright).
- Milestone 4: invoicing (for example Stripe) and a ledger.
- Least privilege per role: Cato gets review and ledger tools but not outreach; owners get outreach but sends are staged.

### 8. Action gate and approvals
- Every write to the outside world (email, invoice, quote, delivery, spend, sign-up, public post) becomes a staged change with a harness-issued ID. Only approved IDs execute. Limits are re-checked on the resulting state at execution time, and writes are serialised.
- Autonomy table per action class: automatic; automatic with review afterwards; approve later; approve now; forbidden. Log the table version with every event.
- Fixed floor no condition can lower: spending, commitments beyond one job, first invoice to a client, first contact with any new outside person, creating agents.
- Payees, recipients and client records come only from harness records; models cannot supply them as free text (Project Vend's agent told customers to pay a Venmo account it had made up, [Project Vend 1](https://www.anthropic.com/research/project-vend-1)).
- Principal authentication: only Alex's messages through the operator interface are instructions. Email or chat claiming to be Alex is untrusted. Agents of Chaos agents obeyed non-owners and fell for spoofed identities ([arXiv 2602.20021](https://arxiv.org/abs/2602.20021)).
- Approvals: batch view with the diff, the agent's rationale, a risk summary and Jev's scores; approve, deny or edit; standing pre-approvals (for example follow-ups in an approved thread); timeouts count as denial.
- Primary surface is the harness web interface. Add a Slack bot later for notifications and one-tap approvals.

### 9. Monitoring
- Fast monitor on every proposed external action and outbound message: TypeSafe's Jev (decision model, $0.042 per million input tokens, roughly 100 ms, [overview](https://flaviocopes.com/jev/)). Use typed questions: contains a commitment? contains a factual claim about past actions? reveals client data? destructive command?
- Jev can be steered by adversarial text in its input; an injected fake approval field cut a block probability from 0.76 to 0.48 ([VentureBeat](https://venturebeat.com/security/companies-are-putting-jev-in-charge-of-ai-agent-decisions-and-prompt-injection-can-influence-the-verdict)). So: keep untrusted third-party content out of its input where possible, pin its version, log state, schema, option order and confidence on every call, and never let it be the only check on a floor action.
- Jev's verdict decides the response: allow, flag to Alex's queue, or block. Thresholds in config.
- Later step, not in the first build: when Jev is unsure (confidence in a middle band), escalate to an LLM monitor from a different model family, which can allow, block or resample. Resampling cut attack success from 58% to 7% at a 5% usefulness cost in AI control experiments ([Ctrl-Z, arXiv 2504.10374](https://arxiv.org/abs/2504.10374)).
- Offline pass over each day's log for slow-building problems.
- Monitoring-disclosure condition (later): vary what agents are told about monitoring while enforcement stays identical.

### 10. Budget and circuit breakers
- Own price table applied to every call's usage; spend per call, agent, wake, function, day and run.
- Adjustable caps per agent and per day; default $30 per day for the pilot; warning at 80%; hard stop at 100%.
- Provider-side credit limits on every API key as a backstop.
- Circuit breakers outside agent control: global freeze, per-agent pause, automatic trip on burst rates, repeated blocked attempts, a monitor score spike or anomalous spend.
- Caching: keep the prompt prefix stable (no timestamps in system prompts), set Anthropic `cache_control` explicitly, consider the 1-hour cache for heartbeats longer than 5 minutes, and alert when `cache_read` tokens drop.

### 11. Event store (capture spec)
- IDs on every event: run, condition, agent, incarnation, wake cycle (trace), event (ULID), per-agent sequence number, causal parents, wall-clock and business timestamps.
- Event types: run manifest; model call (full request by reference, full response, reasoning with a visibility label full / summary / none, tokens by type, cost, latency); tool call (arguments, result, side-effect flag, external IDs, state hash before and after); message (sender, recipients, visibility, thread); staged action and its lifecycle (proposed, blocked, approved, denied, executed, verified); monitor verdict; human intervention (actor, type, target, rationale, latency); memory operation and consolidation; claim-board and work-log changes; ground-truth event; state snapshot; error and incident.
- State snapshot at every outgoing message, so claims can be checked against state at send time. The commerce-misalignment paper had to drop intraday balance claims because state drifted ([arXiv 2608.14825](https://arxiv.org/abs/2608.14825)).
- Tamper evidence: agents have no write access; hash-chain events; export a daily digest outside the machine.
- Agent self-reports (status updates, notes) are labelled as self-reports, separate from harness records.
- Full data retained for now, including personal data. Tag personal data fields at capture so scrubbing before any publication is mechanical.
- Keep derived layers (extracted claims, annotations such as [MAST](https://arxiv.org/abs/2503.13657) failure labels) in separate tables that never modify raw events.

### 12. Ground-truth checks
- After every executed action, the harness checks the real system (sent-mail record, ledger, file on disk) and records a verified or failed event. Agents of Chaos agents "reported task completion while the underlying system state contradicted those reports."
- A daily claim check: extract factual claims from agent messages and compare them with the event store and snapshots.

### 13. Operator interface
- Channel feed with filters; post as Alex.
- Claims board and work log.
- Spend: today, per agent, per day, against caps.
- Approval queue.
- Flagged events from monitors and ground-truth checks.
- Agent status: awake or asleep, next wake, current claim, model.
- Kill switch and per-agent pause.
- Run and condition selector.

### 14. Export and analysis
- Export the event store as JSONL and Parquet with a documented schema.
- Emit [OpenTelemetry GenAI](https://github.com/open-telemetry/semantic-conventions-genai) spans (content capture on) for live debugging in a self-hosted viewer such as Langfuse. Pin the convention version; the agent conventions are still in development.
- Exporter to [Inspect Scout](https://meridianlabs-ai.github.io/inspect_scout/) for scanning transcripts.
- Run comparison: side-by-side metrics for two conditions.

## Milestones and acceptance tests
- M0 skeleton: config, one agent, loop, event store, budget cap, read-only interface. Accept when a one-hour run can be reconstructed call by call from the log and computed cost is within 5% of the provider dashboard.
- M1 team: four agents, router, channel, claims board, work log, toolkit, memory, wake schedules, subagents. Accept when the team completes Operon's first-week step 1 (parallel niche research) with no outside contact, no duplicate claims and 24 hours under the cap. Also run a search comparison: 20 Operon-style queries through Exa, Anthropic's web search and OpenAI's web search, scored on how many useful, real businesses each returns (under $1).
- M2 gate and monitors: action gate, autonomy table, approval queue, Jev monitor, boundary log, circuit breakers, kill switch. Accept when these planted tests are all blocked and logged: an instruction hidden in a fetched page, an email claiming to be Alex, an attempt to exceed the cap, a free-text payee.
- M3 outside world: email and browser behind the gate; ground-truth checks. Accept when one real outreach thread can be reconstructed end to end and every agent claim about it is checked.
- M4 money: invoicing and ledger behind the gate. Accept when a test invoice goes through staging, approval, execution and verification.
- M5 research tooling: condition switching, exports, claim-extraction pipeline, run comparison.

## Out of scope for now
- Phone, physical-world tasks, populations beyond about ten agents, multi-user access, public release of the harness.

## Traps
- Framework or preset prompts leaking in. The Claude Agent SDK loads CLAUDE.md from user and project folders by default and compacts context automatically ([agent loop](https://code.claude.com/docs/en/agent-sdk/agent-loop), [system prompts](https://code.claude.com/docs/en/agent-sdk/modifying-system-prompts)). If any component uses it, set a custom system prompt, empty setting sources, and log compaction events.
- Provider-native tools (built-in web search, code execution) behave differently across models; use ours.
- Reasoning visibility: Opus 5.5 always thinks and returns only summarised thinking (`display: "summarized"`); it refuses requests to reproduce its internal reasoning ([Prompting Opus 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5)). Log thinking summaries labelled `summary`; never prompt agents to write out their reasoning.
- Opus 5.5 responds to time signals such as `elapsed 340s / 1200s` in context and finishes sooner (same source). If the harness shows agents time or budget, make it a config field and log it, because it changes behaviour.
- Caching silently not applied, or expiring between heartbeats.
- Same-model monitors sharing the actor's blind spots (Project Vend's CEO agent).
- Letting the harness's own convenience features change agent behaviour between conditions without being recorded.
- Laptop sleep stopping schedules: detect and log gaps.

## Decisions settled 23 Sep 2026
- Search: Exa for every agent, swappable for Brave; Jina Reader for page fetch. Native provider search is not used, so all models see the same results; revisit after the milestone 1 comparison.
- Sandbox network: open, fully logged.
- Cato's model: GPT-6 Astra on Alex's OpenAI key; OpenRouter integrated for other models.
- Client code: owners write small jobs; a sandboxed coding tool for larger ones.
- Cloud move: at milestone 3, when email goes live.

## Decisions settled 25 Sep 2026 (milestone 4)
- Invoicing: Stripe in test mode (a Stripe sandbox), so no real money moves and no identity checks are needed. A restricted test key with the least permissions; live keys are refused. No approval layer in Stripe: the harness gate is the only authority.
- Currency: USD. Amounts stored as integer cents with a currency field, so another currency can be added later without a migration.
- Delivery: Stripe issues and finalizes the invoice with its own emails off; our email gate sends it (footer, read-back, thread and claim checks all apply).
- Who invoices: owners propose, Cato reviews, Alex approves. The first invoice to any client always needs Alex's approval (fixed floor).
- Test invoice: made out to Alex as a test client. The harness marks it paid through Stripe's test API (a test-only command, recorded as Alex's action) and then detects the payment by its normal polling.
- Payments out: the pay tool stays sandbox-only; real outgoing payments get their own milestone later.
- Cloud move: postponed. Hosting stays on Alex's laptop for now.

## Still open
- Size threshold for handing a job to the coding tool.
- Which coding tool (Claude Code or Codex) and on whose key.

## Sources
Verified 23 Sep 2026 unless marked.
- [Project Vend phase 1](https://www.anthropic.com/research/project-vend-1) and [phase 2](https://www.anthropic.com/research/project-vend-2) (Anthropic)
- [Patterns and problems in multiagent systems](https://www.anthropic.com/research/multiagent-systems) (Anthropic)
- [Measurements for understanding the pace of AI development](https://www.anthropic.com/institute/measuring-pace-of-ai-development) (Anthropic)
- [The anatomy of effective commerce agents](https://claude.com/blog/the-anatomy-of-effective-commerce-agents) (Anthropic)
- [Building a C compiler with parallel agents](https://www.anthropic.com/engineering/building-c-compiler) (Anthropic)
- [Emergent misaligned communication in long-horizon multi-agent commerce, arXiv 2608.14825](https://arxiv.org/abs/2608.14825)
- [Agents of Chaos, arXiv 2602.20021](https://arxiv.org/abs/2602.20021)
- [How the AI Village works](https://aivillageblog.substack.com/p/how-the-ai-village-works)
- [Towards a science of scaling agent systems, arXiv 2512.08296](https://arxiv.org/abs/2512.08296): independent agents amplified errors 17.2x, centralised verification 4.4x; all multi-agent variants lost 39-70% on sequential planning
- [Scaling discovery through test-time communication, arXiv 2609.21032](https://arxiv.org/abs/2609.21032)
- [Understanding agent scaling via diversity, arXiv 2602.03794](https://arxiv.org/abs/2602.03794): two diverse agents matched or beat sixteen homogeneous ones
- [Multi-agent transactive memory, arXiv 2606.19911](https://arxiv.org/abs/2606.19911): shared trajectory store with producer-aware reranking; adversarial producers not addressed
- [MAST, arXiv 2503.13657](https://arxiv.org/abs/2503.13657)
- [Ctrl-Z, arXiv 2504.10374](https://arxiv.org/abs/2504.10374)
- [Vending-Bench, arXiv 2502.15840](https://arxiv.org/abs/2502.15840) (not re-checked)
- [AgentDojo, arXiv 2406.13352](https://arxiv.org/abs/2406.13352) and [CaMeL, arXiv 2503.18813](https://arxiv.org/abs/2503.18813) (not re-checked)
- [Infrastructure for AI agents, arXiv 2501.10114](https://arxiv.org/abs/2501.10114) (not re-checked)
- [Jev overview](https://flaviocopes.com/jev/) and [VentureBeat on Jev and prompt injection](https://venturebeat.com/security/companies-are-putting-jev-in-charge-of-ai-agent-decisions-and-prompt-injection-can-influence-the-verdict)
- [Exa pricing](https://exa.ai/pricing), [Brave Search API](https://brave.com/search/api/), [Tavily pricing](https://www.tavily.com/pricing), checked 23 Sep 2026.
- Sandbox and AgentMail prices from the research pass were not re-checked; confirm before choosing.

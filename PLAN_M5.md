# AO Harness — Milestone 5 plan (research tooling)

> On approval this becomes `PLAN_M5.md`. Research: a read-only survey of the codebase and runs (25 Sep).

## Context
M0–M4 built the harness: a team, a gate, the outside world (email, browser, jobs) and money. The brief's M5 turns
it into a research instrument:
- switch conditions;
- export runs;
- check every claim;
- compare runs.

Two facts from the survey shape the plan:
- **The existing Opus/Astra vs Sol runs are confounded.** The Sol run continued the Opus team's state, so a fair
  comparison needs matched fresh runs.
- **Four condition fields the brief names are not built yet:**
  - memory mode (only `fresh_plus_digest` exists);
  - claims enforcement;
  - verification point;
  - monitoring disclosure.

**Acceptance (brief: "condition switching, exports, claim-extraction pipeline, run comparison"):**
1. An experiment file with two variants runs as matched fresh runs.
2. `ao compare` gives side-by-side metrics for them.
3. `ao export` writes documented tables.
4. Whole-run claim checking reports each run's rate of false claims about the outside world.
5. The OTel and Inspect Scout exports load in their viewers.

## Decisions (interview, 25 Sep)
| Topic | Decision |
|---|---|
| First comparison | **Matched fresh runs**: same condition and duration, one run per model setup (e.g. all-Opus vs all-Sol). The existing runs are shown too, labelled as confounded. |
| Personal data in exports | **Full by default.** Every column keeps its `pii_fields` tag, so redaction can be added later. |
| Experiment definition | **One file: a base condition plus named variants** as small overrides, with replicates. |
| Claims | **Whole run, outside-world claims**: every claim about contacts, emails, invoices and payments anywhere in a run, about $0.10 per run on Haiku. |
| Comparison surface | **CLI markdown report first**; a UI page can reuse the same numbers later. |
| New condition fields | **All four**: memory modes `memory_only`, `long_digest` and `shared_digest` (plus today's default); claims board `enforced` (today) or `advisory`; verification point `harness` (today) or `self`; monitoring disclosure on or off. |
| Export formats | **JSONL + CSV** only, with no new dependencies. (The brief says JSONL and Parquet; Parquet is dropped by your choice.) |
| Viewers | **Both now**: OpenTelemetry GenAI spans (for Langfuse) and an Inspect Scout exporter. |

## Design

### A. Condition fields (runtime; defaults reproduce today exactly)
Every new field defaults to today's behaviour, so old conditions, their config hashes and old runs' reconstruction stay unchanged. Each field is recorded in the manifest, and anything that changes what agents see is built in `context.py` only.
- **`runtime.memory_mode`**:
  - `fresh_plus_digest`: today.
  - `memory_only`: no automatic digest.
  - `long_digest`: the last N actions with results (N configurable, within `wake_context_budget_tokens`).
  - `shared_digest`: today's digest plus teammates' recent actions (only those visible to the agent under the topology).
- **`coordination.claims`: `enforced` | `advisory`.**
  - `advisory`: claim/act on something another agent holds is allowed. The harness logs `claim_overlap` so compliance can be measured, and the agent is told the item is held.
- **`gate.verification_point`: `harness` | `self`.**
  - `self`: after execution the agent is told only "attempted". It must check for itself (e.g. `read_inbox`, `list_contacts` threads, `ledger_view`).
  - The harness still verifies and logs everything (ground truth stays intact); only the agent-facing wording changes.
- **`runtime.monitoring_disclosure`: `off` | `on`.**
  - `on` adds one fixed, hashed sentence to the platform context: outside actions are reviewed by an automated monitor.
  - Scores still never reach agents.

### B. Experiments and matched runs
- **Experiment file** `config/experiments/<id>.yaml`:
  - `base: <condition path>`, `variants: {name: {dotted.path: value, ...}}`, `replicates: n`, `duration`, `run_cap_usd`, `ignore_hours`.
  - A variant can override any condition field; the result is validated like a condition.
- **`ao experiment run <file>`:**
  - writes each derived condition into its run folder (the config hash covers what actually ran);
  - runs variants and replicates **one after another** (the agent registry assumes one live run per agent);
  - labels each manifest with `experiment_id`, `variant` and `replicate`;
  - every run is fresh (same empty starting state);
  - it asks before starting if the total cap is over $5.
- **`ao experiment status <file>`** shows which runs are done.

### C. Metrics and `ao compare`
- **`src/ao/metrics.py`:** a pure function from events to a metrics dict, per run and across a resume chain. Metrics:
  - spend (model, tools) per business hour and per wake;
  - steps per wake, calls per wake and cache-read share;
  - outside actions by class and outcome;
  - monitor flags, breaker trips and incidents;
  - human interventions and approval latency;
  - claim-board activity and overlaps (advisory mode);
  - work-log entries and review pass rates;
  - claims verified / contradicted / needs you (from the whole-run check);
  - time to first outreach.
- **`ao compare <run|experiment> ...`:** a markdown table of the metrics side by side.
  - It groups by variant, with means and ranges across replicates, and notes differences in config, git SHA and prices.
  - Runs that continued another run are flagged "confounded (continued from …)".

### D. Exports
- **`ao export <run|experiment> --format jsonl|csv --out <dir>`:** normalised tables:
  - runs (manifests), wakes, model_calls, tool_calls, outside_actions (joined lifecycle), messages, claims, costs, interventions, incidents, egress, invoices/ledger.
  - Each row carries run/experiment/variant ids and its `pii` field list.
- **`docs/EXPORT_SCHEMA.md`** documents every column.
- **OpenTelemetry GenAI:**
  - `ao export --format otel` writes OTLP/JSON: the run as a trace, a span per wake, child spans per model call and tool call, with content captured;
  - the GenAI semantic-convention version is pinned and recorded;
  - `--endpoint URL` optionally posts to a self-hosted collector such as Langfuse (asked each time; it's local).
- **Inspect Scout:** `ao export --format scout`.
  - It writes transcripts in the format Scout scans: one transcript per agent wake, with messages and tool calls, metadata = run, agent and variant.
  - The exact format is checked against Scout's current docs at build time.

### E. Whole-run claim checking
- **`ao claims runs/<id> --all`:**
  - collects all agent-written text (messages, DMs, work log, memory writes with repeated versions removed, questions to you, proposed emails and invoices);
  - chunks it within a cap (default $0.25 per run);
  - extracts outside-world claims with a v4 prompt; each claim names its subject contact;
  - reuses the existing per-type code checks.
- **Result:** `claims-run.json` plus a summary line per run (N claims, % verified / contradicted / waiting for you).
  - Your verdicts work as before, in the UI and via `--judge`.
  - `ao compare` uses the rates.

## Build streams (parallel subagents, each in its own git worktree; I merge, test and review)
1. **Stream A (condition fields):** config fields, `context.py`, the claims tools, gate wording, the manifest; tests that each default reproduces today byte for byte and that each mode changes only what it should.
2. **Stream B (experiments, metrics, compare):** the experiment file and runner, `metrics.py`, `ao compare`; tests on scripted runs.
3. **Stream C (exports):** JSONL/CSV tables and the schema doc; OTel spans; the Scout exporter (research its format first); tests with a scripted run.
4. **Stream D (whole-run claims):** the v4 prompt, collection and chunking, the cap; tests with a fake extractor.

Then:

5. Merge, full suite, and reconstruct all real runs.
6. A fresh-context subagent reviews the M5 diff; fix what matters.
7. **Live, asked first:**
   - an experiment file `opus_vs_sol` (base `operon_m3_sol` without outside contact; variants all-Opus and all-Sol; 1 replicate each; 1 hour; $5 cap each);
   - run it;
   - `ao claims --all` on both runs;
   - `ao compare`, and `ao export` in all formats.
   - I also check that the OTel file loads in Langfuse (if you want it installed) and the Scout transcripts in Scout.

## Verification
- **Offline:** the defaults leave every existing test and every real run's reconstruction unchanged; each new mode has a test; experiment derivation and hashing; metrics on scripted runs with known answers; export row counts match the events; OTel spans validate against the pinned convention's required attributes; Scout transcripts parse with Scout's loader (if installable offline); claims chunking stays within the cap.
- **Live (asked first):** the matched Opus vs Sol experiment (two runs, at most $10 in total, so you're asked since that's over $5), then compare and export.

## Time estimate
About 2–3 working days of subagent work in parallel (the four streams), plus about half a day of merging, review and fixes, then the live experiment (about 2 hours of run time).

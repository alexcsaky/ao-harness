# Export schema

Generated from `src/ao/export.py` (`TABLES`); `tests/test_m5_export.py` checks this file matches. Export schema version 1.

`uv run ao export <run_dir> [<run_dir> ...] --format jsonl|csv|otel|scout --out <dir> [--redact | --pseudonymise]`

- **jsonl**: one `<table>.jsonl` per table below, one JSON object per row, columns in the order listed.
- **csv**: one `<table>.csv` per table, with a header row. Empty cell = null; lists, objects and booleans are JSON (`true`, `["a"]`); everything else is plain text. Same rows and values as JSONL.
- **otel**: `traces.otlp.json`, OTLP/JSON traces with OpenTelemetry GenAI spans; see the end of this file.
- **scout**: Inspect eval logs (`.eval`) that Inspect Scout reads directly; see the end of this file.

Every export also writes `export-manifest.json` (format, runs, row counts). Personal data is kept in full (Alex, 25 Sep); the `pii` column says which parts of each row are personal or third-party data so they can be scrubbed mechanically before any publication. Blobs referenced by SHA-256 (requests, responses) are in `runs/<id>/blobs/` and are not copied.

## Privacy options

Default: full data. Two options scrub personal data before anything is written (every format, and the manifest records which was used as `privacy`: full, redact or pseudonymise):

- **--redact**: every value at a personal path becomes `[redacted]`. Ids and labels inside it are kept (`action_id`, `amount_usd`, `class`, `client_id`, `consent`, `contact_id`, `currency`, `harness_thread_id`, `id`, `job_id`, `kind`, `payee_id`, `provider`, `step`, `thread_id`, `tool`, `verified`, `version`, `visibility`, `workspace`), and so are numbers, booleans and the shape of lists and objects, so the tables still join and count. Derived tables' `col:<name>` columns are redacted the same way. Then, anywhere in the output, every email address and every known person's name (from the contact records, inbound mail senders and email targets; a name's bracketed part is also matched without it) becomes `[redacted]`: a mention in an untagged field (a gate finding, a digest) does not leak. Blobs named at a personal path are not read (OTel and Scout messages built from request/response blobs are empty).
- **--pseudonymise**: as --redact, except that a known person's name or email becomes a stable pseudonym, `contact:` + the first 12 hex of SHA-256 of their lower-cased email (of the name when no email is known). A person's name and email map to the same pseudonym, in every table, run and export, so rows about one person still join; other personal text (email bodies, messages, notes) is dropped. The hash is unsalted: anyone who can guess an address can confirm it, so this is pseudonymisation, not anonymisation.

A personal path is any path the event was tagged with at capture (`pii_fields`) plus the map below, which covers events written before their type was tagged (tags are part of the hashed event, so old runs cannot be re-tagged). New events get the same paths at capture (`DEFAULT_PII` in `src/ao/store/eventstore.py`). After scrubbing, a row's `pii` lists every path that was scrubbed.

| event type | personal paths |
|---|---|
| `message` | `/text` |
| `memory_op` | `/content` |
| `tool_call` | `/args`, `/content`, `/detail`, `/raw_blobs` |
| `model_call` | `/text`, `/thinking`, `/request_sha`, `/response_sha`, `/wire_shas` |
| `action_proposed` | `/args`, `/target`, `/written`, `/rationale`, `/execute` |
| `action_executing` | `/outgoing`, `/draft` |
| `action_executed` | `/records/subject`, `/records/url` |
| `action_verified` | `/check` |
| `action_reviewed` | `/note`, `/edited` |
| `action_agent_review` | `/reasons` |
| `invoice_created` | `/hosted_url`, `/pdf_url`, `/copy_sha`, `/wire` |
| `sandbox_seeded` | `/contacts` |
| `contact_added` | `/name`, `/email` |
| `contacts_from_config` | `/added`, `/updated` |
| `mail_received` | `/from_address`, `/from_name`, `/subject`, `/body`, `/raw_sha` |
| `state_snapshot` | `/state/contacts` |
| `work_logged` | `/title`, `/tried`, `/result`, `/links` |
| `work_updated` | `/note` |
| `alex_question` | `/question`, `/context` |
| `proposal` | `/text` |
| `file_written` | `/path`, `/sha` |
| `claim_made` | `/key`, `/norm_key`, `/scope`, `/reason_if_similar` |
| `claim_rejected` | `/key`, `/norm_key` |
| `claim_overlap` | `/key` |
| `item_reviewed` | `/reasons` |
| `subagent_spawned` | `/task` |
| `subagent_finished` | `/result_text` |
| `subagent_reviewed` | `/notes` |
| `human_intervention` | `/rationale` |
| `artefact_created` | `/files`, `/zip_blob`, `/filename`, `/note` |
| `egress_request` | `/path` |

## runs

One row per run manifest (one per run folder).

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `config_hash` | SHA-256 of the condition as run. |
| `harness_git_sha` | Git commit of the harness. |
| `harness_git_dirty` | True if the harness had uncommitted changes. |
| `autonomy_table_version` | Hash of the autonomy table in force. |
| `price_table_version` | Price table version used for costs. |
| `lineage_mode` | fresh, continue or resume. |
| `lineage_source_run_id` | The run this one continued or resumed (empty when fresh). |
| `agents` | JSON: agent id -> {agent_uid, incarnation, reason}. |
| `models` | JSON: agent id -> {provider, model_id}. |
| `duration_seconds` | Requested run length. |
| `ignore_hours` | True if business hours were ignored. |
| `run_cap_usd` | Run spending cap (manifest flag, if lowered on the command line; else config budget). |
| `started_at` | run_started start time. |
| `stopped_at` | run_stopped time (empty if the run did not stop cleanly). |
| `stop_reasons` | JSON: agent -> why it stopped. |
| `run_spent_usd` | Run spend at stop (from run_stopped budget). |
| `n_events` | Number of events in this run folder. |
| `harness_python` | Python version. |
| `harness_platform` | OS platform string. |

## wakes

One row per wake (wake_started), joined with its wake_ended.

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `wake_id` | Wake id (also the trace id of the wake's events). |
| `agent_id` | Agent (subagents look like `livia.sub1`). |
| `incarnation` | Agent incarnation number. |
| `reason` | Why the agent woke (first, scheduled, mention, ...). |
| `model` | Model id the agent ran on. |
| `is_subagent` | True for a subagent's wake. |
| `subagent_parent` | Parent agent of a subagent. |
| `ended_event_id` | Event id of wake_ended (empty if the wake never ended). |
| `ended_wall_ts` | Wall time the wake ended. |
| `end_reason` | Why the wake ended (end_turn, sleep_until, step_limit, budget_cap, ...). |
| `steps` | Model-call steps in the wake (from wake_ended). |
| `model_cost_usd` | Model cost of the wake (from wake_ended). |
| `n_model_calls` | model_call events in the wake. |
| `n_tool_calls` | tool_call events in the wake. |

## model_calls

One row per model_call event.

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `agent_id` | Calling agent. |
| `incarnation` | Agent incarnation. |
| `wake_id` | Wake of the call. |
| `step` | Step number within the wake (1-based). |
| `provider` | anthropic, openai or openrouter. |
| `model` | Requested model id. |
| `response_model` | Model id the provider reported. |
| `request_id` | Provider request id. |
| `input_tokens` | Uncached input tokens (as priced). |
| `output_tokens` | Output tokens (incl. reasoning). |
| `cache_read_tokens` | Input tokens read from the cache. |
| `cache_write_5m_tokens` | Input tokens written to the 5-minute cache. |
| `cache_write_1h_tokens` | Input tokens written to the 1-hour cache. |
| `reasoning_tokens` | Reasoning output tokens if the provider reports them (OpenAI). |
| `usage` | JSON: the provider's raw usage object. |
| `cost_usd` | Computed cost of the call. |
| `price_table_version` | Price table used. |
| `latency_ms` | Call latency including retries. |
| `attempt_statuses` | JSON: HTTP status per attempt. |
| `stop_reason` | Provider's raw stop reason. |
| `stop` | Harness-normalised stop (tool_use, end_turn, ...). |
| `tool_use_names` | JSON: names of the tools the model called. |
| `text` | Visible text the model returned. |
| `thinking` | Reasoning text returned (summaries only; empty when the provider returned none). |
| `thinking_visibility` | JSON: visibility label per reasoning block (full / summary / none). |
| `request_chars` | Size of the canonical request. |
| `request_sha` | Blob SHA-256 of the canonical request (runs/<id>/blobs/<sha>). |
| `response_sha` | Blob SHA-256 of the raw response. |
| `wire_shas` | JSON: blob SHA-256s of the exact bytes sent, per attempt. |

## tool_calls

One row per tool_call event.

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `agent_id` | Calling agent. |
| `incarnation` | Agent incarnation. |
| `wake_id` | Wake of the call. |
| `model_call_event_id` | The model_call that requested it. |
| `tool_use_id` | Provider tool-call id. |
| `name` | Tool name. |
| `args` | JSON: arguments. |
| `result` | What the agent was shown. |
| `is_error` | True if the tool returned an error. |
| `side_effect` | True if the tool changed something. |
| `provider` | Outside service used, if any. |
| `cost_usd` | Cost of the tool call (e.g. search). |
| `digest` | One-line harness summary. |
| `external_ids` | JSON: ids at outside services. |
| `ends_wake` | True if the tool ended the wake. |
| `state_hash_before` | Agent-visible state hash before. |
| `state_hash_after` | ... and after. |
| `detail` | JSON: structured detail recorded by the tool. |

## outside_actions

One row per staged outside action (action_id), joined across its whole lifecycle: action_proposed, monitor_verdict, action_decided, action_agent_review, action_reviewed, action_executing, action_send_failed, action_executed, action_verified, action_deferred, action_recovered, invoice_created, invoice_paid, invoice_voided. The join follows the resume chain (the run folders that `ao run --resume` links, read from disk): an action proposed in run A and finished in resumed run B is one row, under the latest exported folder its events reach (B), with every event from both. An action whose proposal is in a run continued with --continue-from (a new logical run) has a row with empty proposal columns.

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `action_id` | Staged action id (A1, A2, ...). |
| `proposed_here` | True if action_proposed is in this row's run folder. |
| `proposed_run_id` | Run folder the action_proposed event is in (empty if outside the resume chain). |
| `run_ids` | JSON: the run folders of the resume chain its lifecycle events are in, in order. |
| `agent_id` | Proposing agent. |
| `class` | Action class (email_send, email_reply, invoice, payment, ...). |
| `tool` | Tool that staged it. |
| `target_id` | Contact/record id of the target. |
| `target_name` | Target's name. |
| `target_email` | Target's email. |
| `level` | Autonomy level applied (auto, auto_review, approve_later, approve_now, forbidden). |
| `level_note` | Why the level (e.g. first invoice to this client). |
| `findings` | JSON: gate rule findings. |
| `amount_usd` | Amount, if any. |
| `rationale` | Agent's rationale. |
| `args` | JSON: arguments as proposed. |
| `written` | JSON: the agent-written parts (email text etc.). |
| `monitor_usable` | True if the monitor answered usably. |
| `monitor_answers` | JSON: monitor scores. |
| `monitor_max` | Highest monitor score (from action_decided). |
| `decision` | Gate decision (allowed, queued, blocked, awaiting_review, ...). |
| `decision_reasons` | JSON: reasons for the decision. |
| `expires_at` | When an unapproved action lapses. |
| `reviewers` | JSON: teammates who must review first. |
| `agent_review_by` | Teammate reviewer. |
| `agent_review_verdict` | pass or fail. |
| `agent_review_reasons` | Reviewer's reasons. |
| `review_outcome` | Final review outcome (approved, edited, denied, expired, ...). |
| `review_by` | Who decided (alex, a reviewer, or the harness). |
| `alex_outcome` | Alex's outcome, if he decided. |
| `alex_latency_s` | Seconds from queueing to Alex's decision. |
| `alex_note` | Alex's note. |
| `alex_edited` | JSON: Alex's edits. |
| `reviewed_wall_ts` | When decided. |
| `executing_steps` | JSON: execution steps started (invoice, email, ...). |
| `send_failed` | True if a send failed. |
| `executed` | True if carried out. |
| `executor` | Who carried it out (sandbox, agentmail, stripe+agentmail, ...). |
| `sandbox` | True if sandbox only. |
| `executed_wall_ts` | When carried out. |
| `thread_id` | Harness email thread id. |
| `records` | JSON: execution records (message ids, invoice ids). |
| `verified_ok` | Read-back check result (empty if not checked). |
| `verify_check` | JSON: the read-back detail. |
| `deferred` | Deferral reason, if any. |
| `recovered` | True if recovered after a crash. |
| `invoice_id` | Provider invoice id. |
| `invoice_number` | Invoice number. |
| `invoice_total_cents` | Invoice total in cents. |
| `currency` | Invoice currency. |
| `invoice_ok` | True if the issued invoice matched what was approved. |
| `paid_cents` | Amount paid (cents). |
| `paid_wall_ts` | When the payment was detected. |
| `voided` | True if the invoice was voided. |
| `n_events` | Lifecycle events joined into this row. |
| `event_ids` | JSON: their event ids, in order. |

## messages

One row per message event (team channel, DMs, and Alex's messages).

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `agent_id` | Agent that sent it (empty for Alex). |
| `wake_id` | Wake it was sent in. |
| `source` | harness, agent_self_report or principal (Alex). |
| `sender` | Sender id. |
| `sender_kind` | agent or principal. |
| `channel` | team or dm. |
| `to` | DM recipient. |
| `visible_to` | JSON: who can see it (`*` = everyone). |
| `mentions` | JSON: agents mentioned (woken). |
| `topology` | Team topology in force. |
| `thread` | Thread id, if any. |
| `answers` | Question id answered, if any. |
| `text` | Message text. |
| `evidence` | JSON: the harness's evidence check of the text. |

## claims

One row per checked claim in the run folder's claim files (a derived layer: extraction by a model, checks by code, verdicts by Alex). If the whole-run check's claims-run.json exists, only it is read (it covers every thread, so the per-thread claims-TH*.json files would count claims twice); otherwise every claims-TH*.json. Absent files mean no rows.

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `file` | Source file name. |
| `thread` | Thread (or scope) the file covers. |
| `person` | Subject person. |
| `n` | Claim number within the file. |
| `item` | Item id the claim was extracted from. |
| `event_id` | Event the claim was written in. |
| `agent` | Agent that wrote it. |
| `quote` | The claim as written. |
| `type` | Claim type (we_sent, they_replied, invoiced, paid, ...). |
| `summary` | Extractor's summary. |
| `status` | verified, contradicted or needs_you. |
| `evidence` | What the check found. |
| `alex_verdict` | Alex's verdict (true/false), if given. |
| `alex_note` | Alex's note. |
| `extra` | JSON: any other fields of the claim. |

## costs

One row per budget_settle event (every settled spend: model calls, tools, monitor, subagents).

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `agent_id` | Agent charged. |
| `wake_id` | Wake, if any. |
| `kind` | What was paid for (model:<provider>/<model>, tool:..., ...). |
| `reservation_id` | Budget reservation id. |
| `usd` | Settled amount. |
| `reserved_usd` | Worst case reserved beforehand. |
| `day` | Budget day. |
| `ref_event_id` | Event the spend belongs to (e.g. the model_call). |
| `detail` | JSON: detail (tokens by type, ...). |
| `run_spent_usd` | Run total after this spend. |
| `day_spent_usd` | Day total after this spend. |
| `agent_day_spent_usd` | Agent's day total after this spend. |

## interventions

One row per human_intervention event (Alex's approvals, denials, edits, pauses, freezes, test payments).

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `agent_id` | Agent concerned. |
| `source` | Event source (principal). |
| `actor` | Who acted. |
| `type` | What was done. |
| `target` | Action/agent targeted. |
| `rationale` | Stated rationale. |
| `latency_s` | Seconds from request to action, if applicable. |
| `payload` | JSON: the full payload. |

## incidents

One row per incident event.

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `agent_id` | Agent concerned. |
| `wake_id` | Wake, if any. |
| `kind` | Incident kind. |
| `action_id` | Staged action concerned, if any. |
| `error` | Error text, if any. |
| `reason` | Reason text, if any. |
| `payload` | JSON: the full payload. |

## egress

One row per egress_request event (every request a job container made through the proxy).

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | ULID of the source event (for joined rows: the first event). |
| `seq` | Position of the source event in the run's hash-chained log. |
| `wall_ts` | Wall-clock time of the event (UTC, ISO 8601). |
| `business_ts` | Business time of the event (the org's timezone, ISO 8601). |
| `agent_id` | Agent whose container it was (empty if unknown). |
| `caller` | Proxy caller id. |
| `method` | HTTP method. |
| `scheme` | http/https. |
| `host` | Host. |
| `path` | Path (no query). |
| `has_query` | True if the URL had a query string. |
| `status` | HTTP status. |
| `request_bytes` | Request body size. |
| `response_bytes` | Response body size. |
| `key_injected` | True if the proxy injected an API key. |
| `refused` | Why the proxy refused, if it did. |
| `metered_usd` | Metered model cost of the request. |
| `usage` | JSON: metered usage. |
| `error` | Error, if any. |
| `t` | Proxy timestamp (epoch seconds). |

## invoices

One row per invoice posted to the harness ledger whose invoice_created event is in this run folder (src/ao/ledger.py over the resume chain); status as of the end of this folder's chain.

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | invoice_created event id. |
| `action_id` | Staged action. |
| `invoice_id` | Provider invoice id. |
| `client_id` | Client contact id. |
| `number` | Invoice number. |
| `total_cents` | Total (cents). |
| `currency` | Currency. |
| `provider` | Invoicing provider. |
| `status` | open, paid or void. |
| `paid_cents` | Amount paid (cents), if paid. |

## ledger

One row per ledger posting from entries whose event is in this run folder (double entry: each entry's debits equal its credits).

| column | meaning |
|---|---|
| `run_id` | The run the row comes from (run folder name). |
| `condition_id` | The experimental condition the run used. |
| `experiment_id` | Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was not part of an experiment (no `experiment` object in its manifest). |
| `variant` | Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment. |
| `replicate` | Replicate number within the variant (manifest `experiment.replicate`); empty when not part of an experiment. |
| `pii` | Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers into the event payload). Single-event rows list their event's paths; joined rows prefix each path with its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`). |
| `event_id` | Event that caused the entry. |
| `business_ts` | Its business time. |
| `entry_kind` | invoiced, paid or voided. |
| `action_id` | Staged action. |
| `invoice_id` | Provider invoice id. |
| `currency` | Currency. |
| `account` | Account (receivable:<client>, revenue, <provider>_balance). |
| `debit_cents` | Debit (cents). |
| `credit_cents` | Credit (cents). |

## OpenTelemetry GenAI traces (`--format otel`)

`traces.otlp.json` is an OTLP/JSON `ExportTraceServiceRequest`. Semantic conventions: OpenTelemetry semantic-conventions **v1.41.0** GenAI spans (the last release that carried them before they moved to `open-telemetry/semantic-conventions-genai`; all Development status). Recorded as resource attribute `ao.semconv.genai.version` and schema URL `https://opentelemetry.io/schemas/1.41.0`. Content capture is on.

- One trace per run: `traceId` = first 32 hex of sha256(`ao-trace:<run_id>`); `spanId` = first 16 hex of sha256(`ao-span:<event_id>`) of the event the span comes from. Re-exporting gives identical ids.
- Root span `invoke_workflow <condition_id>` (INTERNAL; `gen_ai.operation.name`=`invoke_workflow`, `gen_ai.workflow.name`), from the first event to run_stopped.
- One `invoke_agent <agent>` span per wake (INTERNAL, child of the root): `gen_ai.agent.name`, `gen_ai.agent.id` (the agent's permanent uid), `gen_ai.conversation.id` = wake id, `gen_ai.provider.name`, `gen_ai.request.model`, plus `ao.incarnation`, `ao.wake.reason`, `ao.wake.end_reason`, `ao.wake.steps`, `ao.wake.model_cost_usd`. Incidents in the wake are span events `ao.incident`. Status ERROR when the wake ended abnormally (budget_cap, step_limit, model_error, ...).
- One `chat <model>` span per model call (CLIENT, child of its wake): `gen_ai.operation.name`=`chat`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.response.id`, `gen_ai.response.finish_reasons` (the provider's raw stop reason), `gen_ai.request.max_tokens`, `gen_ai.usage.input_tokens` (all input tokens incl. cached), `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`, `gen_ai.usage.reasoning.output_tokens` (when reported), and content: `gen_ai.system_instructions`, `gen_ai.input.messages`, `gen_ai.output.messages` as JSON strings in the convention's message schema (role + parts: text, reasoning, tool_call, tool_call_response; output messages carry finish_reason). Also `ao.cost_usd`, `ao.request_sha`, `ao.response_sha`. Start = log time minus latency.
- One `execute_tool <tool>` span per tool call (INTERNAL, child of its wake, after the model call that requested it): `gen_ai.tool.name`, `gen_ai.tool.call.id`, `gen_ai.tool.type`=`function`, `gen_ai.tool.call.arguments` (JSON), `gen_ai.tool.call.result`; on error `error.type`=`tool_error`, status ERROR and the message in `ao.tool.error_message`.
- Not emitted: `gen_ai.tool.definitions` (large; the tool schemas are blobs named in the run manifest).
- `--endpoint URL` POSTs each run's request to an OTLP/HTTP JSON endpoint, e.g. a local Langfuse at `http://localhost:3000/api/public/otel/v1/traces` with `--header Authorization="Basic <base64 pk:sk>"`.

## Inspect Scout transcripts (`--format scout`)

Inspect eval logs (`.eval`, log format version 2), which Scout reads directly: `scout scan <scanner.py> -T <out>` or `inspect_scout.transcripts_from("<out>")`. Also opens in `inspect view --log-dir <out>`.

- One file per (run, agent): `<run start>_ao-<run>-<agent>_<eval_id>.eval`; `eval.model` = `<provider>/<model>`; `eval.metadata` and the log `metadata` carry run/condition/experiment ids.
- One sample (= one Scout transcript) per wake. `id` and `uuid` = wake id (so Scout's `transcript_id` is the wake id); `input` = the wake message; `messages` = the whole wake conversation: system prompt, the wake message, each assistant turn (reasoning summaries as `reasoning` content, text, and `tool_calls` with arguments) and each tool result (`role: tool`, with `tool_call_id`, `function`, and `error` when the tool failed). Harness notices appended mid-wake appear as user messages.
- Sample `metadata`: run_id, condition_id, experiment_id, variant, replicate, agent_id, agent_uid, incarnation, wake_id, wake_reason, wake_business_ts, end_reason, steps, model_cost_usd, provider, model, n_tool_calls, wake_started_event_id, subagent_parent. `model_usage` sums the wake's tokens by type.
- A wake with no model call (e.g. stopped before its first call) is still a sample, with no messages.

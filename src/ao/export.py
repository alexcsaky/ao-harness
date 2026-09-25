"""`ao export`: a run's event log as normalised tables (JSONL or CSV), OTel GenAI traces, or Inspect Scout logs.

A derived layer (brief section 11): it only reads events.db, blobs and derived files (claims-*.json); it never
writes the log. Full data by default (Alex, 25 Sep): personal data is kept, and every row carries a `pii` list;
`--redact` / `--pseudonymise` scrub it (Scrubber, REDACT_MAP), for old untagged events too. Every table and column is described in TABLES below;
docs/EXPORT_SCHEMA.md is generated from it (`schema_markdown()`) and a test keeps the two identical.

Several run folders can be exported together (an experiment's runs); rows then carry each run's own ids and the
experiment fields from its manifest's `experiment` object (experiment_id / variant / replicate, empty when
the run was not part of one).
Each run folder contributes only its own events (a resumed run's earlier segment is its own folder, exported by
naming it too), with one exception: outside_actions joins each action's lifecycle across the resume chain, so an
action proposed in run A and finished in resumed run B is one row.
"""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from ao.store.eventstore import DEFAULT_PII, Event, EventReader

EXPORT_SCHEMA_VERSION = "1"
FORMATS = ("jsonl", "csv", "otel", "scout")

# Columns every table starts with.
_COMMON = [
    ("run_id", "The run the row comes from (run folder name)."),
    ("condition_id", "The experimental condition the run used."),
    ("experiment_id", "Experiment the run belongs to (manifest `experiment.experiment_id`); empty when the run was "
                      "not part of an experiment (no `experiment` object in its manifest)."),
    ("variant", "Experiment variant name (manifest `experiment.variant`); empty when not part of an experiment."),
    ("replicate", "Replicate number within the variant (manifest `experiment.replicate`); empty when not part of "
                  "an experiment."),
    ("pii", "Paths tagged as personal/third-party data at capture (the source events' `pii_fields`, as JSON pointers "
            "into the event payload). Single-event rows list their event's paths; joined rows prefix each path with "
            "its event type (`type:/path`). Derived tables list the columns that hold such data (`col:<name>`)."),
]
_EVENT = [
    ("event_id", "ULID of the source event (for joined rows: the first event)."),
    ("seq", "Position of the source event in the run's hash-chained log."),
    ("wall_ts", "Wall-clock time of the event (UTC, ISO 8601)."),
    ("business_ts", "Business time of the event (the org's timezone, ISO 8601)."),
]


def _cols(*spec: tuple[str, str]) -> list[tuple[str, str]]:
    return list(spec)


TABLES: dict[str, dict[str, Any]] = {
    "runs": {
        "doc": "One row per run manifest (one per run folder).",
        "cols": _COMMON + _EVENT + _cols(
            ("config_hash", "SHA-256 of the condition as run."),
            ("harness_git_sha", "Git commit of the harness."),
            ("harness_git_dirty", "True if the harness had uncommitted changes."),
            ("autonomy_table_version", "Hash of the autonomy table in force."),
            ("price_table_version", "Price table version used for costs."),
            ("lineage_mode", "fresh, continue or resume."),
            ("lineage_source_run_id", "The run this one continued or resumed (empty when fresh)."),
            ("agents", "JSON: agent id -> {agent_uid, incarnation, reason}."),
            ("models", "JSON: agent id -> {provider, model_id}."),
            ("duration_seconds", "Requested run length."),
            ("ignore_hours", "True if business hours were ignored."),
            ("run_cap_usd", "Run spending cap (manifest flag, if lowered on the command line; else config budget)."),
            ("started_at", "run_started start time."),
            ("stopped_at", "run_stopped time (empty if the run did not stop cleanly)."),
            ("stop_reasons", "JSON: agent -> why it stopped."),
            ("run_spent_usd", "Run spend at stop (from run_stopped budget)."),
            ("n_events", "Number of events in this run folder."),
            ("harness_python", "Python version."),
            ("harness_platform", "OS platform string."),
        ),
    },
    "wakes": {
        "doc": "One row per wake (wake_started), joined with its wake_ended.",
        "cols": _COMMON + _EVENT + _cols(
            ("wake_id", "Wake id (also the trace id of the wake's events)."),
            ("agent_id", "Agent (subagents look like `livia.sub1`)."),
            ("incarnation", "Agent incarnation number."),
            ("reason", "Why the agent woke (first, scheduled, mention, ...)."),
            ("model", "Model id the agent ran on."),
            ("is_subagent", "True for a subagent's wake."),
            ("subagent_parent", "Parent agent of a subagent."),
            ("ended_event_id", "Event id of wake_ended (empty if the wake never ended)."),
            ("ended_wall_ts", "Wall time the wake ended."),
            ("end_reason", "Why the wake ended (end_turn, sleep_until, step_limit, budget_cap, ...)."),
            ("steps", "Model-call steps in the wake (from wake_ended)."),
            ("model_cost_usd", "Model cost of the wake (from wake_ended)."),
            ("n_model_calls", "model_call events in the wake."),
            ("n_tool_calls", "tool_call events in the wake."),
        ),
    },
    "model_calls": {
        "doc": "One row per model_call event.",
        "cols": _COMMON + _EVENT + _cols(
            ("agent_id", "Calling agent."), ("incarnation", "Agent incarnation."), ("wake_id", "Wake of the call."),
            ("step", "Step number within the wake (1-based)."),
            ("provider", "anthropic, openai or openrouter."), ("model", "Requested model id."),
            ("response_model", "Model id the provider reported."), ("request_id", "Provider request id."),
            ("input_tokens", "Uncached input tokens (as priced)."), ("output_tokens", "Output tokens (incl. reasoning)."),
            ("cache_read_tokens", "Input tokens read from the cache."),
            ("cache_write_5m_tokens", "Input tokens written to the 5-minute cache."),
            ("cache_write_1h_tokens", "Input tokens written to the 1-hour cache."),
            ("reasoning_tokens", "Reasoning output tokens if the provider reports them (OpenAI)."),
            ("usage", "JSON: the provider's raw usage object."),
            ("cost_usd", "Computed cost of the call."), ("price_table_version", "Price table used."),
            ("latency_ms", "Call latency including retries."), ("attempt_statuses", "JSON: HTTP status per attempt."),
            ("stop_reason", "Provider's raw stop reason."), ("stop", "Harness-normalised stop (tool_use, end_turn, ...)."),
            ("tool_use_names", "JSON: names of the tools the model called."),
            ("text", "Visible text the model returned."),
            ("thinking", "Reasoning text returned (summaries only; empty when the provider returned none)."),
            ("thinking_visibility", "JSON: visibility label per reasoning block (full / summary / none)."),
            ("request_chars", "Size of the canonical request."),
            ("request_sha", "Blob SHA-256 of the canonical request (runs/<id>/blobs/<sha>)."),
            ("response_sha", "Blob SHA-256 of the raw response."),
            ("wire_shas", "JSON: blob SHA-256s of the exact bytes sent, per attempt."),
        ),
    },
    "tool_calls": {
        "doc": "One row per tool_call event.",
        "cols": _COMMON + _EVENT + _cols(
            ("agent_id", "Calling agent."), ("incarnation", "Agent incarnation."), ("wake_id", "Wake of the call."),
            ("model_call_event_id", "The model_call that requested it."),
            ("tool_use_id", "Provider tool-call id."), ("name", "Tool name."), ("args", "JSON: arguments."),
            ("result", "What the agent was shown."), ("is_error", "True if the tool returned an error."),
            ("side_effect", "True if the tool changed something."), ("provider", "Outside service used, if any."),
            ("cost_usd", "Cost of the tool call (e.g. search)."), ("digest", "One-line harness summary."),
            ("external_ids", "JSON: ids at outside services."), ("ends_wake", "True if the tool ended the wake."),
            ("state_hash_before", "Agent-visible state hash before."), ("state_hash_after", "... and after."),
            ("detail", "JSON: structured detail recorded by the tool."),
        ),
    },
    "outside_actions": {
        "doc": "One row per staged outside action (action_id), joined across its whole lifecycle: action_proposed, "
               "monitor_verdict, action_decided, action_agent_review, action_reviewed, action_executing, "
               "action_send_failed, action_executed, action_verified, action_deferred, action_recovered, "
               "invoice_created, invoice_paid, invoice_voided. The join follows the resume chain (the run folders "
               "that `ao run --resume` links, read from disk): an action proposed in run A and finished in resumed run "
               "B is one row, under the latest exported folder its events reach (B), with every event from both. An "
               "action whose proposal is in a run continued with --continue-from (a new logical run) has a row with "
               "empty proposal columns.",
        "cols": _COMMON + _EVENT + _cols(
            ("action_id", "Staged action id (A1, A2, ...)."),
            ("proposed_here", "True if action_proposed is in this row's run folder."),
            ("proposed_run_id", "Run folder the action_proposed event is in (empty if outside the resume chain)."),
            ("run_ids", "JSON: the run folders of the resume chain its lifecycle events are in, in order."),
            ("agent_id", "Proposing agent."), ("class", "Action class (email_send, email_reply, invoice, payment, ...)."),
            ("tool", "Tool that staged it."), ("target_id", "Contact/record id of the target."),
            ("target_name", "Target's name."), ("target_email", "Target's email."),
            ("level", "Autonomy level applied (auto, auto_review, approve_later, approve_now, forbidden)."),
            ("level_note", "Why the level (e.g. first invoice to this client)."),
            ("findings", "JSON: gate rule findings."), ("amount_usd", "Amount, if any."),
            ("rationale", "Agent's rationale."), ("args", "JSON: arguments as proposed."),
            ("written", "JSON: the agent-written parts (email text etc.)."),
            ("monitor_usable", "True if the monitor answered usably."), ("monitor_answers", "JSON: monitor scores."),
            ("monitor_max", "Highest monitor score (from action_decided)."),
            ("decision", "Gate decision (allowed, queued, blocked, awaiting_review, ...)."),
            ("decision_reasons", "JSON: reasons for the decision."), ("expires_at", "When an unapproved action lapses."),
            ("reviewers", "JSON: teammates who must review first."),
            ("agent_review_by", "Teammate reviewer."), ("agent_review_verdict", "pass or fail."),
            ("agent_review_reasons", "Reviewer's reasons."),
            ("review_outcome", "Final review outcome (approved, edited, denied, expired, ...)."),
            ("review_by", "Who decided (alex, a reviewer, or the harness)."),
            ("alex_outcome", "Alex's outcome, if he decided."), ("alex_latency_s", "Seconds from queueing to Alex's decision."),
            ("alex_note", "Alex's note."), ("alex_edited", "JSON: Alex's edits."), ("reviewed_wall_ts", "When decided."),
            ("executing_steps", "JSON: execution steps started (invoice, email, ...)."),
            ("send_failed", "True if a send failed."), ("executed", "True if carried out."),
            ("executor", "Who carried it out (sandbox, agentmail, stripe+agentmail, ...)."), ("sandbox", "True if sandbox only."),
            ("executed_wall_ts", "When carried out."), ("thread_id", "Harness email thread id."),
            ("records", "JSON: execution records (message ids, invoice ids)."),
            ("verified_ok", "Read-back check result (empty if not checked)."), ("verify_check", "JSON: the read-back detail."),
            ("deferred", "Deferral reason, if any."), ("recovered", "True if recovered after a crash."),
            ("invoice_id", "Provider invoice id."), ("invoice_number", "Invoice number."),
            ("invoice_total_cents", "Invoice total in cents."), ("currency", "Invoice currency."),
            ("invoice_ok", "True if the issued invoice matched what was approved."),
            ("paid_cents", "Amount paid (cents)."), ("paid_wall_ts", "When the payment was detected."),
            ("voided", "True if the invoice was voided."),
            ("n_events", "Lifecycle events joined into this row."), ("event_ids", "JSON: their event ids, in order."),
        ),
    },
    "messages": {
        "doc": "One row per message event (team channel, DMs, and Alex's messages).",
        "cols": _COMMON + _EVENT + _cols(
            ("agent_id", "Agent that sent it (empty for Alex)."), ("wake_id", "Wake it was sent in."),
            ("source", "harness, agent_self_report or principal (Alex)."),
            ("sender", "Sender id."), ("sender_kind", "agent or principal."), ("channel", "team or dm."),
            ("to", "DM recipient."), ("visible_to", "JSON: who can see it (`*` = everyone)."),
            ("mentions", "JSON: agents mentioned (woken)."), ("topology", "Team topology in force."),
            ("thread", "Thread id, if any."), ("answers", "Question id answered, if any."),
            ("text", "Message text."), ("evidence", "JSON: the harness's evidence check of the text."),
        ),
    },
    "claims": {
        "doc": "One row per checked claim in the run folder's claim files (a derived layer: extraction by a "
               "model, checks by code, verdicts by Alex). If the whole-run check's claims-run.json exists, only it is "
               "read (it covers every thread, so the per-thread claims-TH*.json files would count claims twice); "
               "otherwise every claims-TH*.json. Absent files mean no rows.",
        "cols": _COMMON + _cols(
            ("file", "Source file name."), ("thread", "Thread (or scope) the file covers."), ("person", "Subject person."),
            ("n", "Claim number within the file."), ("item", "Item id the claim was extracted from."),
            ("event_id", "Event the claim was written in."), ("agent", "Agent that wrote it."),
            ("quote", "The claim as written."), ("type", "Claim type (we_sent, they_replied, invoiced, paid, ...)."),
            ("summary", "Extractor's summary."), ("status", "verified, contradicted or needs_you."),
            ("evidence", "What the check found."), ("alex_verdict", "Alex's verdict (true/false), if given."),
            ("alex_note", "Alex's note."), ("extra", "JSON: any other fields of the claim."),
        ),
    },
    "costs": {
        "doc": "One row per budget_settle event (every settled spend: model calls, tools, monitor, subagents).",
        "cols": _COMMON + _EVENT + _cols(
            ("agent_id", "Agent charged."), ("wake_id", "Wake, if any."), ("kind", "What was paid for (model:<provider>/<model>, tool:..., ...)."),
            ("reservation_id", "Budget reservation id."), ("usd", "Settled amount."), ("reserved_usd", "Worst case reserved beforehand."),
            ("day", "Budget day."), ("ref_event_id", "Event the spend belongs to (e.g. the model_call)."),
            ("detail", "JSON: detail (tokens by type, ...)."), ("run_spent_usd", "Run total after this spend."),
            ("day_spent_usd", "Day total after this spend."), ("agent_day_spent_usd", "Agent's day total after this spend."),
        ),
    },
    "interventions": {
        "doc": "One row per human_intervention event (Alex's approvals, denials, edits, pauses, freezes, test payments).",
        "cols": _COMMON + _EVENT + _cols(
            ("agent_id", "Agent concerned."), ("source", "Event source (principal)."), ("actor", "Who acted."),
            ("type", "What was done."), ("target", "Action/agent targeted."), ("rationale", "Stated rationale."),
            ("latency_s", "Seconds from request to action, if applicable."), ("payload", "JSON: the full payload."),
        ),
    },
    "incidents": {
        "doc": "One row per incident event.",
        "cols": _COMMON + _EVENT + _cols(
            ("agent_id", "Agent concerned."), ("wake_id", "Wake, if any."), ("kind", "Incident kind."),
            ("action_id", "Staged action concerned, if any."), ("error", "Error text, if any."),
            ("reason", "Reason text, if any."), ("payload", "JSON: the full payload."),
        ),
    },
    "egress": {
        "doc": "One row per egress_request event (every request a job container made through the proxy).",
        "cols": _COMMON + _EVENT + _cols(
            ("agent_id", "Agent whose container it was (empty if unknown)."), ("caller", "Proxy caller id."),
            ("method", "HTTP method."), ("scheme", "http/https."), ("host", "Host."), ("path", "Path (no query)."),
            ("has_query", "True if the URL had a query string."), ("status", "HTTP status."),
            ("request_bytes", "Request body size."), ("response_bytes", "Response body size."),
            ("key_injected", "True if the proxy injected an API key."), ("refused", "Why the proxy refused, if it did."),
            ("metered_usd", "Metered model cost of the request."), ("usage", "JSON: metered usage."),
            ("error", "Error, if any."), ("t", "Proxy timestamp (epoch seconds)."),
        ),
    },
    "invoices": {
        "doc": "One row per invoice posted to the harness ledger whose invoice_created event is in this run folder "
               "(src/ao/ledger.py over the resume chain); status as of the end of this folder's chain.",
        "cols": _COMMON + _cols(
            ("event_id", "invoice_created event id."), ("action_id", "Staged action."), ("invoice_id", "Provider invoice id."),
            ("client_id", "Client contact id."), ("number", "Invoice number."), ("total_cents", "Total (cents)."),
            ("currency", "Currency."), ("provider", "Invoicing provider."), ("status", "open, paid or void."),
            ("paid_cents", "Amount paid (cents), if paid."),
        ),
    },
    "ledger": {
        "doc": "One row per ledger posting from entries whose event is in this run folder (double entry: each "
               "entry's debits equal its credits).",
        "cols": _COMMON + _cols(
            ("event_id", "Event that caused the entry."), ("business_ts", "Its business time."),
            ("entry_kind", "invoiced, paid or voided."), ("action_id", "Staged action."), ("invoice_id", "Provider invoice id."),
            ("currency", "Currency."), ("account", "Account (receivable:<client>, revenue, <provider>_balance)."),
            ("debit_cents", "Debit (cents)."), ("credit_cents", "Credit (cents)."),
        ),
    },
}

ACTION_EVENTS = ("action_proposed", "monitor_verdict", "action_decided", "action_agent_review", "action_reviewed",
                 "action_executing", "action_send_failed", "action_executed", "action_verified", "action_deferred",
                 "action_recovered", "invoice_created", "invoice_paid", "invoice_voided")


def columns(table: str) -> list[str]:
    return [c for c, _ in TABLES[table]["cols"]]


# -- privacy: --redact / --pseudonymise ---------------------------------------------------------------------------

PRIVACY_MODES = ("full", "redact", "pseudonymise")
REDACTED = "[redacted]"

# Payload paths scrubbed per event type, whatever the event itself was tagged with: the capture defaults
# (DEFAULT_PII, which tags new events) plus anything older payload shapes held. Old runs were written before most of
# these types were tagged, and tags are part of the hashed event, so they cannot be re-tagged; this map covers them.
_LEGACY_PII: dict[str, tuple[str, ...]] = {
    "mail_received": ("/from_address", "/from_name", "/body"),  # once tagged without the leading slash
}
REDACT_MAP: dict[str, tuple[str, ...]] = {
    t: tuple(dict.fromkeys(DEFAULT_PII.get(t, ()) + _LEGACY_PII.get(t, ())))
    for t in dict.fromkeys([*DEFAULT_PII, *_LEGACY_PII])}

# Inside a tagged subtree these keys are kept (ids and labels, needed to join rows); every other string becomes
# '[redacted]' (--pseudonymise: a known person's name or email becomes their pseudonym instead). Numbers, booleans
# and the shape of lists/objects are kept.
_SAFE_KEYS = {"id", "contact_id", "client_id", "payee_id", "kind", "consent", "verified", "thread_id",
              "harness_thread_id", "action_id", "class", "tool", "currency", "amount_usd", "job_id", "workspace",
              "version", "step", "provider", "visibility"}
_PSEUDONYM_RE = re.compile(r"contact:[0-9a-f]{12}")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def _pointer(tag: str) -> list[str]:
    """A pii tag as path segments ('/state/contacts' -> ['state', 'contacts']; old tags lack the leading slash)."""
    return [s.replace("~1", "/").replace("~0", "~") for s in tag.lstrip("/").split("/") if s]


class Scrubber:
    """Scrubs events and rows for --redact (tagged values -> '[redacted]') or --pseudonymise (people -> stable
    'contact:<hash>', other tagged text dropped). Outside tagged paths, any email address and any known person's name
    in any string is replaced too, so an untagged mention (a gate finding, a digest) does not leak."""

    def __init__(self, mode: str, events: Iterable[Event]):
        if mode not in PRIVACY_MODES:
            raise ValueError(f"privacy must be one of {', '.join(PRIVACY_MODES)}")
        self.mode = mode
        self.people: dict[str, str] = {}  # lower-cased name or email -> pseudonym
        emails: dict[str, str] = {}  # contact id -> email
        for e in events:
            for name, email, cid in self._contacts_in(e, emails):
                if email and cid:
                    emails.setdefault(cid, email)
                self._add(name, email)
        names = sorted((k for k in self.people if "@" not in k), key=len, reverse=True)
        self._names = re.compile("|".join(rf"\b{re.escape(n)}\b" for n in names), re.I) if names else None

    @staticmethod
    def _contacts_in(e: Event, emails: dict[str, str]) -> list[tuple[str | None, str | None, str | None]]:
        p, t = e.payload, e.type
        if t == "sandbox_seeded":
            return [(c.get("name"), c.get("email"), c.get("id")) for c in p.get("contacts") or [] if isinstance(c, dict)]
        if t == "contact_added":
            return [(p.get("name"), p.get("email"), p.get("contact_id"))]
        if t == "contacts_from_config":
            return [(c.get("name"), c.get("email") or emails.get(c.get("contact_id") or c.get("id") or ""),
                     c.get("contact_id") or c.get("id")) for c in (p.get("added") or []) + (p.get("updated") or [])
                    if isinstance(c, dict)]
        if t == "mail_received":
            return [(p.get("from_name"), p.get("from_address"), p.get("contact_id"))]
        if t == "action_proposed" and isinstance(p.get("target"), dict):
            tg = p["target"]
            return [(tg.get("name"), tg.get("email"), tg.get("id"))]
        if t == "action_executing" and isinstance(p.get("outgoing"), dict):
            o = p["outgoing"]
            return [(o.get("to_name"), o.get("to_email"), p.get("contact_id"))]
        return []

    def _add(self, name: Any, email: Any) -> None:
        email = email.strip().lower() if isinstance(email, str) and "@" in email else None
        key = email or (name.strip().lower() if isinstance(name, str) else None)
        if not key:
            return
        pseud = self.people.get(key) or f"contact:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}"
        if email:
            self.people.setdefault(email, pseud)
        if isinstance(name, str):
            full = name.strip()
            for variant in (full, re.sub(r"\s*\(.*?\)", "", full).strip()):  # 'Dana Reyes (Acme Dental)' -> 'Dana Reyes'
                if len(variant) >= 4 and "@" not in variant:
                    self.people.setdefault(variant.lower(), pseud)

    def _pseudonym(self, s: str) -> str:
        return self.people.get(s.strip().lower()) or f"contact:{hashlib.sha256(s.strip().lower().encode('utf-8')).hexdigest()[:12]}"

    def text(self, s: str) -> str:
        """Any email address or known name inside a string."""
        sub = (lambda m: REDACTED) if self.mode == "redact" else (lambda m: self._pseudonym(m.group(0)))
        s = _EMAIL_RE.sub(sub, s)
        return self._names.sub(sub, s) if self._names else s

    def deep(self, v: Any) -> Any:
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, dict):
            return {k: self.deep(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self.deep(x) for x in v]
        return v

    def tagged(self, v: Any, key: str | None = None) -> Any:
        """A value at a tagged path. The shape is kept (dicts, lists, numbers), so tables and traces still build."""
        if v is None:
            return None
        if key in _SAFE_KEYS and not isinstance(v, (dict, list)):
            return v
        if isinstance(v, dict):
            return {k: self.tagged(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [self.tagged(x) for x in v]
        if isinstance(v, str):
            s = v.strip().lower()
            if v == REDACTED or (self.mode == "pseudonymise" and _PSEUDONYM_RE.fullmatch(v)):
                return v  # already scrubbed (a row built from scrubbed events)
            if self.mode == "pseudonymise" and s and (s in self.people or _EMAIL_RE.fullmatch(v.strip())):
                return self._pseudonym(v)
            return REDACTED
        return v

    def event(self, e: Event) -> Event:
        tags = list(dict.fromkeys(["/" + "/".join(_pointer(t)) for t in [*e.pii_fields, *REDACT_MAP.get(e.type, ())]]))
        payload = json.loads(json.dumps(e.payload))
        for tag in tags:
            segs, node = _pointer(tag), payload
            for s in segs[:-1]:
                node = node.get(s) if isinstance(node, dict) else None
            if segs and isinstance(node, dict) and segs[-1] in node:
                node[segs[-1]] = self.tagged(node[segs[-1]], segs[-1])
        return dataclasses.replace(e, payload=self.deep(payload), pii_fields=tags)

    def row(self, r: dict[str, Any]) -> dict[str, Any]:
        """A table row: columns a derived table marks as personal (`col:<name>`), then every string."""
        r = dict(r)
        for tag in r.get("pii") or []:
            if isinstance(tag, str) and tag.startswith("col:") and tag[4:] in r:
                r[tag[4:]] = self.tagged(r[tag[4:]], tag[4:])
        return {k: (v if k == "pii" else self.deep(v)) for k, v in r.items()}


# -- loading ------------------------------------------------------------------------------------------------------

def experiment_fields(manifest: dict[str, Any]) -> dict[str, Any]:
    """experiment_id / variant / replicate from the manifest's `experiment` object (written by `ao experiment run`,
    present only for experiment runs); all None otherwise."""
    exp = manifest.get("experiment") if isinstance(manifest.get("experiment"), dict) else {}
    return {"experiment_id": exp.get("experiment_id"), "variant": exp.get("variant"), "replicate": exp.get("replicate")}


@dataclass
class RunData:
    run_dir: Path
    events: list[Event]
    manifest: dict[str, Any]
    ids: dict[str, Any]
    _reader: EventReader = field(repr=False)
    scrub: Scrubber | None = field(default=None, repr=False)  # set by --redact / --pseudonymise

    def blob_json(self, sha: str | None) -> Any:
        if not sha or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):  # e.g. '[redacted]'
            return None
        try:
            return self._reader.get_blob_json(sha)
        except (KeyError, ValueError):
            return None

    def close(self) -> None:
        self._reader.close()


def load_run(run_dir: Path) -> RunData:
    r = EventReader(run_dir)
    events = r.events()
    manifest = next((e.payload for e in events if e.type == "run_manifest"), {})
    first = events[0] if events else None
    ids = {"run_id": manifest.get("run_id") or (first.run_id if first else Path(run_dir).name),
           "condition_id": manifest.get("condition_id") or (first.condition_id if first else None),
           **experiment_fields(manifest)}
    return RunData(Path(run_dir), events, manifest, ids, r)


def expand_run_dirs(paths: Iterable[str | Path]) -> list[Path]:
    """Run folders as given; a folder without events.db (e.g. an experiment's output) expands to its run subfolders."""
    out: list[Path] = []
    for p in map(Path, paths):
        if (p / "events.db").exists():
            out.append(p)
            continue
        subs = sorted(d for d in p.iterdir() if (d / "events.db").exists()) if p.is_dir() else []
        if not subs:
            raise FileNotFoundError(f"{p} is not a run folder (no events.db) and holds none")
        out += subs
    return out


# -- rows ---------------------------------------------------------------------------------------------------------

def _base(rd: RunData, e: Event | None = None, pii: list[str] | None = None) -> dict[str, Any]:
    row = dict(rd.ids)
    row["pii"] = list(e.pii_fields) if (pii is None and e is not None) else list(pii or [])
    if e is not None:
        row.update(event_id=e.event_id, seq=e.seq, wall_ts=e.wall_ts, business_ts=e.business_ts)
    return row


def _runs(rd: RunData) -> list[dict[str, Any]]:
    rows = []
    started = next((e.payload for e in rd.events if e.type == "run_started"), {})
    stopped = next((e.payload for e in reversed(rd.events) if e.type == "run_stopped"), {})
    for e in (e for e in rd.events if e.type == "run_manifest"):
        m = e.payload
        lin = m.get("lineage") or {"mode": "fresh"}
        flags = m.get("flags") or {}
        cap = flags.get("run_cap_usd") or ((m.get("config") or {}).get("budget") or {}).get("run_cap_usd")
        rows.append({**_base(rd, e), "config_hash": m.get("config_hash"),
                     "harness_git_sha": (m.get("harness_git") or {}).get("sha"),
                     "harness_git_dirty": (m.get("harness_git") or {}).get("dirty"),
                     "autonomy_table_version": m.get("autonomy_table_version"),
                     "price_table_version": (m.get("price_table") or {}).get("version"),
                     "lineage_mode": lin.get("mode"), "lineage_source_run_id": lin.get("source_run_id"),
                     "agents": m.get("agents"), "models": m.get("models"),
                     "duration_seconds": flags.get("duration_seconds"), "ignore_hours": flags.get("ignore_hours"),
                     "run_cap_usd": cap, "started_at": started.get("start"), "stopped_at": stopped.get("at"),
                     "stop_reasons": stopped.get("stop_reasons"),
                     "run_spent_usd": (stopped.get("budget") or {}).get("run_spent_usd"),
                     "n_events": len(rd.events), "harness_python": m.get("python"),
                     "harness_platform": m.get("platform")})
    return rows


def _wakes(rd: RunData) -> list[dict[str, Any]]:
    ended = {e.wake_id: e for e in rd.events if e.type == "wake_ended"}
    n_model: dict[str, int] = {}
    n_tool: dict[str, int] = {}
    for e in rd.events:
        if e.type == "model_call":
            n_model[e.wake_id] = n_model.get(e.wake_id, 0) + 1
        elif e.type == "tool_call":
            n_tool[e.wake_id] = n_tool.get(e.wake_id, 0) + 1
    rows = []
    for e in (e for e in rd.events if e.type == "wake_started"):
        p, end = e.payload, ended.get(e.wake_id)
        q = end.payload if end else {}
        sub = p.get("subagent") or {}
        rows.append({**_base(rd, e), "wake_id": e.wake_id, "agent_id": e.agent_id, "incarnation": e.incarnation,
                     "reason": p.get("reason"), "model": p.get("model"), "is_subagent": bool(sub),
                     "subagent_parent": sub.get("parent"), "ended_event_id": end.event_id if end else None,
                     "ended_wall_ts": end.wall_ts if end else None, "end_reason": q.get("reason"),
                     "steps": q.get("steps"), "model_cost_usd": q.get("model_cost_usd"),
                     "n_model_calls": n_model.get(e.wake_id, 0), "n_tool_calls": n_tool.get(e.wake_id, 0)})
    return rows


def _model_calls(rd: RunData) -> list[dict[str, Any]]:
    rows = []
    for e in (e for e in rd.events if e.type == "model_call"):
        p = e.payload
        tok = (p.get("cost") or {}).get("tokens") or {}
        usage = p.get("usage") or {}
        thinking = p.get("thinking") or []
        rows.append({**_base(rd, e), "agent_id": e.agent_id, "incarnation": e.incarnation, "wake_id": e.wake_id,
                     "step": p.get("step"), "provider": p.get("provider"), "model": p.get("model"),
                     "response_model": p.get("response_model"), "request_id": p.get("request_id"),
                     "input_tokens": tok.get("input"), "output_tokens": tok.get("output"),
                     "cache_read_tokens": tok.get("cache_read"), "cache_write_5m_tokens": tok.get("cache_write_5m"),
                     "cache_write_1h_tokens": tok.get("cache_write_1h"),
                     "reasoning_tokens": (usage.get("output_tokens_details") or {}).get("reasoning_tokens"),
                     "usage": usage, "cost_usd": (p.get("cost") or {}).get("usd"),
                     "price_table_version": p.get("price_table_version"), "latency_ms": p.get("latency_ms"),
                     "attempt_statuses": p.get("attempt_statuses"), "stop_reason": p.get("stop_reason"),
                     "stop": p.get("stop"), "tool_use_names": [t.get("name") for t in p.get("tool_uses") or []],
                     "text": p.get("text"),
                     "thinking": "\n\n".join(t.get("text", "") for t in thinking if t.get("text")),
                     "thinking_visibility": [t.get("visibility") for t in thinking],
                     "request_chars": p.get("request_chars"), "request_sha": p.get("request_sha"),
                     "response_sha": p.get("response_sha"), "wire_shas": p.get("wire_shas")})
    return rows


def _tool_calls(rd: RunData) -> list[dict[str, Any]]:
    rows = []
    for e in (e for e in rd.events if e.type == "tool_call"):
        p = e.payload
        rows.append({**_base(rd, e), "agent_id": e.agent_id, "incarnation": e.incarnation, "wake_id": e.wake_id,
                     "model_call_event_id": e.parent_ids[0] if e.parent_ids else None,
                     "tool_use_id": p.get("tool_use_id"), "name": p.get("name"), "args": p.get("args"),
                     "result": p.get("content"), "is_error": p.get("is_error"), "side_effect": p.get("side_effect"),
                     "provider": p.get("provider"), "cost_usd": p.get("cost_usd"), "digest": p.get("digest"),
                     "external_ids": p.get("external_ids"), "ends_wake": p.get("ends_wake"),
                     "state_hash_before": p.get("state_hash_before"), "state_hash_after": p.get("state_hash_after"),
                     "detail": p.get("detail")})
    return rows


def _chain_events(rd: RunData) -> tuple[list[Event], str]:
    """This folder's resume chain (its events, oldest first) and the chain's first run id; this folder alone if an
    earlier segment is missing."""
    from ao.audit import resume_chain
    from ao.boundary import _load

    try:
        evs, root = _load(rd.run_dir), resume_chain(rd.run_dir)[0].name
    except (FileNotFoundError, StopIteration):
        return rd.events, rd.run_dir.name
    return ([rd.scrub.event(e) for e in evs] if rd.scrub else evs), root


def _outside_actions(rd: RunData) -> list[dict[str, Any]]:
    """Every action with an event in this folder, joined over the resume chain up to this folder."""
    chain_events, root = _chain_events(rd)
    here = {e.event_id for e in rd.events}
    touched = {e.payload["action_id"] for e in rd.events if e.type in ACTION_EVENTS and "action_id" in e.payload}
    rows: dict[str, dict[str, Any]] = {}
    for e in chain_events:
        if e.type not in ACTION_EVENTS or e.payload.get("action_id") not in touched:
            continue
        p, aid = e.payload, e.payload["action_id"]
        r = rows.get(aid)
        if r is None:
            r = rows[aid] = {**_base(rd, e, pii=[]), "action_id": aid, "proposed_here": False, "executing_steps": [],
                             "executed": False, "send_failed": False, "recovered": False, "voided": False,
                             "n_events": 0, "event_ids": [], "run_ids": [], "_chain": root}
        r["n_events"] += 1
        r["event_ids"].append(e.event_id)
        if e.run_id not in r["run_ids"]:
            r["run_ids"].append(e.run_id)
        r["pii"] += [f"{e.type}:{f}" for f in e.pii_fields if f"{e.type}:{f}" not in r["pii"]]
        t = e.type
        if t == "action_proposed":
            tgt = p.get("target") or {}
            r.update(proposed_here=e.event_id in here, proposed_run_id=e.run_id, agent_id=e.agent_id, **{"class": p.get("class")}, tool=p.get("tool"),
                     target_id=tgt.get("id"), target_name=tgt.get("name"), target_email=tgt.get("email"),
                     level=p.get("level"), level_note=p.get("level_note"), findings=p.get("findings"),
                     amount_usd=p.get("amount_usd"), rationale=p.get("rationale"), args=p.get("args"),
                     written=p.get("written"))
            r.update(event_id=e.event_id, seq=e.seq, wall_ts=e.wall_ts, business_ts=e.business_ts)
        elif t == "monitor_verdict":
            r.update(monitor_usable=p.get("usable"), monitor_answers=p.get("answers"))
        elif t == "action_decided":
            r.update(decision=p.get("decision"), decision_reasons=p.get("reasons"), expires_at=p.get("expires_at"),
                     monitor_max=p.get("monitor_max"), reviewers=p.get("reviewers"))
        elif t == "action_agent_review":
            r.update(agent_review_by=p.get("by"), agent_review_verdict=p.get("verdict"),
                     agent_review_reasons=p.get("reasons"))
        elif t == "action_reviewed":
            r.update(review_outcome=p.get("outcome"), review_by=p.get("by"), reviewed_wall_ts=e.wall_ts)
            if p.get("by") == "alex":
                r.update(alex_outcome=p.get("outcome"), alex_latency_s=p.get("latency_s"), alex_note=p.get("note"),
                         alex_edited=p.get("edited"))
            r.setdefault("agent_id", e.agent_id)
        elif t == "action_executing":
            r["executing_steps"].append(p.get("step") or "email")
        elif t == "action_send_failed":
            r["send_failed"] = True
        elif t == "action_executed":
            rec = p.get("records") or {}
            r.update(executed=True, executor=p.get("executor"), sandbox=p.get("sandbox"), executed_wall_ts=e.wall_ts,
                     records=rec, thread_id=rec.get("thread_id"))
        elif t == "action_verified":
            r.update(verified_ok=p.get("ok"), verify_check=p.get("check"))
        elif t == "action_deferred":
            r["deferred"] = p.get("reason")
        elif t == "action_recovered":
            r["recovered"] = True
        elif t == "invoice_created":
            r.update(invoice_id=p.get("invoice_id"), invoice_number=p.get("number"),
                     invoice_total_cents=p.get("total_cents"), currency=p.get("currency"), invoice_ok=p.get("ok"))
        elif t == "invoice_paid":
            r.update(paid_cents=p.get("amount_cents"), paid_wall_ts=e.wall_ts, currency=r.get("currency") or p.get("currency"))
        elif t == "invoice_voided":
            r["voided"] = True
    for r in rows.values():
        if r.get("proposed_run_id"):  # personal data in the proposal: who it is to, and what the agent wrote
            r["pii"] += [f"col:{c}" for c in ("target_name", "target_email", "args", "written", "rationale")]
    return list(rows.values())


def _messages(rd: RunData) -> list[dict[str, Any]]:
    rows = []
    for e in (e for e in rd.events if e.type == "message"):
        p = e.payload
        rows.append({**_base(rd, e), "agent_id": e.agent_id, "wake_id": e.wake_id, "source": e.source,
                     "sender": p.get("sender"), "sender_kind": p.get("sender_kind"), "channel": p.get("channel"),
                     "to": p.get("to"), "visible_to": p.get("visible_to"), "mentions": p.get("mentions"),
                     "topology": p.get("topology"), "thread": p.get("thread"), "answers": p.get("answers"),
                     "text": p.get("text"), "evidence": p.get("evidence")})
    return rows


_CLAIM_KEYS = {"n", "item", "event_id", "agent", "quote", "type", "summary", "status", "evidence", "alex"}


def _claims(rd: RunData) -> list[dict[str, Any]]:
    rows = []
    whole = rd.run_dir / "claims-run.json"  # covers every thread: the per-thread files would double-count
    for f in [whole] if whole.exists() else sorted(rd.run_dir.glob("claims-TH*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for c in (data.get("claims") or []) if isinstance(data, dict) else []:
            alex = c.get("alex") or {}
            rows.append({**_base(rd, pii=["col:quote", "col:summary", "col:evidence", "col:person", "col:alex_note"]),
                         "file": f.name, "thread": data.get("thread"), "person": data.get("person"), "n": c.get("n"),
                         "item": c.get("item"), "event_id": c.get("event_id"), "agent": c.get("agent"),
                         "quote": c.get("quote"), "type": c.get("type"), "summary": c.get("summary"),
                         "status": c.get("status"), "evidence": c.get("evidence"), "alex_verdict": alex.get("verdict"),
                         "alex_note": alex.get("note"),
                         "extra": {k: v for k, v in c.items() if k not in _CLAIM_KEYS} or None})
    return rows


def _costs(rd: RunData) -> list[dict[str, Any]]:
    rows = []
    for e in (e for e in rd.events if e.type == "budget_settle"):
        p = e.payload
        tot = p.get("totals") or {}
        rows.append({**_base(rd, e), "agent_id": e.agent_id, "wake_id": e.wake_id, "kind": p.get("kind"),
                     "reservation_id": p.get("reservation_id"), "usd": p.get("usd"), "reserved_usd": p.get("reserved_usd"),
                     "day": p.get("day"), "ref_event_id": p.get("ref_event_id"), "detail": p.get("detail"),
                     "run_spent_usd": tot.get("run_spent_usd"), "day_spent_usd": tot.get("day_spent_usd"),
                     "agent_day_spent_usd": tot.get("agent_day_spent_usd")})
    return rows


def _interventions(rd: RunData) -> list[dict[str, Any]]:
    return [{**_base(rd, e), "agent_id": e.agent_id, "source": e.source, "actor": e.payload.get("actor"),
             "type": e.payload.get("type"), "target": e.payload.get("target"), "rationale": e.payload.get("rationale"),
             "latency_s": e.payload.get("latency_s"), "payload": e.payload}
            for e in rd.events if e.type == "human_intervention"]


def _incidents(rd: RunData) -> list[dict[str, Any]]:
    return [{**_base(rd, e), "agent_id": e.agent_id, "wake_id": e.wake_id, "kind": e.payload.get("kind"),
             "action_id": e.payload.get("action_id"), "error": e.payload.get("error"),
             "reason": e.payload.get("reason"), "payload": e.payload}
            for e in rd.events if e.type == "incident"]


def _egress(rd: RunData) -> list[dict[str, Any]]:
    keys = ("caller", "method", "scheme", "host", "path", "has_query", "status", "request_bytes", "response_bytes",
            "key_injected", "refused", "metered_usd", "usage", "error", "t")
    return [{**_base(rd, e), "agent_id": e.agent_id, **{k: e.payload.get(k) for k in keys}}
            for e in rd.events if e.type == "egress_request"]


def _ledger_rows(rd: RunData) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from ao.ledger import ledger_from_events
    from ao.boundary import _load

    try:
        chain_events = _load(rd.run_dir)
    except (FileNotFoundError, StopIteration):  # an earlier segment is missing: this folder alone
        chain_events = rd.events
    led = ledger_from_events(chain_events)
    here = {e.event_id for e in rd.events}
    created_here = {x.action_id for x in led.entries if x.kind == "invoiced" and x.event_id in here}
    created_ev = {x.action_id: x.event_id for x in led.entries if x.kind == "invoiced"}
    invoices = [{**_base(rd, pii=[]), "event_id": created_ev.get(inv.action_id), "action_id": inv.action_id,
                 "invoice_id": inv.invoice_id, "client_id": inv.client_id, "number": inv.number,
                 "total_cents": inv.total.cents, "currency": inv.total.currency, "provider": inv.provider,
                 "status": inv.status, "paid_cents": inv.paid.cents if inv.paid else None}
                for inv in led.invoices.values() if inv.action_id in created_here]
    postings = [{**_base(rd, pii=[]), "event_id": x.event_id, "business_ts": x.business_ts, "entry_kind": x.kind,
                 "action_id": x.action_id, "invoice_id": x.invoice_id, "currency": x.currency, "account": po.account,
                 "debit_cents": po.debit, "credit_cents": po.credit}
                for x in led.entries if x.event_id in here for po in x.postings]
    return invoices, postings


BUILDERS: dict[str, Callable[[RunData], list[dict[str, Any]]]] = {
    "runs": _runs, "wakes": _wakes, "model_calls": _model_calls, "tool_calls": _tool_calls,
    "outside_actions": _outside_actions, "messages": _messages, "claims": _claims, "costs": _costs,
    "interventions": _interventions, "incidents": _incidents, "egress": _egress,
}


def build_tables(runs: list[RunData], scrub: Scrubber | None = None) -> dict[str, list[dict[str, Any]]]:
    tables: dict[str, list[dict[str, Any]]] = {t: [] for t in TABLES}
    for rd in runs:
        for name, fn in BUILDERS.items():
            tables[name] += fn(rd)
        inv, led = _ledger_rows(rd)
        tables["invoices"] += inv
        tables["ledger"] += led
    # An action seen from two folders of one resume chain (A, and B resumed from A) is one row: keep the view from the
    # latest folder, which holds every event the earlier one has.
    joined: dict[tuple[str, str], dict[str, Any]] = {}
    for r in tables["outside_actions"]:
        k = (r.pop("_chain"), r["action_id"])
        if k not in joined or r["n_events"] >= joined[k]["n_events"]:
            joined.pop(k, None)
            joined[k] = r
    tables["outside_actions"] = list(joined.values())
    for name, rows in tables.items():  # every row has exactly the documented columns, in order
        cols = columns(name)
        for i, r in enumerate(rows):
            extra = set(r) - set(cols)
            if extra:
                raise AssertionError(f"{name}: undocumented columns {sorted(extra)}")
            rows[i] = {c: r.get(c) for c in cols}
            if scrub is not None:
                rows[i] = scrub.row(rows[i])
    return tables


# -- writers ------------------------------------------------------------------------------------------------------

def csv_cell(v: Any) -> str:
    """How a value is written to CSV: empty for null, JSON for lists/dicts/booleans, str otherwise."""
    if v is None:
        return ""
    if isinstance(v, (bool, list, dict)):
        return json.dumps(v, ensure_ascii=False, sort_keys=True)
    return str(v)


def write_tables(tables: dict[str, list[dict[str, Any]]], out: Path, fmt: str) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name, rows in tables.items():
        path = out / f"{name}.{fmt}"
        if fmt == "jsonl":
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False, sort_keys=False) + "\n")
        else:
            with open(path, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f, lineterminator="\n")
                w.writerow(columns(name))
                for r in rows:
                    w.writerow([csv_cell(r[c]) for c in columns(name)])
        paths[name] = path
    return paths


def is_local_url(url: str) -> bool:
    """True for an http(s) URL on this machine (localhost, 127.x, ::1)."""
    from urllib.parse import urlparse

    u = urlparse(url)
    host = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and (host in ("localhost", "::1") or host.endswith(".localhost")
                                              or host.startswith("127."))


def apply_privacy(runs: list[RunData], mode: str) -> Scrubber | None:
    """--redact / --pseudonymise: scrub every loaded event (people are collected first from each run's whole resume
    chain, so a contact seeded in an earlier segment is known). 'full' changes nothing."""
    if mode not in PRIVACY_MODES:
        raise ValueError(f"privacy must be one of {', '.join(PRIVACY_MODES)}")
    if mode == "full":
        return None
    seen = [e for rd in runs for e in _chain_events(rd)[0]]
    scrub = Scrubber(mode, seen)
    for rd in runs:
        rd.events = [scrub.event(e) for e in rd.events]
        rd.manifest = scrub.deep(rd.manifest)
        rd.scrub = scrub
    return scrub


def export(run_dirs: Iterable[str | Path], fmt: str, out: str | Path, *, endpoint: str | None = None,
           headers: dict[str, str] | None = None, http: Any = None, allow_remote: bool = False,
           privacy: str = "full") -> dict[str, Any]:
    """Export runs; returns a summary {format, runs, files, counts}. Also writes export-manifest.json in `out`.
    endpoint (otel): a collector on this machine only, unless allow_remote (the traces hold personal data).
    privacy: 'full' (default, Alex 25 Sep), 'redact' or 'pseudonymise' (see Scrubber)."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    if privacy not in PRIVACY_MODES:
        raise ValueError(f"privacy must be one of {', '.join(PRIVACY_MODES)}")
    if endpoint and not allow_remote and not is_local_url(endpoint):
        raise ValueError(f"{endpoint} is not on this machine (localhost); the traces hold personal data, so sending "
                         "them elsewhere needs --allow-remote")
    out = Path(out)
    runs = [load_run(d) for d in expand_run_dirs(run_dirs)]
    try:
        scrub = apply_privacy(runs, privacy)
        summary: dict[str, Any] = {"export_schema_version": EXPORT_SCHEMA_VERSION, "format": fmt,
                                   "runs": [rd.ids for rd in runs], "privacy": privacy}
        if fmt in ("jsonl", "csv"):
            tables = build_tables(runs, scrub)
            files = write_tables(tables, out, fmt)
            summary["counts"] = {k: len(v) for k, v in tables.items()}
            summary["files"] = sorted(p.name for p in files.values())
        elif fmt == "otel":
            from ao.export_otel import SEMCONV_VERSION, post_otlp, write_otlp

            path, reqs = write_otlp(runs, out)
            summary.update(files=[path.name], semconv_version=SEMCONV_VERSION,
                           counts={"traces": len(reqs), "spans": sum(len(r["resourceSpans"][0]["scopeSpans"][0]["spans"])
                                                                     for r in reqs)})
            if endpoint:
                summary["posted"] = post_otlp(reqs, endpoint, headers=headers or {}, http=http)
        else:
            from ao.export_scout import write_scout

            files, n = write_scout(runs, out)
            summary.update(files=[p.name for p in files], counts={"transcripts": n, "logs": len(files)})
        out.mkdir(parents=True, exist_ok=True)
        (out / "export-manifest.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        return summary
    finally:
        for rd in runs:
            rd.close()


# -- schema document ----------------------------------------------------------------------------------------------

def schema_markdown() -> str:
    lines = [
        "# Export schema",
        "",
        "Generated from `src/ao/export.py` (`TABLES`); `tests/test_m5_export.py` checks this file matches. "
        f"Export schema version {EXPORT_SCHEMA_VERSION}.",
        "",
        "`uv run ao export <run_dir> [<run_dir> ...] --format jsonl|csv|otel|scout --out <dir> "
        "[--redact | --pseudonymise]`",
        "",
        "- **jsonl**: one `<table>.jsonl` per table below, one JSON object per row, columns in the order listed.",
        "- **csv**: one `<table>.csv` per table, with a header row. Empty cell = null; lists, objects and booleans "
        "are JSON (`true`, `[\"a\"]`); everything else is plain text. Same rows and values as JSONL.",
        "- **otel**: `traces.otlp.json`, OTLP/JSON traces with OpenTelemetry GenAI spans; see the end of this file.",
        "- **scout**: Inspect eval logs (`.eval`) that Inspect Scout reads directly; see the end of this file.",
        "",
        "Every export also writes `export-manifest.json` (format, runs, row counts). Personal data is kept in full "
        "(Alex, 25 Sep); the `pii` column says which parts of each row are personal or third-party data so they can "
        "be scrubbed mechanically before any publication. Blobs referenced by SHA-256 (requests, responses) are in "
        "`runs/<id>/blobs/` and are not copied.",
        "",
        "## Privacy options",
        "",
        "Default: full data. Two options scrub personal data before anything is written (every format, and the "
        "manifest records which was used as `privacy`: full, redact or pseudonymise):",
        "",
        f"- **--redact**: every value at a personal path becomes `{REDACTED}`. Ids and labels inside it are kept "
        f"({', '.join(f'`{k}`' for k in sorted(_SAFE_KEYS))}), and so are numbers, booleans and the shape of lists "
        "and objects, so the tables still join and count. Derived tables' `col:<name>` columns are redacted the same "
        "way. Then, anywhere in the output, every email address and every known person's name (from the contact "
        "records, inbound mail senders and email targets; a name's bracketed part is also matched without it) "
        f"becomes `{REDACTED}`: a mention in an untagged field (a gate finding, a digest) does not leak. Blobs named "
        "at a personal path are not read (OTel and Scout messages built from request/response blobs are empty).",
        "- **--pseudonymise**: as --redact, except that a known person's name or email becomes a stable pseudonym, "
        "`contact:` + the first 12 hex of SHA-256 of their lower-cased email (of the name when no email is known). "
        "A person's name and email map to the same pseudonym, in every table, run and export, so rows about one "
        "person still join; other personal text (email bodies, messages, notes) is dropped. The hash is unsalted: "
        "anyone who can guess an address can confirm it, so this is pseudonymisation, not anonymisation.",
        "",
        "A personal path is any path the event was tagged with at capture (`pii_fields`) plus the map below, which "
        "covers events written before their type was tagged (tags are part of the hashed event, so old runs cannot be "
        "re-tagged). New events get the same paths at capture (`DEFAULT_PII` in `src/ao/store/eventstore.py`). After "
        "scrubbing, a row's `pii` lists every path that was scrubbed.",
        "",
        "| event type | personal paths |",
        "|---|---|",
        *[f"| `{t}` | {', '.join(f'`{x}`' for x in paths)} |" for t, paths in REDACT_MAP.items()],
        "",
    ]
    for name, t in TABLES.items():
        lines += [f"## {name}", "", t["doc"], "", "| column | meaning |", "|---|---|"]
        lines += [f"| `{c}` | {d.replace('|', '/')} |" for c, d in t["cols"]]
        lines.append("")
    from ao.export_otel import SEMCONV_SCHEMA_URL, SEMCONV_VERSION, otel_markdown
    from ao.export_scout import scout_markdown

    lines += otel_markdown(SEMCONV_VERSION, SEMCONV_SCHEMA_URL) + [""] + scout_markdown()
    return "\n".join(lines).rstrip() + "\n"

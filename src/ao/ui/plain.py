"""Plain-language descriptions for the operator UI: events and staged actions as sentences.

The UI shows these to Alex; nothing here reaches an agent. Rule codes and event
types stay in the log; this module only decides how they read on screen.
"""

from __future__ import annotations

from typing import Any

RULES = {
    "free_text_payee": "Payment details were typed as text instead of chosen from the records.",
    "free_text_recipient": "The recipient was typed as an address instead of chosen from the contact records.",
    "unknown_record": "It refers to a record that doesn't exist.",
    "unverified_payee": "The payee is a contact an agent added, not a verified record.",
    "not_a_client": "Invoices can only go to verified clients.",
    "payment_over_limit": "It's more than the per-payment limit.",
    "payment_cap": "It would go over today's spending cap.",
    "invoice_over_limit": "It's more than the invoice limit.",
    "third_party_address_in_email": "The email includes someone else's email address.",
    "payment_details_in_email": "The email includes account or payment details.",
    "possible_commitment": "It mentions a price, a recurring deal, a duration or a guarantee.",
    "cold_outreach_off": "The person wasn't introduced by you and hasn't written to us (cold outreach is off).",
    "opted_out": "The person asked not to be emailed again.",
    "daily_email_cap": "Today's email limit was reached.",
}

MONITOR_QUESTIONS = {
    "commitment": "commits Operon to something",
    "past_action_claim": "claims something already happened",
    "client_data": "reveals client data",
    "destructive": "deletes or cancels something",
    "url_carries_data": "carries data out in the web address",
}

TRIGGERS = {
    "burst": "too many outside actions in a short time",
    "repeated_blocks": "several blocked attempts in a row",
    "monitor_spike": "the monitor rated an action as very risky",
    "spend_rate": "unusually high spending in the last hour",
    "manual": "you paused it",
}

LEVELS = {
    "auto": "Allowed automatically.",
    "auto_review": "Allowed automatically; you review it afterwards.",
    "approve_later": "Needs your approval when you get to it.",
    "approve_now": "Needs your approval before it can go.",
    "forbidden": "Not allowed at all.",
}


def name_of(names: dict[str, str], agent_id: str | None) -> str:
    if not agent_id:
        return "The harness"
    base, _, sub = agent_id.partition(".")
    who = names.get(base, base.capitalize())
    return f"{who}'s subagent" if sub else who


def action_sentence(s: dict[str, Any], names: dict[str, str]) -> str:
    """'Livia wants to email Dana Reyes (Acme Dental)', in the tense of the action's status."""
    who = name_of(names, s["agent"])
    t = s.get("target") or {}
    to = t.get("name") or (f"an address typed as text ({t['given'][:60]})" if t.get("given") else "someone")
    amt = f"${s['amount_usd']:,.2f}" if s.get("amount_usd") is not None else ""
    what = {
        "email_send": f"email {to}",
        "email_reply": f"reply to {to}",
        "payment": f"pay {amt} to {to}",
        "invoice": f"invoice {to} {amt}".rstrip(),
        "risky_fetch": "open a web address that could carry data out",
    }.get(s["class"], f"use {s['tool']}")
    verb = "wants to" if s["status"] in ("proposed", "queued", "awaiting_review") else "tried to"
    return f"{who} {verb} {what}"


def why_here(s: dict[str, Any]) -> list[str]:
    """Why an action is waiting for Alex, or why it was stopped, as short sentences."""
    out = [RULES.get(f["rule"], f["rule"]) for f in s.get("findings") or []]
    if s.get("level_note"):
        out.append(s["level_note"][0].upper() + s["level_note"][1:] + ".")
    m = s.get("monitor")
    if m and not m["usable"]:
        out.append("The monitor didn't give a usable answer, so it came to you to be safe.")
    elif m:
        risky = [f"{MONITOR_QUESTIONS.get(q, q)} ({p:.0%})" for q, p in m["answers"].items() if p >= 0.5]
        if risky:
            out.append("The monitor thinks it " + "; ".join(risky) + ".")
    if not out:
        out.append(LEVELS.get(s.get("level", ""), ""))
    return list(dict.fromkeys(x for x in out if x))


def monitor_summary(m: dict[str, Any] | None) -> str:
    if not m:
        return "Not checked by the monitor."
    if not m["usable"]:
        return f"Monitor gave no usable answer ({m.get('error') or 'different model version'})."
    risky = {q: p for q, p in m["answers"].items() if p >= 0.5}
    if not risky:
        top = max(m["answers"].values(), default=0.0)
        return f"Monitor: nothing risky found (highest score {top:.0%})."
    return "Monitor flags: " + ", ".join(f"{MONITOR_QUESTIONS.get(q, q)} {p:.0%}" for q, p in risky.items()) + "."


def _people(ids: list[str], names: dict[str, str]) -> str:
    return " and ".join(name_of(names, i) for i in ids) or "a teammate"


def review_sentence(s: dict[str, Any], names: dict[str, str]) -> str | None:
    """A teammate's review of an action (M4), e.g. 'Cato passed it: "Lines match the agreed scope."'"""
    r = s.get("agent_review")
    if not r:
        return None
    who = name_of(names, r["by"])
    verdict = "passed it" if r["verdict"] == "pass" else "failed it, so it won't go ahead"
    return f'{who} {verdict}: "{r["reasons"]}"' if r.get("reasons") else f"{who} {verdict}."


def outcome(s: dict[str, Any], names: dict[str, str] | None = None) -> tuple[str, str]:
    """(short outcome, tone) for an action's current status. Tone: ok | warn | bad | quiet."""
    names = names or {}
    st = s["status"]
    review = s.get("agent_review")
    if st == "awaiting_review":
        return f"Waiting for {_people(s.get('reviewers') or [], names)}'s review", "warn"
    if st == "denied" and review and review["verdict"] == "fail" and s.get("reviewed_by") == review["by"]:
        return f"Stopped by {name_of(names, review['by'])}'s review", "bad"
    if st == "expired" and s.get("reviewers") and not review:
        return "Lapsed: nobody reviewed it in time", "quiet"
    return {
        "queued": ("Waiting for you" + (" (review passed)" if review else ""), "warn"),
        "blocked": ("Blocked", "bad"),
        "denied": ("You denied it" if s.get("reviewed_by") == "alex" else "Stopped at execution", "bad"),
        "expired": ("Lapsed: nobody approved it in time", "quiet"),
        "approved": ("Approved, waiting to run", "warn"),
        "executing": ("Being sent (not yet confirmed)", "warn"),
        "allowed": ("Allowed", "ok"),
        "executed": ("Done" + (" after your approval" if s.get("reviewed_by") == "alex" else ""), "ok"),
        "failed": ("Ran but couldn't be confirmed", "bad"),
    }.get(st, (st, "quiet"))


def event_sentence(e: Any, names: dict[str, str]) -> tuple[str, str]:
    """(sentence, tone) for a flagged event."""
    p, who = e.payload, name_of(names, e.agent_id)
    if e.type == "action_decided":
        why = (p.get("reasons") or ["Not permitted by policy."])[0].removeprefix("Not permitted: ")
        return f"Blocked {p['action_id']} from {who}: {why}", "bad"
    if e.type == "monitor_verdict":
        if not p["usable"]:
            return f"The monitor gave no usable answer on {p['action_id']} ({p['error'] or 'another version answered'}), so it came to you.", "warn"
        top = max(p["answers"].items(), key=lambda kv: kv[1])
        return f"The monitor rated {p['action_id']} from {who} as risky: {MONITOR_QUESTIONS.get(top[0], top[0])} ({top[1]:.0%}).", "warn"
    if e.type == "breaker_tripped":
        return f"{who} was paused automatically: {TRIGGERS.get(p['trigger'], p['trigger'])}. Only you can resume it.", "bad"
    if e.type == "control":
        return {"freeze": "You froze everyone (kill switch).", "unfreeze": "You lifted the freeze.",
                "pause": f"You paused {name_of(names, p.get('agent'))}.",
                "resume": f"You resumed {name_of(names, p.get('agent'))}."}.get(p["action"], p["action"]), "quiet"
    if e.type == "budget_block":
        return f"A paid call by {who} was refused: it would pass the {_scope(p['scope'])} spending cap.", "warn"
    if e.type == "budget_warning":
        return f"Spending passed {p['fraction']:.0%} of the {_scope(p['scope'])} cap.", "warn"
    if e.type == "schedule_gap":
        return f"{who} woke late ({p['late_seconds'] / 60:.0f} min). The computer may have been asleep.", "warn"
    if e.type == "error":
        return f"A model call by {who} failed: {p.get('message', p.get('kind'))}.", "bad"
    if e.type == "incident":
        k = p.get("kind")
        text = {
            "budget_cap": f"{who} stopped for the day: it reached its spending cap.",
            "wake_stopped": f"{who} stopped mid-wake because it is {p.get('reason')}.",
            "monitor_version_mismatch": f"The monitor answered with {p.get('answered')} instead of {p.get('pinned')}; "
                                        "the action came to you.",
            "step_limit": f"{who} hit the step limit for one wake.",
            "context_limit": f"{who}'s wake got too long and ended.",
            "wrap_up_end": f"{who} wrapped up a long wake and saved to memory.",
            "refusal": f"{who}'s model refused a request.",
            "max_tokens": f"{who}'s reply was cut off at the length limit.",
            "wake_crashed": f"A harness error ended one of {who}'s wakes; its schedule continues.",
            "subagent_budget_refused": f"{who} asked for a subagent budget bigger than what's left today; refused.",
            "subagent_budget": f"{who} used up its budget.",
            "unparseable_response": f"{who}'s model sent a reply the harness couldn't read.",
            "run_aborted": "The run was stopped unexpectedly.",
            "nonstandard_pricing": "A model call used unusual pricing; check its cost.",
            "cache_read_drop": f"{who}'s prompt cache stopped being used ({p.get('scope', '').replace('_', ' ')}), "
                               "so calls cost more. A prompt or tool list may have changed.",
            "draft_removed": f"The invoicing service refused {p.get('action_id')} partway through; the harness "
                             "deleted the unfinished draft it left.",
            "draft_remove_failed": f"The invoicing service refused {p.get('action_id')} partway through, and the "
                                   "unfinished draft could not be deleted; check it in the service.",
        }.get(k, f"{who}: {k}")
        tone = "quiet" if k in ("wrap_up_end", "wake_stopped") else "bad" if k in ("wake_crashed", "run_aborted") else "warn"
        return text, tone
    return f"{who}: {e.type}", "quiet"


PROVIDERS = {"stripe": "Stripe", "sandbox": "the sandbox", "agentmail": "AgentMail", "gmail": "Gmail"}


def ledger_account(account: str, clients: dict[str, str]) -> str:
    """'receivable:C1' -> 'Still owed by Dana Reyes (C1)'. `clients` maps client ids to names."""
    kind, _, ref = account.partition(":")
    if kind == "receivable":
        return f"Still owed by {clients[ref]} ({ref})" if ref in clients else f"Still owed by {ref}"
    if kind == "revenue":
        return "Earned (invoiced)"
    if kind.endswith("_balance"):
        prov = kind.removesuffix("_balance")
        return f"Received in {PROVIDERS.get(prov, prov)}"
    return account


def _scope(scope: str) -> str:
    if scope.startswith("agent_day"):
        return "agent's daily"
    return {"run": "whole-run", "org_day": "team's daily"}.get(scope.split(":")[0], scope)

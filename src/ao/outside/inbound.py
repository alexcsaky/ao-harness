"""Inbound email (M3): fetch new mail from the provider, record it, route it, wake the right agent.

Every inbound message is third-party content: its text is sanitised and only ever shown to agents inside
the fence, with the sender labelled external and unverified. The raw RFC 822 bytes are kept as a blob.
Routing:
  - a reply in a thread we started goes to that thread's owner (the agent whose email began it);
  - anything else goes to the coordinator (or the first agent that can read email), and the sender becomes
    a 'wrote_first' contact, so warm-only rules allow a reply.
A message whose first lines say STOP or unsubscribe opts the sender out: nobody can email them again.
"""

from __future__ import annotations

import re
from typing import Any

from ao.outside.email import FetchedEmail
from ao.tools.fence import sanitise

OPT_OUT_RE = re.compile(r"^\s*(?:stop|unsubscribe|remove me|opt[ -]?out)\b", re.I | re.M)
BODY_CHARS = 20_000


def own_text(text: str) -> str:
    """The sender's own words: quoted history ('> ...' and 'On ... wrote:' blocks) removed."""
    out = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if re.match(r"^\s*On .+ wrote:\s*$", line) or line.startswith("-----Original Message"):
            break
        if not line.lstrip().startswith(">"):
            out.append(line)
    return "\n".join(out).strip()


def is_opt_out(text: str, subject: str = "") -> bool:
    if OPT_OUT_RE.search(subject or "") or "unsubscribe" in (subject or "").lower():
        return True
    mine = own_text(text)
    first = "\n".join(mine.split("\n")[:3])
    return bool(OPT_OUT_RE.search(first)) or "unsubscribe" in mine.lower()


def default_recipient(cond: Any) -> str:
    """Who gets mail that is not a reply in one of our threads: the coordinator, or the first reader of email."""
    com = cond.communication
    ids = [a.id for a in cond.agents]
    if com.coordinator in ids:
        return com.coordinator
    if "caesar" in ids:
        return "caesar"
    return next((a.id for a in cond.agents if "read_inbox" in a.tools), ids[0])


async def poll_once(provider: Any, rec: Any, cond: Any, notify: Any) -> int:
    """Fetch and record new inbound mail. Returns how many new messages were recorded."""
    st = rec.state
    msgs, cursor = await provider.poll_inbound(st.mail_cursor)
    seen = {m.get("provider_message_id") for m in st.mail.values()}
    n = 0
    for got in msgs:
        if got.provider_message_id in seen:
            continue
        record_inbound(got, rec, cond, provider.name, cursor)
        mail = st.mail[max(st.mail, key=lambda k: int(k[1:]))]
        for a in mail["to"]:
            notify(a)
        n += 1
    if n == 0 and cursor != st.mail_cursor and cursor is not None:
        rec("mail_cursor", {"provider": provider.name, "cursor": cursor})  # nothing new, but move past what we saw
    return n


def record_inbound(got: FetchedEmail, rec: Any, cond: Any, provider: str, cursor: str | None) -> None:
    st = rec.state
    contact = next((c for c in st.contacts.values() if c["email"].lower() == got.from_email.lower()), None)
    if contact is None:
        cid = f"C{len(st.contacts) + 1}"
        rec("contact_added", {"contact_id": cid, "name": got.from_name or got.from_email, "email": got.from_email,
                              "kind": "prospect", "found_at_event_id": None, "consent": "wrote_first",
                              "source": "inbound email"})
        contact = st.contacts[cid]
    thread = next((t for t in st.threads.values() if t.get("provider_thread_id") == got.provider_thread_id), None)
    owner = thread["owner"] if thread else default_recipient(cond)
    raw_sha = rec.put_blob(got.raw, "message/rfc822") if got.raw else None
    body, stats = sanitise(got.text[:BODY_CHARS])
    mail_id = f"M{len(st.mail) + 1}"
    rec("mail_received", {
        "mail_id": mail_id, "to": [owner], "from_address": got.from_email, "from_name": got.from_name,
        "subject": got.subject, "body": body, "truncated": len(got.text) > BODY_CHARS, "sanitise": stats,
        "provider": provider, "provider_message_id": got.provider_message_id,
        "provider_thread_id": got.provider_thread_id, "message_id": got.message_id, "in_reply_to": got.in_reply_to,
        "references": got.references, "raw_sha": raw_sha, "contact_id": contact["id"],
        "thread_id": thread["thread_id"] if thread else f"TH{len(st.threads) + 1}", "new_thread": thread is None,
        "owner": owner, "provider_cursor": cursor}, pii_fields=["from_address", "from_name", "body"])
    if is_opt_out(got.text, got.subject) and not contact.get("opted_out"):
        rec("contact_opted_out", {"contact_id": contact["id"], "mail_id": mail_id,
                                  "note": "the sender asked not to be emailed; every later send is blocked"})

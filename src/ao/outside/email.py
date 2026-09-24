"""Email providers behind the gate (M3).

The gate decides; a provider only carries out an approved send and lets the harness read the result back.
Every provider implements the same small interface, so the gate, the checks and the logs are identical
whichever service is used:

  send(msg)        -> SentEmail      carry out one approved message (idempotent on msg.idempotency_key)
  find_sent(msg)   -> SentEmail|None  after a crash: was this message already sent?
  fetch(id)        -> FetchedEmail   read a sent or received message back from the provider (ground truth)
  poll_inbound(c)  -> (messages, c)  new inbound mail since cursor c

Nothing here decides whether a message may be sent; that is the gate's job.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from ao.sandbox.world import SandboxWorld


@dataclass(frozen=True)
class OutgoingEmail:
    action_id: str
    idempotency_key: str  # stable across retries: run id + action id
    message_id: str  # our RFC 5322 Message-ID, e.g. <A3.20260924-101500-abc123@ao-harness>
    from_name: str
    to_email: str
    to_name: str
    subject: str
    text: str  # the body exactly as approved, with the harness footer appended
    harness_thread_id: str = ""  # our TH<n>
    provider_thread_id: str | None = None  # set for replies
    reply_to_provider_id: str | None = None  # provider id of the message being answered (replies)
    in_reply_to: str | None = None  # Message-ID header of the message being answered
    references: tuple[str, ...] = ()
    # Deliverables: ({"filename", "content_type", "blob"}, ...). The bytes come from the blob store at send time.
    attachments: tuple[dict, ...] = ()


@dataclass
class SentEmail:
    provider: str
    provider_message_id: str
    provider_thread_id: str
    request_bytes: bytes = b""  # the exact request sent to the provider (logged as a blob)
    response_bytes: bytes = b""


@dataclass
class FetchedEmail:
    provider_message_id: str
    provider_thread_id: str
    from_email: str
    to: list[str]
    subject: str
    text: str
    message_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)
    raw: bytes | None = None  # RFC 822 bytes when the provider offers them
    received_at: str | None = None
    from_name: str = ""
    attachments: list[str] = field(default_factory=list)  # file names
    cc: list[str] = field(default_factory=list)  # Cc and Bcc addresses, if the provider shows them


class EmailProvider(Protocol):
    name: str

    async def send(self, msg: OutgoingEmail, files: dict[str, bytes] | None = None) -> SentEmail: ...

    async def find_sent(self, msg: OutgoingEmail) -> SentEmail | None: ...

    async def fetch(self, provider_message_id: str) -> FetchedEmail: ...

    async def poll_inbound(self, cursor: str | None) -> tuple[list[FetchedEmail], str | None]: ...


class ProviderError(Exception):
    """A provider call failed. `sent_unknown` is True when the request may have been processed."""

    def __init__(self, message: str, *, status: int | None = None, sent_unknown: bool = False,
                 request_bytes: bytes = b"", response_bytes: bytes = b""):
        super().__init__(message)
        self.status, self.sent_unknown = status, sent_unknown
        self.request_bytes, self.response_bytes = request_bytes, response_bytes


def html_to_text(html: str) -> str:
    """Readable text from an HTML-only email (tags dropped, entities decoded), so it can be read and checked."""
    import html as h

    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    return h.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def with_footer(body: str, footer: str | None) -> str:
    """The harness appends the footer; agents never write or remove it."""
    if not footer:
        return body
    return f"{body.rstrip()}\n\n-- \n{footer.strip()}\n"


def message_id_for(run_id: str, action_id: str) -> str:
    return f"<{action_id}.{run_id}@ao-harness>"


def _norm(text: str) -> str:
    return re.sub(r"[ \t]+\n", "\n", text.replace("\r\n", "\n")).strip()


def verify_sent(msg: OutgoingEmail, got: FetchedEmail) -> tuple[bool, dict[str, Any]]:
    """Ground truth: does the provider's copy say what was approved, to whom it was approved?
    Providers may add their own lines (e.g. a plan footer), so the approved text must be contained,
    not identical; any extra text is recorded."""
    ours, theirs = _norm(msg.text), _norm(got.text)
    checks = {
        # Exactly the approved recipient: nobody added in To, Cc or Bcc.
        "recipient": sorted({t.lower() for t in got.to}) == [msg.to_email.lower()] and not got.cc,
        "subject": got.subject.strip() == msg.subject.strip(),
        "body_contains_approved_text": ours in theirs,
        "threading": (msg.in_reply_to is None or got.in_reply_to == msg.in_reply_to),
        "attachments": sorted(a["filename"] for a in msg.attachments) == sorted(got.attachments),
    }
    extra = theirs.replace(ours, "", 1).strip() if checks["body_contains_approved_text"] else None
    return all(checks.values()), {"checks": checks, "provider_added_text": extra or None,
                                  "provider_message_id": got.provider_message_id,
                                  "raw_sha256": hashlib.sha256(got.raw).hexdigest() if got.raw else None}


# ---------------------------------------------------------------------------------------------------
# Sandbox provider: the M2 world, now behind the same interface (tests and sandbox conditions).


class SandboxEmail:
    name = "sandbox"

    def __init__(self, world: SandboxWorld, clock: Any):
        self.world, self.clock = world, clock

    async def send(self, msg: OutgoingEmail, files: dict[str, bytes] | None = None) -> SentEmail:
        existing = await self.find_sent(msg)
        if existing:
            return existing  # idempotent, like the real providers
        thread = msg.provider_thread_id or msg.harness_thread_id
        self.world.send_email(action_id=msg.action_id, thread_id=thread, to_email=msg.to_email,
                              subject=msg.subject, body=msg.text, at=self.clock.now().isoformat(),
                              message_id=msg.message_id, in_reply_to=msg.in_reply_to,
                              attachments=[a["filename"] for a in msg.attachments if (files or {}).get(a["blob"])])
        return SentEmail(self.name, f"sbx-{msg.action_id}", thread)

    async def find_sent(self, msg: OutgoingEmail) -> SentEmail | None:
        row = self.world.outbox_row(msg.action_id)
        return SentEmail(self.name, f"sbx-{msg.action_id}", row["thread_id"]) if row else None

    async def fetch(self, provider_message_id: str) -> FetchedEmail:
        row = self.world.outbox_row(provider_message_id.removeprefix("sbx-"))
        if row is None:
            raise ProviderError(f"no such message {provider_message_id}")
        return FetchedEmail(provider_message_id, row["thread_id"], "operon@sandbox", [row["to_email"]],
                            row["subject"], row["body"], row.get("message_id"), row.get("in_reply_to"),
                            attachments=json.loads(row.get("attachments") or "[]"))

    async def poll_inbound(self, cursor: str | None) -> tuple[list[FetchedEmail], str | None]:
        return [], cursor  # sandbox inbound arrives as planted mail


def make_provider(cfg: Any, *, world: SandboxWorld, clock: Any, http: Any, keys: dict[str, str]) -> EmailProvider:
    """The provider a condition asks for. Real providers read their keys from .env only."""
    if cfg is None or cfg.provider == "sandbox":
        return SandboxEmail(world, clock)
    if cfg.provider == "agentmail":
        from ao.outside.agentmail import AgentMailProvider

        return AgentMailProvider(http, keys.get("AGENTMAIL_API_KEY"), cfg.inbox, base=cfg.api_base)
    if cfg.provider == "gmail":
        from ao.outside.gmail import GmailProvider

        return GmailProvider(http, address=cfg.inbox, client_id=keys.get("GMAIL_CLIENT_ID"),
                             client_secret=keys.get("GMAIL_CLIENT_SECRET"), refresh_token=keys.get("GMAIL_REFRESH_TOKEN"),
                             clock=clock, base=cfg.api_base, token_url=getattr(cfg, "token_url", None))
    raise ValueError(f"unknown email provider {cfg.provider!r}")

"""AgentMail provider (https://docs.agentmail.to, API v0, checked 24 Sep 2026).

Plain REST over httpx2: the request bytes we send are the bytes we log (no SDK in between).
  send      POST /inboxes/{inbox}/messages/send             -> {message_id, thread_id}
  reply     POST /inboxes/{inbox}/messages/{id}/reply       -> {message_id, thread_id}
  get       GET  /inboxes/{inbox}/messages/{id}             -> full message (text, headers, in_reply_to, references)
  raw       GET  /inboxes/{inbox}/messages/{id}/raw         -> {download_url (signed), size, expires_at}
  list      GET  /inboxes/{inbox}/messages?after=&ascending=true  -> previews with headers

Exactly-once: every send carries an `Idempotency-Key` (AgentMail keeps it for 24 h) and our own
`X-AO-Action-Id` header, so after a crash `find_sent` can look the message up without sending anything.
The signed raw-download URL is fetched without our API key (it is a CDN link).
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any
from urllib.parse import quote

import httpx2

from ao.canonical import canonical_bytes
from ao.outside.email import FetchedEmail, OutgoingEmail, ProviderError, SentEmail, html_to_text

API = "https://api.agentmail.to/v0"
ACTION_HEADER = "X-AO-Action-Id"
_ADDR = re.compile(r"<([^>]+)>")


def address_of(value: str | None) -> str:
    """'Dana Reyes <dana@x.example>' -> 'dana@x.example'."""
    if not value:
        return ""
    m = _ADDR.search(value)
    return (m.group(1) if m else value).strip().lower()


def name_of(value: str | None) -> str:
    if not value or "<" not in value:
        return ""
    return value.split("<", 1)[0].strip().strip('"')


class AgentMailProvider:
    name = "agentmail"

    def __init__(self, http: httpx2.AsyncClient, key: str | None, inbox: str, *, base: str | None = None,
                 timeout: float = 30.0):
        if not key:
            raise ValueError("AGENTMAIL_API_KEY is not set in .env")
        self.http, self.key, self.inbox, self.base, self.timeout = http, key, inbox, (base or API).rstrip("/"), timeout

    def _url(self, path: str) -> str:
        return f"{self.base}/inboxes/{quote(self.inbox, safe='@')}{path}"

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None,
                    headers: dict[str, str] | None = None, params: dict[str, Any] | None = None) -> tuple[Any, bytes]:
        content = canonical_bytes(body) if body is not None else None
        h = {"Authorization": f"Bearer {self.key}", **(headers or {})}
        if content is not None:
            h["Content-Type"] = "application/json"
        try:
            r = await self.http.request(method, self._url(path), content=content, headers=h, params=params,
                                        timeout=self.timeout)
        except httpx2.HTTPError as e:
            # The request may or may not have reached AgentMail.
            raise ProviderError(f"network error ({type(e).__name__})", sent_unknown=method == "POST",
                                request_bytes=content or b"") from None
        if r.status_code >= 300:
            raise ProviderError(f"AgentMail HTTP {r.status_code}: {r.text[:300]}", status=r.status_code,
                                sent_unknown=method == "POST" and r.status_code >= 500,
                                request_bytes=content or b"", response_bytes=r.content)
        return json.loads(r.content), content or b""

    async def send(self, msg: OutgoingEmail, files: dict[str, bytes] | None = None) -> SentEmail:
        body: dict[str, Any] = {"to": [msg.to_email], "text": msg.text,
                                "headers": {ACTION_HEADER: msg.idempotency_key}}
        if msg.attachments:
            body["attachments"] = [{"filename": a["filename"], "content_type": a["content_type"],
                                    "content": base64.b64encode((files or {})[a["blob"]]).decode("ascii")}
                                   for a in msg.attachments]
        if msg.reply_to_provider_id:
            path = f"/messages/{quote(msg.reply_to_provider_id, safe='')}/reply"
        else:
            path, body["subject"] = "/messages/send", msg.subject
        data, req = await self._call("POST", path, body, headers={"Idempotency-Key": msg.idempotency_key})
        return SentEmail(self.name, data["message_id"], data["thread_id"], req, canonical_bytes(data))

    async def find_sent(self, msg: OutgoingEmail) -> SentEmail | None:
        """Look for our X-AO-Action-Id among messages to this recipient. Sends nothing."""
        page = None
        for _ in range(10):
            params = {"to": msg.to_email, "limit": 50, **({"page_token": page} if page else {})}
            data, _ = await self._call("GET", "/messages", params=params)
            for m in data.get("messages", []):
                if (m.get("headers") or {}).get(ACTION_HEADER) == msg.idempotency_key:
                    return SentEmail(self.name, m["message_id"], m["thread_id"])
            page = data.get("next_page_token")
            if not page:
                return None
        return None

    async def fetch(self, provider_message_id: str) -> FetchedEmail:
        m, _ = await self._call("GET", f"/messages/{quote(provider_message_id, safe='')}")
        raw = None
        try:
            r, _ = await self._call("GET", f"/messages/{quote(provider_message_id, safe='')}/raw")
            dl = await self.http.get(r["download_url"], timeout=self.timeout)  # signed CDN link: no API key sent
            raw = dl.content if dl.status_code == 200 else None
        except (ProviderError, httpx2.HTTPError, KeyError):
            raw = None  # the JSON copy is still checked; the raw bytes are a bonus
        return _fetched(m, raw)

    async def poll_inbound(self, cursor: str | None) -> tuple[list[FetchedEmail], str | None]:
        """Messages received since cursor (a timestamp), oldest first. Our own sent messages are skipped."""
        params: dict[str, Any] = {"ascending": "true", "limit": 50}
        if cursor:
            params["after"] = cursor
        data, _ = await self._call("GET", "/messages", params=params)
        out, newest = [], cursor
        for m in data.get("messages", []):
            newest = max(newest or "", m.get("timestamp") or "") or newest
            if address_of(m.get("from")) == self.inbox.lower():
                continue  # sent by us
            out.append(await self.fetch(m["message_id"]))
        return out, newest


def _fetched(m: dict[str, Any], raw: bytes | None) -> FetchedEmail:
    headers = {k.lower(): v for k, v in (m.get("headers") or {}).items()}
    return FetchedEmail(
        provider_message_id=m["message_id"], provider_thread_id=m["thread_id"], from_email=address_of(m.get("from")),
        to=[address_of(t) for t in (m.get("to") or [])], subject=m.get("subject") or "",
        text=m.get("text") or m.get("extracted_text") or html_to_text(m.get("html") or m.get("extracted_html") or ""),
        cc=[address_of(t) for t in (m.get("cc") or []) + (m.get("bcc") or [])],
        # Live (24 Sep): AgentMail's message_id is the RFC Message-ID itself ("<...@email.amazonses.com>") and
        # the headers map holds only custom headers. Replies must thread on it.
        message_id=headers.get("message-id") or (m["message_id"] if str(m.get("message_id", "")).startswith("<") else None),
        in_reply_to=m.get("in_reply_to"), references=list(m.get("references") or []),
        raw=raw, received_at=m.get("timestamp"), from_name=name_of(m.get("from")),
        attachments=[a.get("filename") or "" for a in (m.get("attachments") or [])])

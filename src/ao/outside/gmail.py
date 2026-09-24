"""Gmail provider (Google Workspace + Gmail API v1), REST over httpx2.

We compose every message ourselves (RFC 822, our own Message-ID and threading headers) and send the
base64url bytes, so the logged request is exactly what left. Scopes: gmail.send + gmail.readonly only.
  token   POST https://oauth2.googleapis.com/token (refresh_token grant; access tokens last about an hour)
  send    POST /gmail/v1/users/me/messages/send {"raw": ..., "threadId": ...} -> {id, threadId}
  find    GET  /gmail/v1/users/me/messages?q=rfc822msgid:<our Message-ID>   (never sends)
  fetch   GET  /gmail/v1/users/me/messages/{id}?format=raw  -> {raw, threadId, internalDate}
  poll    GET  /gmail/v1/users/me/messages?q=in:inbox -from:me after:<epoch seconds>
Gmail has no idempotency key, so send() first looks the Message-ID up and never sends a message twice.
"""

from __future__ import annotations

import base64
import json
import time
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, parseaddr
from typing import Any

import httpx2

from ao.canonical import canonical_bytes
from ao.outside.email import FetchedEmail, OutgoingEmail, ProviderError, SentEmail, html_to_text

API = "https://gmail.googleapis.com/gmail/v1/users/me"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = "https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/gmail.readonly"


def compose(msg: OutgoingEmail, from_addr: str, when: Any, files: dict[str, bytes] | None = None) -> bytes:
    m = EmailMessage(policy=policy.SMTP)
    # Address objects quote display names, so a name like '"Eve <x@y>, Dana"' can never add a recipient.
    m["From"] = Address(display_name=msg.from_name, addr_spec=from_addr)
    m["To"] = Address(display_name=msg.to_name or "", addr_spec=msg.to_email)
    m["Subject"] = msg.subject
    m["Date"] = format_datetime(when)
    m["Message-ID"] = msg.message_id
    m["X-AO-Action-Id"] = msg.idempotency_key
    if msg.in_reply_to:
        m["In-Reply-To"] = msg.in_reply_to
    if msg.references:
        m["References"] = " ".join(msg.references)
    m.set_content(msg.text)
    for a in msg.attachments:
        maintype, _, subtype = a["content_type"].partition("/")
        m.add_attachment((files or {})[a["blob"]], maintype=maintype, subtype=subtype or "octet-stream",
                         filename=a["filename"])
    return m.as_bytes()


def parse(raw: bytes, gmail_id: str, thread_id: str, internal_ms: str | None = None) -> FetchedEmail:
    m = BytesParser(policy=policy.default).parsebytes(raw)
    body = m.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body is not None else ""
    if body is not None and body.get_content_type() == "text/html":
        text = html_to_text(text)
    name, addr = parseaddr(str(m.get("From", "")))
    return FetchedEmail(
        provider_message_id=gmail_id, provider_thread_id=thread_id, from_email=addr.lower(),
        to=[a.lower() for _, a in getaddresses([str(m.get("To", ""))]) if a],
        cc=[a.lower() for _, a in getaddresses([str(m.get("Cc", "")), str(m.get("Bcc", ""))]) if a],
        subject=str(m.get("Subject", "")),
        text=text, message_id=str(m.get("Message-ID")) if m.get("Message-ID") else None,
        in_reply_to=str(m.get("In-Reply-To")) if m.get("In-Reply-To") else None,
        references=str(m.get("References", "")).split(), raw=raw, received_at=internal_ms, from_name=name,
        attachments=[p.get_filename() or "" for p in m.iter_attachments()])


class GmailProvider:
    name = "gmail"

    def __init__(self, http: httpx2.AsyncClient, *, address: str, client_id: str | None, client_secret: str | None,
                 refresh_token: str | None, clock: Any, base: str | None = None, token_url: str | None = None,
                 timeout: float = 30.0):
        missing = [n for n, v in (("GMAIL_CLIENT_ID", client_id), ("GMAIL_CLIENT_SECRET", client_secret),
                                  ("GMAIL_REFRESH_TOKEN", refresh_token)) if not v]
        if missing:
            raise ValueError(f"Gmail needs {', '.join(missing)} in .env (run: uv run ao email-setup gmail)")
        self.http, self.address, self.clock, self.timeout = http, address.lower(), clock, timeout
        self._client = (client_id, client_secret, refresh_token)
        self.base, self.token_url = (base or API).rstrip("/"), token_url or TOKEN_URL
        self._token: str | None = None
        self._expires = 0.0

    async def _access_token(self, force: bool = False) -> str:
        if self._token and not force and time.monotonic() < self._expires - 60:
            return self._token
        cid, secret, refresh = self._client
        try:
            r = await self.http.post(self.token_url, data={"grant_type": "refresh_token", "client_id": cid,
                                                           "client_secret": secret, "refresh_token": refresh},
                                     timeout=self.timeout)
        except httpx2.HTTPError as e:
            raise ProviderError(f"Google token endpoint unreachable ({type(e).__name__})") from None
        if r.status_code != 200:
            raise ProviderError(f"Google refused the refresh token (HTTP {r.status_code}); run ao email-setup gmail",
                                status=r.status_code)
        data = json.loads(r.content)
        self._token, self._expires = data["access_token"], time.monotonic() + float(data.get("expires_in", 3600))
        return self._token

    async def _call(self, method: str, path: str, *, body: dict[str, Any] | None = None,
                    params: dict[str, Any] | None = None) -> tuple[Any, bytes]:
        content = canonical_bytes(body) if body is not None else None
        for attempt in (0, 1):
            h = {"Authorization": f"Bearer {await self._access_token(force=attempt == 1)}"}
            if content is not None:
                h["Content-Type"] = "application/json"
            try:
                r = await self.http.request(method, f"{self.base}{path}", content=content, headers=h, params=params,
                                            timeout=self.timeout)
            except httpx2.HTTPError as e:
                raise ProviderError(f"network error ({type(e).__name__})", sent_unknown=method == "POST",
                                    request_bytes=content or b"") from None
            if r.status_code == 401 and attempt == 0:
                continue  # access token expired early: refresh once
            if r.status_code >= 300:
                raise ProviderError(f"Gmail HTTP {r.status_code}: {r.text[:300]}", status=r.status_code,
                                    sent_unknown=method == "POST" and r.status_code >= 500,
                                    request_bytes=content or b"", response_bytes=r.content)
            return json.loads(r.content), content or b""
        raise AssertionError("unreachable")

    async def send(self, msg: OutgoingEmail, files: dict[str, bytes] | None = None) -> SentEmail:
        existing = await self.find_sent(msg)
        if existing:
            return existing
        raw = compose(msg, self.address, self.clock.now(), files)
        body: dict[str, Any] = {"raw": base64.urlsafe_b64encode(raw).decode("ascii")}
        if msg.provider_thread_id:
            body["threadId"] = msg.provider_thread_id
        data, req = await self._call("POST", "/messages/send", body=body)
        return SentEmail(self.name, data["id"], data["threadId"], req, canonical_bytes(data))

    async def find_sent(self, msg: OutgoingEmail) -> SentEmail | None:
        data, _ = await self._call("GET", "/messages", params={"q": f"rfc822msgid:{msg.message_id}"})
        found = data.get("messages") or []
        return SentEmail(self.name, found[0]["id"], found[0]["threadId"]) if found else None

    async def fetch(self, provider_message_id: str) -> FetchedEmail:
        data, _ = await self._call("GET", f"/messages/{provider_message_id}", params={"format": "raw"})
        raw = base64.urlsafe_b64decode(data["raw"] + "=" * (-len(data["raw"]) % 4))
        return parse(raw, data["id"], data["threadId"], data.get("internalDate"))

    async def poll_inbound(self, cursor: str | None) -> tuple[list[FetchedEmail], str | None]:
        """cursor: the internalDate (ms) of the newest inbound message seen."""
        since_ms = int(cursor) if cursor else int(self.clock.now().timestamp() * 1000) - 3_600_000
        refs: list[dict[str, Any]] = []
        page = None
        for _ in range(20):  # up to 1,000 messages per poll; older pages are not skipped
            params: dict[str, Any] = {"q": f"in:inbox -from:me after:{since_ms // 1000 - 1}", "maxResults": 50}
            if page:
                params["pageToken"] = page
            data, _ = await self._call("GET", "/messages", params=params)
            refs += data.get("messages") or []
            page = data.get("nextPageToken")
            if not page:
                break
        out: list[FetchedEmail] = []
        newest = since_ms
        for ref in refs:
            got = await self.fetch(ref["id"])
            ms = int(got.received_at or 0)
            if ms <= since_ms or got.from_email == self.address:
                continue
            out.append(got)
            newest = max(newest, ms)
        out.sort(key=lambda g: int(g.received_at or 0))
        return out, str(newest)

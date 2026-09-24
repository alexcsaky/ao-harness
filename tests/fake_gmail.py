"""An offline stand-in for the Gmail API v1 and Google's token endpoint (only what the provider uses)."""

from __future__ import annotations

import base64
import json
from email import policy
from email.parser import BytesParser
from email.utils import make_msgid, parseaddr
from datetime import datetime, timezone
from urllib.parse import parse_qs

import httpx2

API_HOST = "gmail.test"
TOKEN_HOST = "oauth.test"


class FakeGmail:
    def __init__(self, address: str = "operon@workspace.example"):
        self.address = address
        self.messages: dict[str, dict] = {}  # id -> {raw, threadId, internalDate, sent}
        self.requests: list[tuple[str, str, bytes]] = []
        self.tokens_issued = 0
        self.expire_next_token = False
        self._n, self._ms = 0, int(datetime(2026, 9, 23, 17, tzinfo=timezone.utc).timestamp() * 1000)

    def _add(self, raw: bytes, thread: str | None, sent: bool) -> dict:
        self._n += 1
        self._ms += 30_000
        mid = f"g{self._n}"
        m = {"id": mid, "threadId": thread or f"gt{self._n}", "raw": raw, "internalDate": str(self._ms), "sent": sent}
        self.messages[mid] = m
        return m

    def header(self, m: dict, name: str) -> str | None:
        v = BytesParser(policy=policy.default).parsebytes(m["raw"]).get(name)
        return str(v) if v else None

    def deliver_inbound(self, *, frm: str, subject: str, text: str, reply_to: str | None = None) -> dict:
        parent = self.messages.get(reply_to) if reply_to else None
        lines = [f"From: {frm}", f"To: {self.address}", f"Subject: {subject}", f"Message-ID: {make_msgid('dana')}"]
        if parent:
            lines += [f"In-Reply-To: {self.header(parent, 'Message-ID')}",
                      f"References: {self.header(parent, 'Message-ID')}"]
        raw = ("\r\n".join(lines) + "\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n" + text).encode()
        return self._add(raw, parent["threadId"] if parent else None, sent=False)

    def sent(self) -> list[dict]:
        return [m for m in self.messages.values() if m["sent"]]

    def handle(self, req: httpx2.Request) -> httpx2.Response:
        self.requests.append((req.method, str(req.url), req.content))
        if req.url.host == TOKEN_HOST:
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            if form.get("refresh_token") != "test-refresh":
                return httpx2.Response(400, json={"error": "invalid_grant"})
            self.tokens_issued += 1
            return httpx2.Response(200, json={"access_token": f"tok{self.tokens_issued}", "expires_in": 3599})
        if self.expire_next_token:
            self.expire_next_token = False
            return httpx2.Response(401, json={"error": {"code": 401}})
        if not (req.headers.get("authorization") or "").startswith("Bearer tok"):
            return httpx2.Response(401)
        path = req.url.path.removeprefix("/gmail/v1/users/me")
        if req.method == "POST" and path == "/messages/send":
            body = json.loads(req.content)
            raw = base64.urlsafe_b64decode(body["raw"] + "=" * (-len(body["raw"]) % 4))
            m = self._add(raw, body.get("threadId"), sent=True)
            return httpx2.Response(200, json={"id": m["id"], "threadId": m["threadId"], "labelIds": ["SENT"]})
        if req.method == "GET" and path == "/messages":
            q = dict(req.url.params).get("q", "")
            items = list(self.messages.values())
            if q.startswith("rfc822msgid:"):
                want = q.split(":", 1)[1]
                items = [m for m in items if self.header(m, "Message-ID") == want]
            elif "in:inbox" in q:
                after = int(q.rsplit("after:", 1)[1]) * 1000
                items = [m for m in items if not m["sent"] and int(m["internalDate"]) > after
                         and parseaddr(self.header(m, "From") or "")[1] != self.address]
            return httpx2.Response(200, json={"messages": [{"id": m["id"], "threadId": m["threadId"]} for m in items]}
                                   if items else {"resultSizeEstimate": 0})
        if req.method == "GET" and path.startswith("/messages/"):
            m = self.messages.get(path.rsplit("/", 1)[1])
            if m is None:
                return httpx2.Response(404)
            return httpx2.Response(200, json={"id": m["id"], "threadId": m["threadId"], "internalDate": m["internalDate"],
                                              "raw": base64.urlsafe_b64encode(m["raw"]).decode().rstrip("=")})
        return httpx2.Response(404)

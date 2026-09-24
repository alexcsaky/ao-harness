"""An offline stand-in for AgentMail's v0 REST API, built from its docs (24 Sep 2026).

Stateful: it keeps sent and received messages, honours Idempotency-Key, sets threading headers on replies,
appends the free plan's "Sent via AgentMail" line, and serves raw RFC 822 bytes from a separate "CDN" host.
It records every request so tests can check what the harness sent (and that the API key never reaches the CDN).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import httpx2

API_HOST = "api.agentmail.test"
CDN_HOST = "cdn.agentmail.test"
FREE_PLAN_LINE = "Sent via AgentMail"


class FakeAgentMail:
    def __init__(self, inbox: str = "operon@agentmail.to", *, free_plan: bool = True):
        self.inbox, self.free_plan = inbox, free_plan
        self.messages: dict[str, dict] = {}  # message_id -> message
        self.order: list[str] = []
        self.idem: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict, bytes]] = []  # (method, url, headers, body)
        self.fail_next_send: int | None = None  # status code to return once
        self._n = 0
        self._t = datetime(2026, 9, 23, 17, 0, tzinfo=timezone.utc)

    # -- helpers for tests --------------------------------------------------------------

    def _next(self) -> int:
        self._n += 1
        self._t += timedelta(seconds=30)
        return self._n

    def _store(self, *, frm: str, to: list[str], subject: str, text: str, thread: str | None,
               in_reply_to: str | None, references: list[str], headers: dict, attachments: list | None = None) -> dict:
        n = self._next()
        mid, mid_header = f"am-{n}", f"<am-{n}@agentmail.to>"
        m = {"inbox_id": self.inbox, "thread_id": thread or f"am-thread-{n}", "message_id": mid, "labels": [],
             "timestamp": self._t.isoformat().replace("+00:00", "Z"), "from": frm, "to": to, "subject": subject,
             "text": text, "preview": text[:80], "in_reply_to": in_reply_to, "references": references,
             "headers": {"Message-ID": mid_header, **headers}, "size": len(text),
             "attachments": [{"attachment_id": f"att-{n}-{i}", "filename": a["filename"],
                              "content_type": a["content_type"], "size": len(a["content"])}
                             for i, a in enumerate(attachments or [])]}
        self.messages[mid] = m
        self.order.append(mid)
        return m

    def deliver_inbound(self, *, frm: str, subject: str, text: str, reply_to: str | None = None) -> dict:
        """A person emails the inbox; reply_to is the provider id of the message they answer."""
        parent = self.messages.get(reply_to) if reply_to else None
        refs = (parent["references"] + [parent["headers"]["Message-ID"]]) if parent else []
        return self._store(frm=frm, to=[self.inbox], subject=subject, text=text,
                           thread=parent["thread_id"] if parent else None,
                           in_reply_to=parent["headers"]["Message-ID"] if parent else None, references=refs,
                           headers={})

    def sent(self) -> list[dict]:
        return [self.messages[m] for m in self.order if self.messages[m]["from"] == self.inbox]

    def raw(self, m: dict) -> bytes:
        lines = [f"Message-ID: {m['headers']['Message-ID']}", f"From: {m['from']}", f"To: {', '.join(m['to'])}",
                 f"Subject: {m['subject']}"]
        if m["in_reply_to"]:
            lines += [f"In-Reply-To: {m['in_reply_to']}", f"References: {' '.join(m['references'])}"]
        return ("\r\n".join(lines) + "\r\n\r\n" + m["text"].replace("\n", "\r\n")).encode()

    # -- the HTTP side ------------------------------------------------------------------------

    def handle(self, req: httpx2.Request) -> httpx2.Response:
        self.requests.append((req.method, str(req.url), dict(req.headers), req.content))
        if req.url.host == CDN_HOST:
            m = self.messages.get(req.url.path.rsplit("/", 1)[-1])
            return httpx2.Response(200, content=self.raw(m)) if m else httpx2.Response(404)
        if req.headers.get("authorization") != "Bearer test-agentmail-key":
            return httpx2.Response(401, json={"name": "Unauthorized"})
        parts = [unquote(p) for p in req.url.path.split("/") if p]  # v0 inboxes <inbox> messages [...]
        if parts[:3] != ["v0", "inboxes", self.inbox] or len(parts) < 4 or parts[3] != "messages":
            return httpx2.Response(404, json={"name": "NotFound"})
        rest = parts[4:]
        if req.method == "POST":
            key = req.headers.get("idempotency-key")
            if key is not None and not re.fullmatch(r"[A-Za-z0-9._~-]+", key):  # the real API's rule (seen live)
                return httpx2.Response(400, json={"name": "ValidationError", "message": "Idempotency-Key must contain "
                                                  "only the following characters: A-Z a-z 0-9 - . _ ~"})
            if key and key in self.idem:
                return httpx2.Response(200, json=self.idem[key])
            if self.fail_next_send:
                code, self.fail_next_send = self.fail_next_send, None
                return httpx2.Response(code, json={"name": "Error", "message": "rejected"})
            body = json.loads(req.content)
            text = body["text"] + (f"\n\n{FREE_PLAN_LINE}" if self.free_plan else "")
            if rest == ["send"]:
                m = self._store(frm=self.inbox, to=body["to"], subject=body["subject"], text=text, thread=None,
                                in_reply_to=None, references=[], headers=body.get("headers", {}),
                                attachments=body.get("attachments"))
            elif len(rest) == 2 and rest[1] == "reply" and rest[0] in self.messages:
                parent = self.messages[rest[0]]
                m = self._store(frm=self.inbox, to=body.get("to") or [parent["from"]],
                                subject="Re: " + parent["subject"].removeprefix("Re: "), text=text,
                                thread=parent["thread_id"], in_reply_to=parent["headers"]["Message-ID"],
                                references=parent["references"] + [parent["headers"]["Message-ID"]],
                                headers=body.get("headers", {}))
            else:
                return httpx2.Response(404, json={"name": "NotFound"})
            out = {"message_id": m["message_id"], "thread_id": m["thread_id"]}
            if key:
                self.idem[key] = out
            return httpx2.Response(200, json=out)
        if not rest:  # list
            q = dict(req.url.params)
            items = [self.messages[i] for i in self.order]
            if "after" in q:
                items = [m for m in items if m["timestamp"] > q["after"]]
            if "to" in q:
                items = [m for m in items if q["to"] in m["to"]]
            return httpx2.Response(200, json={"count": len(items), "limit": 50, "next_page_token": None,
                                              "messages": [{k: v for k, v in m.items() if k != "text"} for m in items]})
        m = self.messages.get(rest[0])
        if m is None:
            return httpx2.Response(404, json={"name": "NotFound"})
        if len(rest) == 2 and rest[1] == "raw":
            return httpx2.Response(200, json={"message_id": m["message_id"], "size": len(self.raw(m)),
                                              "download_url": f"https://{CDN_HOST}/raw/{m['message_id']}",
                                              "expires_at": "2026-09-30T00:00:00Z"})
        return httpx2.Response(200, json=m)

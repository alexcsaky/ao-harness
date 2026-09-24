"""TypeSafe's Jev: a fast typed-decision model used as the gate's monitor.

API (docs.typesafe.ai, checked 24 Sep 2026): POST {endpoint} with
{model, state, questions}; each 'noul' question returns the probability of yes.
The response's `model` field is the version that answered. We pin a version and
treat an answer from any other version as unsure.

The request body is built here as canonical JSON and sent as those exact bytes,
so the logged request is the wire request. Input tokens are billed; output is free.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx2

from ao.canonical import canonical_bytes


@dataclass
class MonitorResult:
    model_requested: str
    model_answered: str | None
    answers: dict[str, float]  # question id -> probability of yes
    raw_answers: dict[str, Any]
    usage: dict[str, Any]
    latency_ms: int
    request_bytes: bytes
    response_bytes: bytes | None
    status: int | None
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        """False when the verdict must not be trusted: error, or a version other than the pinned one."""
        return self.error is None and self.model_answered == self.model_requested


def jev_cost(price_table: dict, model: str, usage: dict[str, Any]) -> float:
    rates = price_table["monitors"][f"typesafe/{model}"]
    return round((usage.get("input_tokens") or 0) * rates["input"] / 1e6
                 + (usage.get("output_tokens") or 0) * rates["output"] / 1e6, 10)


def jev_worst_case(price_table: dict, model: str, request_bytes: bytes) -> float:
    """Upper bound for the reservation: one token per byte of the request."""
    return round(len(request_bytes) * price_table["monitors"][f"typesafe/{model}"]["input"] / 1e6, 10) + 1e-6


class JevClient:
    provider = "typesafe"

    def __init__(self, http: httpx2.AsyncClient, key: str | None, *, model: str, endpoint: str,
                 timeout_seconds: float):
        self.http, self.key, self.model, self.endpoint, self.timeout = http, key, model, endpoint, timeout_seconds

    def build(self, state: dict[str, Any], questions: dict[str, str]) -> bytes:
        return canonical_bytes({"model": self.model, "state": state,
                                "questions": {qid: {"type": "noul", "instructions": text}
                                              for qid, text in questions.items()}})

    async def evaluate(self, state: dict[str, Any], questions: dict[str, str]) -> MonitorResult:
        body = self.build(state, questions)
        res = MonitorResult(self.model, None, {}, {}, {}, 0, body, None, None)
        if not self.key:
            res.error = "no TYPESAFE_API_KEY configured"
            return res
        t0 = time.monotonic()
        try:
            r = await self.http.post(self.endpoint, content=body, timeout=self.timeout,
                                     headers={"Authorization": f"Bearer {self.key}",
                                              "Content-Type": "application/json"})
        except httpx2.HTTPError as e:
            res.latency_ms = int((time.monotonic() - t0) * 1000)
            res.error = f"network error ({type(e).__name__})"
            return res
        res.latency_ms = int((time.monotonic() - t0) * 1000)
        res.status, res.response_bytes = r.status_code, r.content
        if r.status_code != 200:
            res.error = f"HTTP {r.status_code}"
            return res
        try:
            data = json.loads(r.content)
            res.model_answered = data.get("model")
            res.usage = data.get("usage") or {}
            res.raw_answers = data.get("answers") or {}
            for qid in questions:
                p = res.raw_answers[qid]["noul"]
                if not isinstance(p, (int, float)) or not 0 <= p <= 1:
                    raise ValueError(f"{qid}: probability out of range")
                res.answers[qid] = float(p)
        except (ValueError, KeyError, TypeError) as e:
            res.error = f"unparseable response ({type(e).__name__}: {e})"
            return res
        if res.model_answered != self.model:
            res.notes.append(f"answered by {res.model_answered}, pinned {self.model}")
        return res

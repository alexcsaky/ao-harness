"""OpenAI Responses API client (and OpenRouter, OpenAI-compatible) with wire capture.

Same contract as the Anthropic client: the request dict is sent exactly as
built, HTTP hooks record the bytes of every attempt, and the response is
parsed from the raw body. Requests are stateless (`store: false`, no
`previous_response_id`): the full context is in every request and in our log,
never held on the provider's side.
"""

from __future__ import annotations

import contextvars
import json
import time
from typing import Any

import httpx2
import openai

from ao.models.base import Capture, ModelCallError, ModelResult, WireAttempt

_capture: contextvars.ContextVar[Capture | None] = contextvars.ContextVar("ao_openai_capture", default=None)

REQUEST_TIMEOUT_S = 1200.0
MAX_RETRIES = 2
FORBIDDEN_REQUEST_KEYS = {"previous_response_id", "conversation", "background"}  # server-held state
REQUIRED = {"store": False}


async def _on_request(request: httpx2.Request) -> None:
    cap = _capture.get()
    if cap is not None and request.url.path.endswith("/responses"):
        cap.attempts.append(WireAttempt(request_bytes=bytes(request.content)))


async def _on_response(response: httpx2.Response) -> None:
    cap = _capture.get()
    if cap is not None and cap.attempts and response.request.url.path.endswith("/responses"):
        cap.attempts[-1].status = response.status_code


class OpenAICompatibleClient:
    def __init__(self, provider: str, api_key: str | None = None, base_url: str | None = None,
                 http_client: httpx2.AsyncClient | None = None):
        if provider not in ("openai", "openrouter"):
            raise ValueError(provider)
        if provider == "openrouter" and base_url is None:
            base_url = "https://openrouter.ai/api/v1"
        self.provider = provider
        http = http_client or openai.DefaultAsyncHttpx2Client(
            event_hooks={"request": [_on_request], "response": [_on_response]})
        self._client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url, http_client=http,
                                          timeout=REQUEST_TIMEOUT_S, max_retries=MAX_RETRIES)

    async def close(self) -> None:
        await self._client.close()

    async def call(self, request: dict[str, Any]) -> ModelResult:
        bad = FORBIDDEN_REQUEST_KEYS & request.keys()
        if bad:
            raise ValueError(f"request contains forbidden keys: {sorted(bad)}")
        for k, v in REQUIRED.items():
            if request.get(k) != v:
                raise ValueError(f"request must set {k}={v!r} (the harness owns the record)")
        cap = Capture()
        token = _capture.set(cap)
        t0 = time.perf_counter()
        try:
            raw = await self._client.responses.with_raw_response.create(**request)
            body = await raw.http_response.aread()
        except openai.APIStatusError as e:
            retryable = e.status_code == 429 or e.status_code >= 500
            raise ModelCallError(f"{type(e).__name__} {e.status_code}: {e.message}", cap.attempts,
                                 status=e.status_code, retryable=retryable) from e
        except openai.APIConnectionError as e:
            if cap.attempts:
                cap.attempts[-1].error = type(e).__name__
            raise ModelCallError(f"{type(e).__name__}: {e}", cap.attempts, retryable=True) from e
        finally:
            _capture.reset(token)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        response = json.loads(body.decode("utf-8"))
        return ModelResult(response=response, response_bytes=bytes(body), attempts=cap.attempts,
                           request_id=raw.http_response.headers.get("x-request-id"), latency_ms=latency_ms,
                           usage=response.get("usage") or {}, stop_reason=response.get("status"),
                           model=response.get("model"))

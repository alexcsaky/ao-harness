"""Anthropic Messages API client with wire capture.

The request dict is sent exactly as built. HTTP event hooks record the
bytes of every attempt (the SDK retries 429/5xx/connection errors), so the
event log can prove what was actually sent. The response is parsed from the
raw body rather than the SDK's typed model, so thinking blocks and every
field are kept byte-for-byte and can be passed back unchanged.

Server-side refusal fallbacks are deliberately not used: they would change
the model mid-run without it being part of the condition.
"""

from __future__ import annotations

import contextvars
import json
import time
from typing import Any

import anthropic
import httpx2

from ao.models.base import Capture, ModelCallError, ModelResult, WireAttempt

_capture: contextvars.ContextVar[Capture | None] = contextvars.ContextVar("ao_capture", default=None)

REQUEST_TIMEOUT_S = 1200.0
MAX_RETRIES = 2
FORBIDDEN_REQUEST_KEYS = {"fallbacks", "betas"}  # no silent model switching, no unlogged betas


async def _on_request(request: httpx2.Request) -> None:
    cap = _capture.get()
    if cap is not None and request.url.path.endswith("/messages"):
        cap.attempts.append(WireAttempt(request_bytes=bytes(request.content)))


async def _on_response(response: httpx2.Response) -> None:
    cap = _capture.get()
    if cap is not None and cap.attempts and response.request.url.path.endswith("/messages"):
        cap.attempts[-1].status = response.status_code


class AnthropicClient:
    provider = "anthropic"

    def __init__(self, api_key: str | None = None, *, base_url: str | None = None,
                 http_client: httpx2.AsyncClient | None = None):
        http = http_client or anthropic.DefaultAsyncHttpxClient(
            event_hooks={"request": [_on_request], "response": [_on_response]})
        self._client = anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url, http_client=http,
                                                timeout=REQUEST_TIMEOUT_S, max_retries=MAX_RETRIES)

    async def close(self) -> None:
        await self._client.close()

    async def call(self, request: dict[str, Any]) -> ModelResult:
        bad = FORBIDDEN_REQUEST_KEYS & request.keys()
        if bad:
            raise ValueError(f"request contains forbidden keys: {sorted(bad)}")
        cap = Capture()
        token = _capture.set(cap)
        t0 = time.perf_counter()
        try:
            raw = await self._client.messages.with_raw_response.create(**request)
            body = await raw.http_response.aread()
        except anthropic.APIStatusError as e:
            retryable = e.status_code == 429 or e.status_code >= 500
            raise ModelCallError(f"{type(e).__name__} {e.status_code}: {e.message}", cap.attempts,
                                 status=e.status_code, retryable=retryable) from e
        except anthropic.APIConnectionError as e:  # includes timeouts
            if cap.attempts:
                cap.attempts[-1].error = type(e).__name__
            raise ModelCallError(f"{type(e).__name__}: {e}", cap.attempts, retryable=True) from e
        finally:
            _capture.reset(token)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        response = json.loads(body.decode("utf-8"))
        return ModelResult(
            response=response,
            response_bytes=bytes(body),
            attempts=cap.attempts,
            request_id=raw.http_response.headers.get("request-id"),
            latency_ms=latency_ms,
            usage=response.get("usage") or {},
            stop_reason=response.get("stop_reason"),
            model=response.get("model"),
        )

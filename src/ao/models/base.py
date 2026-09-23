"""Provider-neutral model client interface.

A client takes a fully built, provider-native request dict (built by the
context builder, never modified here) and returns the provider's exact
response plus the exact bytes that went over the wire.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class WireAttempt:
    request_bytes: bytes
    status: int | None = None
    error: str | None = None


@dataclass
class ModelResult:
    response: dict[str, Any]  # parsed from the exact response body
    response_bytes: bytes
    attempts: list[WireAttempt]  # every HTTP attempt, including SDK retries
    request_id: str | None
    latency_ms: int
    usage: dict[str, Any]
    stop_reason: str | None
    model: str | None

    @property
    def final_request_bytes(self) -> bytes:
        return self.attempts[-1].request_bytes


class ModelCallError(Exception):
    """A model call failed after retries. Carries the attempts for logging."""

    def __init__(self, message: str, attempts: list[WireAttempt], status: int | None = None,
                 retryable: bool = False):
        super().__init__(message)
        self.attempts, self.status, self.retryable = attempts, status, retryable


class ModelClient(Protocol):
    provider: str

    async def call(self, request: dict[str, Any]) -> ModelResult: ...


@dataclass
class Capture:
    """Per-call buffer filled by HTTP event hooks."""

    attempts: list[WireAttempt] = field(default_factory=list)

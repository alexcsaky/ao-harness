"""mitmproxy addon: the only way out of the run's containers (M3). Loaded by mitmdump inside the proxy
container (`mitmdump -s /ao/proxy_addon.py`); it imports nothing from the harness.

For every request it appends one JSON line to /egress/egress.jsonl: who made it (the job or browser id,
taken from the proxy credentials each container is given), method, host, path, sizes, body hash, status.
Authorization headers are never logged. Only a Codex container, which presents the run's secret as its proxy
password, gets the real OpenAI key injected (AO_OPENAI_KEY, held by the proxy only). A job container never
has the secret, so a command an agent runs cannot borrow the key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

LOG = os.environ.get("AO_EGRESS_LOG", "/egress/egress.jsonl")
KEY_HOSTS = {"api.openai.com"}


def caller_of(proxy_authorization: str | None) -> tuple[str, str]:
    """Containers use http://<caller>:<password>@proxy:8080, so both arrive as Basic auth."""
    if not proxy_authorization or not proxy_authorization.lower().startswith("basic "):
        return "unknown", ""
    try:
        user, _, password = base64.b64decode(proxy_authorization.split(" ", 1)[1]).decode().partition(":")
        return user or "unknown", password
    except (ValueError, UnicodeDecodeError):
        return "unknown", ""


def decide(caller: str, password: str, host: str) -> dict[str, str]:
    """Headers to set on the way out. Pure, so it is tested without mitmproxy."""
    key, secret = os.environ.get("AO_OPENAI_KEY"), os.environ.get("AO_KEY_SECRET")
    if host in KEY_HOSTS and caller.startswith("codex-") and key and secret and hmac.compare_digest(password, secret):
        return {"Authorization": f"Bearer {key}"}
    return {}


def record(entry: dict) -> None:
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


class EgressLog:
    def requestheaders(self, flow) -> None:  # noqa: ANN001 (mitmproxy flow)
        caller, password = caller_of(flow.request.headers.get("Proxy-Authorization"))
        flow.metadata["ao_caller"] = caller
        for k, v in decide(caller, password, flow.request.pretty_host).items():
            flow.request.headers[k] = v
            flow.metadata["ao_key_injected"] = True

    def response(self, flow) -> None:  # noqa: ANN001
        self._log(flow, flow.response.status_code if flow.response else None)

    def error(self, flow) -> None:  # noqa: ANN001
        self._log(flow, None, str(flow.error) if flow.error else "error")

    def _log(self, flow, status, error=None) -> None:  # noqa: ANN001
        req = flow.request
        body = req.raw_content or b""
        record({"t": time.time(), "caller": flow.metadata.get("ao_caller", "unknown"), "method": req.method,
                "scheme": req.scheme, "host": req.pretty_host, "path": req.path.split("?", 1)[0],
                "has_query": "?" in req.path, "request_bytes": len(body),
                "request_sha256": hashlib.sha256(body).hexdigest() if body else None,
                "response_bytes": len(flow.response.raw_content or b"") if flow.response else 0,
                "status": status, "error": error, "key_injected": bool(flow.metadata.get("ao_key_injected"))})


addons = [EgressLog()]

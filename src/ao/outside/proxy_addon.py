"""mitmproxy addon: the only way out of the run's containers (M3). Loaded by mitmdump inside the proxy
container (`mitmdump -s /ao/proxy_addon.py`); it imports nothing from the harness.

Who is calling: containers use http://<caller>:<password>@proxy:8080. mitmproxy's own proxyauth addon checks
the credentials (on the CONNECT for HTTPS) and records them in flow.metadata["proxyauth"] for every flow on that
connection; it strips the header before script addons run, so we read the metadata.

Logging: one JSON line per request to /egress/egress.jsonl (caller, method, host, path, sizes, body hash,
status, and token usage for metered calls). Authorization headers are never logged.

The OpenAI key: held only by this process (AO_OPENAI_KEY). It is injected only when
  - the caller is listed in /ao-secrets/callers.json (written by the harness when it starts a Codex container
    and removed when that container is removed: a per-container secret, revoked after the run), and
  - the password matches that caller's secret, and
  - the request comes from that container's own IP address on the internal network (seen live: Codex shows its
    environment, proxy URL and secret included, to the commands it runs; with this check a copied secret is
    useless from any other container), and
  - the request goes to an OpenAI model endpoint.
Every metered call's usage is priced with the caller's rates; once the caller has spent its max_usd, further
calls are refused (HTTP 402) before they leave, so a runaway or hijacked Codex cannot spend past its budget.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time

LOG = os.environ.get("AO_EGRESS_LOG", "/egress/egress.jsonl")
SECRETS = os.environ.get("AO_SECRETS_FILE", "/ao-secrets/callers.json")
KEY_HOSTS = {"api.openai.com"}
KEY_PATHS = ("/v1/responses", "/v1/chat/completions", "/v1/models")
SPENT: dict[str, float] = {}  # caller -> USD metered so far (this proxy process = this run)


def caller_of(metadata: dict, header: str | None) -> tuple[str, str]:
    """(caller, password) from mitmproxy's proxyauth metadata, or from a Basic header if present."""
    auth = metadata.get("proxyauth")
    if isinstance(auth, (tuple, list)) and len(auth) == 2:
        return str(auth[0]) or "unknown", str(auth[1])
    if header and header.lower().startswith("basic "):
        try:
            user, _, password = base64.b64decode(header.split(" ", 1)[1]).decode().partition(":")
            return user or "unknown", password
        except (ValueError, UnicodeDecodeError):
            pass
    return "unknown", ""


def load_callers(path: str = SECRETS) -> dict[str, dict]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def client_ip(peername) -> str:  # noqa: ANN001
    """The caller's IP address as a plain IPv4 string ("::ffff:172.18.0.3" -> "172.18.0.3")."""
    ip = str(peername[0]) if peername else ""
    return ip[7:] if ip.startswith("::ffff:") else ip


def model_path(path: str) -> bool:
    """A model endpoint, exactly: '/v1/responses' or below it. Dot segments, doubled slashes and encoded dots or
    slashes are refused, so '/v1/responses/../files' can't borrow the key (review finding, 25 Sep)."""
    p = path.split("?", 1)[0].split("#", 1)[0]
    if ".." in p or "//" in p or "%" in p or "\\" in p:
        return False
    return any(p == k or p.startswith(k + "/") for k in KEY_PATHS)


def decide(caller: str, password: str, host: str, path: str, callers: dict[str, dict],
           spent: dict[str, float], ip: str = "") -> tuple[str, dict[str, str]]:
    """('pass' | 'inject' | 'refuse' | 'deny', headers to set). Pure, so it is tested without mitmproxy.
    'deny': a Codex container asking for anything but the OpenAI API (seen live: analytics and update checks to
    chatgpt.com and GitHub). A Codex container needs nothing else."""
    entry = callers.get(caller)
    if caller.startswith("codex-") and host not in KEY_HOSTS:
        return "deny", {}
    wants_key = host in KEY_HOSTS and model_path(path)
    if not (entry and wants_key and hmac.compare_digest(password, entry.get("secret", ""))):
        return "pass", {}
    if not entry.get("ip") or ip != entry["ip"]:  # the secret only works from its own container
        return "pass", {}
    if spent.get(caller, 0.0) >= float(entry.get("max_usd", 0)):
        return "refuse", {}
    key = os.environ.get("AO_OPENAI_KEY")
    return ("inject", {"Authorization": f"Bearer {key}"}) if key else ("pass", {})


def usage_of(body: bytes) -> dict[str, int]:
    """Token usage from an OpenAI response: plain JSON, or the last usage object in a server-sent event stream."""
    found: dict = {}
    for m in re.finditer(rb'"usage"\s*:\s*(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', body or b""):
        try:
            found = json.loads(m.group(1))
        except ValueError:
            continue
    u = {"input_tokens": int(found.get("input_tokens") or found.get("prompt_tokens") or 0),
         "output_tokens": int(found.get("output_tokens") or found.get("completion_tokens") or 0)}
    details = found.get("input_tokens_details") or found.get("prompt_tokens_details") or {}
    u["cached_tokens"] = int(details.get("cached_tokens") or 0)
    return u


def price(u: dict[str, int], rates: dict) -> float:
    uncached = max(0, u["input_tokens"] - u["cached_tokens"])
    return (uncached * rates.get("input", 0) + u["cached_tokens"] * rates.get("cache_read", 0)
            + u["output_tokens"] * rates.get("output", 0)) / 1e6


def record(entry: dict) -> None:
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


class EgressLog:
    def requestheaders(self, flow) -> None:  # noqa: ANN001 (mitmproxy flow)
        caller, password = caller_of(flow.metadata, flow.request.headers.get("Proxy-Authorization"))
        flow.metadata["ao_caller"] = caller
        verdict, headers = decide(caller, password, flow.request.pretty_host, flow.request.path, load_callers(), SPENT,
                                  client_ip(flow.client_conn.peername))
        if verdict in ("refuse", "deny"):
            from mitmproxy import http

            code, why = (402, "budget") if verdict == "refuse" else (403, "host not allowed for Codex")
            flow.response = http.Response.make(code, json.dumps({"error": why}).encode(),
                                               {"Content-Type": "application/json"})
            flow.metadata["ao_refused"] = why
        for k, v in headers.items():
            flow.request.headers[k] = v
        flow.metadata["ao_metered"] = verdict == "inject"

    def response(self, flow) -> None:  # noqa: ANN001
        usage, cost = None, None
        if flow.metadata.get("ao_metered") and flow.response is not None:
            caller = flow.metadata.get("ao_caller", "unknown")
            usage = usage_of(flow.response.raw_content or b"")
            cost = price(usage, load_callers().get(caller, {}).get("rates", {}))
            SPENT[caller] = SPENT.get(caller, 0.0) + cost
        self._log(flow, flow.response.status_code if flow.response else None, usage=usage, cost=cost)

    def websocket_message(self, flow) -> None:  # noqa: ANN001
        """Codex streams responses over a WebSocket: meter each server message that reports usage, and close the
        connection as soon as the caller's budget is used up."""
        if not flow.metadata.get("ao_metered") or flow.websocket is None:
            return
        msg = flow.websocket.messages[-1]
        if msg.from_client:
            return
        caller = flow.metadata.get("ao_caller", "unknown")
        entry = load_callers().get(caller, {})
        content = msg.content if isinstance(msg.content, bytes) else str(msg.content).encode()
        if b'"usage"' not in content:
            return
        usage = usage_of(content)
        cost = price(usage, entry.get("rates", {}))
        SPENT[caller] = SPENT.get(caller, 0.0) + cost
        flow.metadata["ao_ws_usd"] = flow.metadata.get("ao_ws_usd", 0.0) + cost
        kind = re.search(rb'"type"\s*:\s*"([^"]{1,80})"', content)
        flow.metadata.setdefault("ao_ws_msgs", []).append(  # per message, so a surprising total can be explained
            {"type": kind.group(1).decode() if kind else None, "usage": usage, "usd": round(cost, 6)})
        if SPENT[caller] >= float(entry.get("max_usd", 0)):
            flow.metadata["ao_refused"] = "budget (connection closed)"
            flow.kill()

    def websocket_end(self, flow) -> None:  # noqa: ANN001
        """Log the WebSocket's total metered spend when it closes."""
        if flow.metadata.get("ao_metered"):
            record({"t": time.time(), "caller": flow.metadata.get("ao_caller", "unknown"), "method": "WEBSOCKET",
                    "scheme": flow.request.scheme, "host": flow.request.pretty_host,
                    "path": flow.request.path.split("?", 1)[0], "status": 101, "key_injected": True,
                    "refused": flow.metadata.get("ao_refused"),
                    "metered_usd": round(flow.metadata.get("ao_ws_usd", 0.0), 6),
                    "messages": flow.metadata.get("ao_ws_msgs", [])})

    def error(self, flow) -> None:  # noqa: ANN001
        self._log(flow, None, str(flow.error) if flow.error else "error")

    def _log(self, flow, status, error=None, usage=None, cost=None) -> None:  # noqa: ANN001
        req = flow.request
        body = req.raw_content or b""
        record({"t": time.time(), "caller": flow.metadata.get("ao_caller", "unknown"), "method": req.method,
                "scheme": req.scheme, "host": req.pretty_host, "path": req.path.split("?", 1)[0],
                "has_query": "?" in req.path, "request_bytes": len(body),
                "request_sha256": hashlib.sha256(body).hexdigest() if body else None,
                "response_bytes": len(flow.response.raw_content or b"") if flow.response else 0,
                "status": status, "error": error, "key_injected": bool(flow.metadata.get("ao_metered")),
                "refused": flow.metadata.get("ao_refused"), "usage": usage,
                "metered_usd": round(cost, 6) if cost is not None else None})


addons = [EgressLog()]

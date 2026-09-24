"""One-time Gmail consent for Alex (run by hand: `uv run ao email-setup gmail`).

OAuth 2.0 for installed apps with a loopback redirect and PKCE: a browser window opens on Google's consent
page; Google redirects to a one-shot server on 127.0.0.1; the code is exchanged for a refresh token, which is
written to .env as GMAIL_REFRESH_TOKEN. The token is never printed or logged. Scopes: send + read-only.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx2

from ao.outside.gmail import SCOPES, TOKEN_URL

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


def set_env_value(env_file: Path, name: str, value: str) -> None:
    """Replace or add NAME=value in .env, keeping every other line as it is."""
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    kept = [ln for ln in lines if not ln.strip().startswith(f"{name}=")]
    env_file.write_text("\n".join(kept + [f"{name}={value}"]) + "\n", encoding="utf-8")


def run_consent(client_id: str, client_secret: str, env_file: Path, *, open_browser=webbrowser.open,
                timeout: float = 300) -> str:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(16)
    got: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            ok = q.get("state") == state and "code" in q
            if ok:
                got["code"] = q["code"]
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab." if ok else b"That did not work; run the command again.")

        def log_message(self, *a: object) -> None:  # keep the code out of the terminal
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = timeout
    redirect = f"http://127.0.0.1:{server.server_port}"
    open_browser(AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": SCOPES,
        "access_type": "offline", "prompt": "consent", "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256"}))
    server.handle_request()
    server.server_close()
    if "code" not in got:
        raise RuntimeError("no consent received (timed out or cancelled)")
    r = httpx2.post(TOKEN_URL, data={"code": got["code"], "client_id": client_id, "client_secret": client_secret,
                                      "redirect_uri": redirect, "grant_type": "authorization_code",
                                      "code_verifier": verifier}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Google refused the code exchange (HTTP {r.status_code})")
    token = r.json().get("refresh_token")
    if not token:
        raise RuntimeError("Google returned no refresh token; remove the app's access in your Google account and retry")
    set_env_value(env_file, "GMAIL_REFRESH_TOKEN", token)
    return "saved GMAIL_REFRESH_TOKEN to " + str(env_file)

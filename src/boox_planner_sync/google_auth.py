"""`google-auth` CLI: installed-app OAuth flow, no Google SDK.

Takes the OAuth client JSON downloaded from Google Cloud Console
(Desktop app), prints the consent URL (open it on the poller box, or
on your phone with --manual), catches the loopback redirect, exchanges
the code (PKCE) and writes the token JSON google_adapter expects:
{access_token, refresh_token, client_id, client_secret, expiry}.
Scopes: Calendar + Tasks only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from .google_adapter import TOKEN_URL, GoogleError, _urllib_transport

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/tasks",
]
DEFAULT_TOKEN_FILE = "~/.config/boox-planner-sync/google-token.json"


def load_client(path: str | Path) -> dict:
    try:
        data = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError) as exc:
        raise GoogleError(f"cannot read OAuth client JSON: {exc}") from None
    client = data.get("installed") or data.get("web") or data
    if not client.get("client_id") or not client.get("client_secret"):
        raise GoogleError(
            "OAuth client JSON lacks client_id/client_secret; download the "
            "Desktop-app client JSON from Google Cloud Console > Credentials"
        )
    return {"client_id": client["client_id"], "client_secret": client["client_secret"]}


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def build_auth_url(client: dict, redirect_uri: str, state: str, challenge: str) -> str:
    params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",  # refresh_token
        "prompt": "consent",  # force refresh_token on re-auth too
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(params)


def parse_redirect(value: str, state: str) -> str:
    """Accept a full redirect URL or a bare code; return the code."""
    value = value.strip()
    if "://" not in value and "code=" not in value:
        return value  # bare code pasted by hand
    query = urllib.parse.parse_qs(urllib.parse.urlparse(value).query)
    if query.get("error"):
        raise GoogleError(f"Google consent failed: {query['error'][0]}")
    if state and query.get("state", [None])[0] != state:
        raise GoogleError("OAuth state mismatch; restart google-auth")
    code = query.get("code", [None])[0]
    if not code:
        raise GoogleError("no code= in pasted redirect URL")
    return code


def exchange_code(client, code, redirect_uri, verifier, transport=None) -> dict:
    transport = transport or _urllib_transport
    status, body = transport(
        "POST",
        TOKEN_URL,
        {},
        {
            "_form": {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            }
        },
    )
    if status != 200 or not body.get("access_token"):
        detail = body.get("error_description") or body.get("error") or ""
        raise GoogleError(f"Google code exchange failed: HTTP {status} {detail}".strip())
    if not body.get("refresh_token"):
        raise GoogleError(
            "Google returned no refresh_token; revoke prior access at "
            "myaccount.google.com/permissions and re-run google-auth"
        )
    token = {
        "access_token": body["access_token"],
        "refresh_token": body["refresh_token"],
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "expiry": (datetime.now(UTC) + timedelta(seconds=int(body.get("expires_in", 3600))))
        .isoformat()
        .replace("+00:00", "Z"),
        "scope": body.get("scope", " ".join(SCOPES)),
        "token_type": body.get("token_type", "Bearer"),
    }
    return token


def write_token(token: dict, token_file: str | Path) -> Path:
    path = Path(token_file).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token, indent=1))
    path.chmod(0o600)
    return path


def _wait_for_redirect(port: int, state: str, timeout: float = 300) -> str:
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            try:
                result["code"] = parse_redirect(self.path, state)
                msg = b"boox-planner-sync: Google auth done, close this tab."
            except GoogleError as exc:
                result["error"] = str(exc)
                msg = f"boox-planner-sync: {exc}".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(msg)

        def log_message(self, *args):  # keep CLI output clean
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = timeout
    try:
        server.handle_request()
    finally:
        server.server_close()
    if "code" not in result:
        raise GoogleError(result.get("error", "timed out waiting for Google redirect"))
    return result["code"]


def run_google_auth(
    client_json: str,
    token_file: str = DEFAULT_TOKEN_FILE,
    port: int = 8765,
    manual: bool = False,
    transport=None,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
) -> Path:
    client = load_client(client_json)
    redirect_uri = f"http://127.0.0.1:{port}/"
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce()
    url = build_auth_url(client, redirect_uri, state, challenge)
    print_fn("Open this URL and approve Calendar + Tasks access:")
    print_fn(url)
    if manual:
        print_fn(
            "Phone flow: after approving, the browser tries to load "
            f"{redirect_uri} and fails -- copy that full URL from the "
            "address bar and paste it here."
        )
        code = parse_redirect(input_fn("Paste redirect URL (or code): "), state)
    else:
        print_fn(f"Waiting for redirect on {redirect_uri} (Ctrl-C to abort)...")
        code = _wait_for_redirect(port, state)
    token = exchange_code(client, code, redirect_uri, verifier, transport)
    path = write_token(token, token_file)
    print_fn(f"Token written to {path} (chmod 600)")
    print_fn(f"Set in .env: BPS_GOOGLE_TOKEN_FILE={path}")
    print_fn("Verify: boox-planner-sync google-status")
    return path

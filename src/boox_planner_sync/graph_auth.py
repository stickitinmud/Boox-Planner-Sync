"""`graph-auth` CLI: Microsoft device-code OAuth, no Microsoft SDK.

Analogous to google-auth, but Microsoft's device-code flow needs no
redirect/loopback at all: it prints a verification URL + short code,
you approve on any browser/phone, and it polls until consent lands.
Writes the token JSON graph_adapter expects:
{access_token, refresh_token, client_id, tenant, expiry, scope}.

Needs an Azure app registration (public client / "Allow public
client flows" = Yes, delegated Graph permissions Mail.Send,
Calendars.ReadWrite, Tasks.ReadWrite, Notes.Create). Pass its
application (client) ID via --client-id or BPS_GRAPH_CLIENT_ID;
--tenant / BPS_GRAPH_TENANT defaults to "organizations" (work/school
accounts; use your tenant ID/domain if the app is single-tenant).
No client secret: device-code is a public-client flow.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .graph_adapter import GraphError, _urllib_transport

SCOPES = [
    "offline_access",
    "Mail.Send",
    "Calendars.ReadWrite",
    "Tasks.ReadWrite",
    "Notes.Create",
]
DEFAULT_TOKEN_FILE = "~/.config/boox-planner-sync/graph-token.json"
DEFAULT_TENANT = "organizations"
DEVICE_CODE_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"


def _url(template: str, tenant: str) -> str:
    return template.format(tenant=urllib.parse.quote(str(tenant), safe=""))


def request_device_code(client_id: str, tenant: str = DEFAULT_TENANT, transport=None) -> dict:
    transport = transport or _urllib_transport
    status, body = transport(
        "POST",
        _url(DEVICE_CODE_URL, tenant),
        {},
        {"_form": {"client_id": client_id, "scope": " ".join(SCOPES)}},
    )
    if status != 200 or not body.get("device_code"):
        detail = body.get("error_description") or body.get("error") or ""
        raise GraphError(f"Graph device-code request failed: HTTP {status} {detail}".strip())
    return body


def poll_for_token(
    client_id: str,
    tenant: str,
    device: dict,
    transport=None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Poll the token endpoint until consent, denial, or expiry."""
    transport = transport or _urllib_transport
    interval = max(int(device.get("interval") or 5), 1)
    deadline = time.monotonic() + int(device.get("expires_in") or 900)
    while True:
        status, body = transport(
            "POST",
            _url(TOKEN_URL, tenant),
            {},
            {
                "_form": {
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": client_id,
                    "device_code": device["device_code"],
                }
            },
        )
        if status == 200 and body.get("access_token"):
            if not body.get("refresh_token"):
                raise GraphError(
                    "Microsoft returned no refresh_token; ensure offline_access "
                    "is granted and re-run graph-auth"
                )
            return {
                "access_token": body["access_token"],
                "refresh_token": body["refresh_token"],
                "client_id": client_id,
                "tenant": tenant,
                "expiry": (datetime.now(UTC) + timedelta(seconds=int(body.get("expires_in", 3600))))
                .isoformat()
                .replace("+00:00", "Z"),
                "scope": body.get("scope", " ".join(SCOPES)),
                "token_type": body.get("token_type", "Bearer"),
            }
        error = body.get("error") or ""
        if error == "slow_down":
            interval += 5
        elif error != "authorization_pending":
            detail = body.get("error_description") or error
            raise GraphError(f"Graph device-code sign-in failed: {detail}".strip())
        if time.monotonic() + interval > deadline:
            raise GraphError("Graph device code expired before approval; re-run graph-auth")
        sleep_fn(interval)


def write_token(token: dict, token_file: str | Path) -> Path:
    path = Path(token_file).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token, indent=1))
    path.chmod(0o600)
    return path


def run_graph_auth(
    client_id: str | None,
    tenant: str = DEFAULT_TENANT,
    token_file: str = DEFAULT_TOKEN_FILE,
    transport=None,
    sleep_fn: Callable[[float], None] = time.sleep,
    print_fn: Callable[[str], None] = print,
) -> Path:
    if not client_id:
        raise GraphError(
            "no client ID: pass --client-id or set BPS_GRAPH_CLIENT_ID "
            "(Azure app registration, public client flows allowed)"
        )
    device = request_device_code(client_id, tenant, transport)
    print_fn(
        device.get("message")
        or (
            f"Open {device.get('verification_uri')} and enter code "
            f"{device.get('user_code')} to approve Mail/Calendar/Tasks/Notes access."
        )
    )
    print_fn("Waiting for approval (Ctrl-C to abort)...")
    token = poll_for_token(client_id, tenant, device, transport, sleep_fn)
    path = write_token(token, token_file)
    print_fn(f"Token written to {path} (chmod 600)")
    print_fn(f"Set in .env: BPS_GRAPH_TOKEN_FILE={path}")
    print_fn("Verify: boox-planner-sync graph-status")
    return path

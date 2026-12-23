import json
import stat
import urllib.parse

import pytest

from boox_planner_sync.google_adapter import GoogleError
from boox_planner_sync.google_auth import (
    SCOPES,
    build_auth_url,
    exchange_code,
    load_client,
    parse_redirect,
    run_google_auth,
)


def _client_file(tmp_path):
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {"installed": {"client_id": "cid.apps.googleusercontent.com", "client_secret": "sec"}}
        )
    )
    return path


def test_load_client_installed_and_bad(tmp_path):
    assert load_client(_client_file(tmp_path))["client_id"].startswith("cid")
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    with pytest.raises(GoogleError):
        load_client(bad)


def test_auth_url_scopes_offline_pkce():
    url = build_auth_url({"client_id": "cid"}, "http://127.0.0.1:8765/", "st", "chal")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert q["scope"][0].split() == SCOPES
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    assert q["code_challenge_method"] == ["S256"] and q["state"] == ["st"]


def test_parse_redirect_url_bare_and_state_mismatch():
    assert parse_redirect("http://127.0.0.1:8765/?code=abc&state=st", "st") == "abc"
    assert parse_redirect("/?code=abc&state=st", "st") == "abc"
    assert parse_redirect("abc", "st") == "abc"
    with pytest.raises(GoogleError):
        parse_redirect("http://127.0.0.1:8765/?code=abc&state=no", "st")
    with pytest.raises(GoogleError):
        parse_redirect("http://127.0.0.1:8765/?error=access_denied&state=st", "st")


def _fake_transport(captured):
    def transport(method, url, headers, body):
        captured.update(body["_form"])
        return 200, {
            "access_token": "at",
            "refresh_token": "rt",
            "expires_in": 3600,
            "scope": " ".join(SCOPES),
        }

    return transport


def test_exchange_and_manual_run_writes_adapter_token(tmp_path):
    captured, lines = {}, []
    token_file = tmp_path / "sub" / "google-token.json"

    def fake_input(prompt):
        url = next(line for line in lines if line.startswith("https://"))
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        return f"http://127.0.0.1:8765/?code=xyz&state={state}"

    path = run_google_auth(
        str(_client_file(tmp_path)),
        str(token_file),
        manual=True,
        transport=_fake_transport(captured),
        input_fn=fake_input,
        print_fn=lines.append,
    )
    assert captured["grant_type"] == "authorization_code"
    assert captured["code"] == "xyz" and captured["code_verifier"]
    token = json.loads(path.read_text())
    # exact shape google_adapter._access_token consumes
    assert token["access_token"] == "at" and token["refresh_token"] == "rt"
    assert token["client_id"].startswith("cid") and token["client_secret"] == "sec"
    assert token["expiry"].endswith("Z")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert any("BPS_GOOGLE_TOKEN_FILE=" in line for line in lines)


def test_exchange_no_refresh_token_errors():
    def transport(method, url, headers, body):
        return 200, {"access_token": "at"}

    with pytest.raises(GoogleError, match="refresh_token"):
        exchange_code(
            {"client_id": "c", "client_secret": "s"}, "code", "http://127.0.0.1/", "v", transport
        )

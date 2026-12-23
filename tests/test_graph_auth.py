import base64
import json
import stat
from datetime import date

import pytest

from boox_planner_sync.email_delivery import SmtpConfig, deliver_days
from boox_planner_sync.graph_adapter import GraphClient, GraphConfig, GraphError
from boox_planner_sync.graph_auth import SCOPES, poll_for_token, run_graph_auth
from boox_planner_sync.pipeline import DayResult


def _transport(calls, pending=1):
    state = {"polls": 0}

    def transport(method, url, headers, body):
        calls.append((url, body["_form"]))
        if url.endswith("/devicecode"):
            return 200, {
                "device_code": "dc",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://microsoft.com/devicelogin",
                "message": "Open https://microsoft.com/devicelogin code ABCD-EFGH",
                "interval": 1,
                "expires_in": 900,
            }
        state["polls"] += 1
        if state["polls"] <= pending:
            return 400, {"error": "authorization_pending"}
        return 200, {
            "access_token": "at",
            "refresh_token": "rt",
            "expires_in": 3600,
            "scope": " ".join(SCOPES),
        }

    return transport


def test_device_code_run_writes_adapter_token(tmp_path):
    calls, lines, sleeps = [], [], []
    token_file = tmp_path / "sub" / "graph-token.json"
    path = run_graph_auth(
        "client-123",
        tenant="organizations",
        token_file=str(token_file),
        transport=_transport(calls),
        sleep_fn=sleeps.append,
        print_fn=lines.append,
    )
    assert calls[0][1]["scope"].split() == SCOPES
    assert "Mail.Send" in SCOPES and "offline_access" in SCOPES
    assert calls[-1][1]["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
    assert sleeps == [1]
    token = json.loads(path.read_text())
    assert token["access_token"] == "at" and token["refresh_token"] == "rt"
    assert token["client_id"] == "client-123" and token["tenant"] == "organizations"
    assert token["expiry"].endswith("Z")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert any("ABCD-EFGH" in line for line in lines)
    assert any("BPS_GRAPH_TOKEN_FILE=" in line for line in lines)


def test_device_code_denied_and_no_client():
    def transport(method, url, headers, body):
        return 400, {"error": "access_denied", "error_description": "denied"}

    with pytest.raises(GraphError, match="denied"):
        poll_for_token("c", "organizations", {"device_code": "dc"}, transport, lambda s: None)
    with pytest.raises(GraphError, match="client ID"):
        run_graph_auth(None)


def _work_day(tmp_path):
    extract = tmp_path / "2027-01-12.pdf"
    extract.write_bytes(b"%PDF-fake")
    return DayResult(
        date=date(2027, 1, 12),
        pages=[82],
        kinds=["day"],
        extract_path=extract,
        ics_path=None,
        sequence=1,
        routes=["work"],
        work_extract_path=extract,
        work_kinds=["day"],
    )


def test_work_email_via_graph_not_smtp(tmp_path):
    config = SmtpConfig.from_env(
        {
            "BPS_EMAIL_TO_WORK": "me@work.example.com",
            "BPS_GRAPH_TOKEN_FILE": "/tmp/graph-token.json",
        }
    )
    assert config.enabled  # no SMTP host needed for work route
    sent, smtp_calls = [], []
    n = deliver_days(
        config,
        [_work_day(tmp_path)],
        smtp_factory=lambda h, p: smtp_calls.append((h, p)),
        graph_sender=sent.append,
    )
    assert n == 1 and not smtp_calls
    msg = sent[0]
    assert msg["To"] == "me@work.example.com"
    names = [part.get_filename() for part in msg.iter_attachments()]
    assert names == ["2027-01-12.ics", "2027-01-12.pdf"]


def test_graph_client_send_mail_payload(tmp_path):
    token = tmp_path / "graph-token.json"
    token.write_text(json.dumps({"access_token": "at", "expiry": "2999-01-01T00:00:00Z"}))
    captured = {}

    def transport(method, url, headers, body):
        captured.update(method=method, url=url, headers=headers, body=body)
        return 202, {}

    config = SmtpConfig(email_to_work="me@work.example.com", graph_token_file=str(token))
    sent = []
    deliver_days(
        config,
        [_work_day(tmp_path)],
        graph_sender=lambda msg: GraphClient(
            GraphConfig(token_file=str(token)), transport=transport
        ).send_mail(msg),
    )
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/me/sendMail")
    assert captured["headers"]["Authorization"] == "Bearer at"
    message = captured["body"]["message"]
    assert message["toRecipients"] == [{"emailAddress": {"address": "me@work.example.com"}}]
    assert "[boox-planner-sync]" in message["subject"]
    atts = {a["name"]: a for a in message["attachments"]}
    assert base64.b64decode(atts["2027-01-12.pdf"]["contentBytes"]) == b"%PDF-fake"
    assert atts["2027-01-12.ics"]["contentType"] == "text/calendar"
    assert any(h["name"] == "X-Planner-UID" for h in message["internetMessageHeaders"])
    assert not sent

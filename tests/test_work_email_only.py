"""Work-email-only checkbox: BPS_EMAIL_WORK_ONLY routing + GUI persist."""

import json
import threading
import urllib.error
import urllib.request
from datetime import date

from boox_planner_sync.email_delivery import SmtpConfig, build_message, deliver_days
from boox_planner_sync.gui import GuiApp, make_server
from boox_planner_sync.pipeline import DayResult


def config(**over):
    fields = dict(
        host="smtp.example.com",
        username="me@example.com",
        email_to="me@example.com",
        email_to_work="me@work.example",
        email_folder="boox-test",
        work_only=True,
    )
    fields.update(over)
    return SmtpConfig(**fields)


def day(tmp_path):
    extract = tmp_path / "2027-01-03.pdf"
    extract.write_bytes(b"%PDF-1.4 fake")
    return DayResult(
        date=date(2027, 1, 3), pages=[1], kinds=["day"],
        extract_path=extract, ics_path=None, sequence=0, ocr_lines=[],
    )


def test_work_only_personal_recipients_are_work_no_folder_tag():
    cfg = config()
    assert cfg.recipients_for("personal") == ["me@work.example"]
    assert cfg.recipients_for("work") == ["me@work.example"]
    assert cfg.enabled
    # Off: unchanged personal + plus-folder routing.
    assert config(work_only=False).recipients_for("personal") == [
        "me+boox-test@example.com"
    ]


def test_work_only_from_env_and_message_to_work(tmp_path):
    cfg = SmtpConfig.from_env({
        "BPS_SMTP_HOST": "smtp.example.com",
        "BPS_EMAIL_TO": "me@example.com",
        "BPS_EMAIL_TO_WORK": "me@work.example",
        "BPS_EMAIL_FOLDER": "boox-test",
        "BPS_EMAIL_WORK_ONLY": "on",
    })
    assert cfg.work_only
    msg = build_message(cfg, day(tmp_path), route="personal")
    assert msg["To"] == "me@work.example"
    assert "example.com" not in msg["To"].replace("work.example", "")
    assert msg["X-Planner-Folder"] is None
    assert msg["X-Planner-Route"] == "personal"


def test_work_only_delivery_sends_only_to_work(tmp_path):
    sent = []

    class Fake:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def ehlo(self): pass
        def starttls(self, context=None): pass
        def login(self, u, p): pass
        def send_message(self, msg): sent.append(msg)

    assert deliver_days(config(), [day(tmp_path)],
                        smtp_factory=lambda h, p: Fake()) == 1
    assert [m["To"] for m in sent] == ["me@work.example"]


def test_gui_checkbox_persists_env_and_status(tmp_path):
    (tmp_path / ".env").write_text(
        "BPS_EMAIL_TO=me@example.com\n"
        "BPS_EMAIL_TO_WORK=me@work.example\n"
        "BPS_SMTP_PASSWORD=keepme\n"
    )
    app = GuiApp(repo=tmp_path, environ={})
    assert app.status()["routes"]["work_email_only"] is False
    assert app.set_work_email_only(True) == {"ok": True, "work_email_only": True}
    text = (tmp_path / ".env").read_text()
    assert "BPS_EMAIL_WORK_ONLY=on" in text
    assert "BPS_SMTP_PASSWORD=keepme" in text  # preserved verbatim
    assert app.status()["routes"]["work_email_only"] is True
    app.set_work_email_only(False)
    text = (tmp_path / ".env").read_text()
    assert text.count("BPS_EMAIL_WORK_ONLY=") == 1
    assert "BPS_EMAIL_WORK_ONLY=off" in text


def test_gui_refuses_enable_without_work_address(tmp_path):
    app = GuiApp(repo=tmp_path, environ={"BPS_EMAIL_TO": "me@example.com"})
    result = app.set_work_email_only(True)
    assert result["ok"] is False and "BPS_EMAIL_TO_WORK" in result["error"]
    assert not (tmp_path / ".env").exists()


def test_gui_http_checkbox_endpoint(tmp_path):
    (tmp_path / ".env").write_text("BPS_EMAIL_TO_WORK=me@work.example\n")
    app = GuiApp(repo=tmp_path, environ={})
    server = make_server("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/", timeout=5).read().decode()
        assert 'id="work-email-only"' in page
        assert "Work email only" in page
        req = urllib.request.Request(
            base + "/api/settings/work-email-only",
            data=json.dumps({"enabled": True}).encode(),
            headers={"X-BPS-GUI": "1", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert json.loads(resp.read()) == {"ok": True, "work_email_only": True}
        assert "BPS_EMAIL_WORK_ONLY=on" in (tmp_path / ".env").read_text()
        # CSRF guard still applies.
        req = urllib.request.Request(
            base + "/api/settings/work-email-only",
            data=b'{"enabled": false}', method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("expected 403")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403
    finally:
        server.shutdown()

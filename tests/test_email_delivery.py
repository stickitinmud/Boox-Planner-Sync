"""Email delivery: message structure, config gating, failure isolation.

All SMTP is faked -- no network, no real credentials.
"""

from datetime import date
from pathlib import Path

from boox_planner_sync.email_delivery import (
    SmtpConfig,
    build_message,
    deliver_day,
    deliver_days,
)
from boox_planner_sync.ics import build_ics
from boox_planner_sync.pipeline import DayResult
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config, Poller
from conftest import scribble

JAN3 = date(2027, 1, 3)
PDF_BYTES = b"%PDF-1.4 fake extract bytes"


def make_day(tmp_path, **overrides):
    extract = tmp_path / "2027-01-03.pdf"
    extract.write_bytes(PDF_BYTES)
    fields = dict(
        date=JAN3,
        pages=[1],
        kinds=["day", "reflect"],
        extract_path=extract,
        ics_path=tmp_path / "2027-01-03.ics",
        sequence=3,
        ocr_lines=["9:00 AM standup notes", "1:00 PM dentist"],
    )
    fields.update(overrides)
    return DayResult(**fields)


def make_config(**overrides):
    fields = dict(
        host="smtp.example.com",
        username="planner@example.com",
        password="placeholder",
        email_from="planner@example.com",
        email_to="me@example.com",
    )
    fields.update(overrides)
    return SmtpConfig(**fields)


class FakeSmtp:
    """Records calls; usable as the context manager smtplib.SMTP is."""

    def __init__(self, host, port, log):
        self.host, self.port, self.log = host, port, log
        log.append(("connect", host, port))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append(("close",))
        return False

    def starttls(self):
        self.log.append(("starttls",))

    def login(self, user, password):
        self.log.append(("login", user, password))

    def send_message(self, msg):
        self.log.append(("send", msg))


def fake_factory(log):
    return lambda host, port: FakeSmtp(host, port, log)


def attachments(msg):
    return {p.get_filename(): p for p in msg.iter_attachments()}


# --- message structure ---------------------------------------------------


def test_message_structure_and_attachments(tmp_path):
    config = make_config(extract_base_url="https://cloud.example.com/Planner/Extracts")
    msg = build_message(config, make_day(tmp_path))

    assert msg["From"] == "planner@example.com"
    assert msg["To"] == "me@example.com"
    # Subject is the event summary.
    assert msg["Subject"] == "[boox-planner-sync] Planner - 2027-01-03"

    body = msg.get_body(("plain",)).get_content()
    assert "9:00 AM standup notes" in body
    assert "1:00 PM dentist" in body  # 12-hour display, as OCR'd
    assert "https://cloud.example.com/Planner/Extracts/extracts/2027/01/2027-01-03.pdf" in body

    parts = attachments(msg)
    assert sorted(parts) == ["2027-01-03.ics", "2027-01-03.pdf"]

    ics_part = parts["2027-01-03.ics"]
    assert ics_part.get_content_type() == "text/calendar"
    assert ics_part.get_param("method") == "REQUEST"
    ics = ics_part.get_payload(decode=True).decode()
    assert "METHOD:REQUEST" in ics
    assert "ORGANIZER:mailto:planner@example.com" in ics
    assert "ATTENDEE" in ics and "mailto:me@example.com" in ics
    # Same identity as the uploaded .ics, so revisions update one event.
    assert "UID:planner-2027-01-03@boox-planner-sync" in ics
    assert "SEQUENCE:3" in ics
    assert "SUMMARY:Planner - 2027-01-03" in ics

    pdf_part = parts["2027-01-03.pdf"]
    assert pdf_part.get_content_type() == "application/pdf"
    assert pdf_part.get_payload(decode=True) == PDF_BYTES


def test_message_without_link_or_ocr(tmp_path):
    msg = build_message(
        make_config(),
        make_day(tmp_path, ocr_lines=[]),
        extract_pdf=PDF_BYTES,
    )
    body = msg.get_body(("plain",)).get_content()
    assert "http" not in body
    assert "OCR:" not in body
    assert attachments(msg)["2027-01-03.pdf"].get_payload(decode=True) == PDF_BYTES


def test_default_ics_still_publish_without_organizer():
    ics = build_ics(JAN3, 1, "2027-01-03.pdf", ["day"])
    assert "METHOD:PUBLISH" in ics
    assert "ORGANIZER" not in ics
    assert "ATTENDEE" not in ics


# --- config gating --------------------------------------------------------


def test_disabled_when_unconfigured(tmp_path):
    day = make_day(tmp_path)
    for env in (
        {},
        {"BPS_SMTP_HOST": "smtp.example.com"},  # no recipient
        {"BPS_EMAIL_TO": "me@example.com"},  # no host
    ):
        config = SmtpConfig.from_env(env)
        assert not config.enabled
        log = []
        assert deliver_day(config, day, smtp_factory=fake_factory(log)) is False
        assert deliver_days(config, [day], smtp_factory=fake_factory(log)) == 0
        assert log == []  # SMTP never touched
    assert deliver_days(None, [day]) == 0


def test_env_defaults_and_parsing():
    config = SmtpConfig.from_env(
        {
            "BPS_SMTP_HOST": "smtp.example.com",
            "BPS_SMTP_USER": "planner@example.com",
            "BPS_SMTP_PASSWORD": "placeholder",
            "BPS_EMAIL_TO": "me@example.com",
        }
    )
    assert config.enabled
    assert config.port == 587
    assert config.starttls is True
    assert config.sender == "planner@example.com"  # From falls back to user

    config = SmtpConfig.from_env(
        {
            "BPS_SMTP_HOST": "smtp.example.com",
            "BPS_SMTP_PORT": "2525",
            "BPS_SMTP_STARTTLS": "false",
            "BPS_EMAIL_FROM": "Planner <planner@example.com>",
            "BPS_EMAIL_TO": "me@example.com, other@example.com",
            "BPS_EXTRACT_BASE_URL": "https://cloud.example.com/Extracts",
        }
    )
    assert config.port == 2525
    assert config.starttls is False
    assert config.recipients == ["me@example.com", "other@example.com"]
    assert config.extract_base_url == "https://cloud.example.com/Extracts"


# --- sending ---------------------------------------------------------------


def test_send_uses_starttls_login_and_factory(tmp_path):
    log = []
    assert deliver_day(make_config(), make_day(tmp_path), smtp_factory=fake_factory(log)) is True
    assert log[0] == ("connect", "smtp.example.com", 587)
    assert ("starttls",) in log
    assert ("login", "planner@example.com", "placeholder") in log
    sent = [entry[1] for entry in log if entry[0] == "send"]
    assert len(sent) == 1 and sent[0]["Subject"] == "[boox-planner-sync] Planner - 2027-01-03"
    assert log[-1] == ("close",)


def test_send_without_starttls_or_login(tmp_path):
    log = []
    config = make_config(starttls=False, username=None, password=None)
    assert deliver_day(config, make_day(tmp_path), smtp_factory=fake_factory(log)) is True
    assert ("starttls",) not in log
    assert not any(entry[0] == "login" for entry in log)
    # From fell back to... email_from is still set in make_config.
    sent = [entry[1] for entry in log if entry[0] == "send"][0]
    assert sent["From"] == "planner@example.com"


def test_smtp_failure_logged_not_raised_and_continues(tmp_path, capsys):
    calls = {"n": 0}
    log = []

    def flaky_factory(host, port):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("connection refused")
        return FakeSmtp(host, port, log)

    days = [make_day(tmp_path), make_day(tmp_path, date=date(2027, 1, 4))]
    sent = deliver_days(make_config(), days, smtp_factory=flaky_factory)
    assert sent == 1  # second day still attempted after the failure
    assert "email delivery failed for 2027-01-03" in capsys.readouterr().err


def test_erasure_skip_not_emailed(tmp_path):
    log = []
    day = make_day(tmp_path, skipped_erasure=True)
    assert deliver_days(make_config(), [day], smtp_factory=fake_factory(log)) == 0
    assert log == []


# --- poller wiring -----------------------------------------------------------


class FakeDav:
    def __init__(self, planner: Path):
        self.planner = planner
        self.current_etag = '"v1"'
        self.uploads: dict[str, bytes] = {}

    def etag(self, path):
        return self.current_etag

    def download(self, path, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.planner.read_bytes())

    def upload(self, src, path):
        self.uploads[path] = Path(src).read_bytes()


def make_poller(tmp_path, fake, smtp_factory):
    config = Config(
        webdav_url="https://example.invalid/dav",
        username="u",
        password="placeholder",
        planner_path="Planner/planner.pdf",
        stability_wait=0,
        email=make_config(),
    )
    return Poller(
        config,
        State(tmp_path / "state" / "state.json"),
        tmp_path / "work",
        client=fake,
        sleep=lambda _: None,
        smtp_factory=smtp_factory,
    )


def run_to_change(variant_a, tmp_path, poller, fake):
    base, idx = variant_a
    assert poller.poll_once().initialized  # baseline, nothing emailed
    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["day"][JAN3]])
    fake.planner = new
    fake.current_etag = '"v2"'
    return poller.poll_once()


def test_poller_emails_after_upload(variant_a, tmp_path):
    fake = FakeDav(variant_a[0])
    log = []
    poller = make_poller(tmp_path, fake, fake_factory(log))
    result = run_to_change(variant_a, tmp_path, poller, fake)
    assert [d.date for d in result.days] == [JAN3]
    assert any(p.endswith("ics/2027-01-03.ics") for p in fake.uploads)
    sent = [entry[1] for entry in log if entry[0] == "send"]
    assert len(sent) == 1
    assert sorted(attachments(sent[0])) == ["2027-01-03.ics", "2027-01-03.pdf"]
    assert poller.poll_once() is None  # ETag advanced


def test_poller_smtp_failure_does_not_fail_poll_or_block_etag(variant_a, tmp_path, capsys):
    fake = FakeDav(variant_a[0])

    def broken_factory(host, port):
        raise OSError("smtp down")

    poller = make_poller(tmp_path, fake, broken_factory)
    result = run_to_change(variant_a, tmp_path, poller, fake)
    # Poll succeeded, uploads happened, baseline/ETag advanced anyway.
    assert [d.date for d in result.days] == [JAN3]
    assert any(p.endswith("extracts/2027/01/2027-01-03.pdf") for p in fake.uploads)
    assert poller.state.data["webdav_etag"] == '"v2"'
    assert poller.poll_once() is None
    assert "email delivery failed" in capsys.readouterr().err

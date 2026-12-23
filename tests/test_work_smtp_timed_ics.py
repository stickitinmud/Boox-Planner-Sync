"""Work-route SMTP override + timed bracket ICS email attachments."""

from datetime import date

import pytest

from boox_planner_sync.email_delivery import SmtpConfig, build_message, deliver_day
from boox_planner_sync.ics import build_block_ics
from boox_planner_sync.pipeline import DayResult

JAN11 = date(2027, 1, 11)


def make_day(tmp_path, **overrides):
    extract = tmp_path / "2027-01-11.pdf"
    extract.write_bytes(b"%PDF-1.4 fake")
    timed = tmp_path / "2027-01-11-1300.ics"
    timed.write_text(build_block_ics(JAN11, 13, 0, 14, 0, sequence=3))
    fields = dict(
        date=JAN11,
        pages=[82],
        kinds=["day"],
        extract_path=extract,
        ics_path=tmp_path / "2027-01-11.ics",
        sequence=3,
        timed_ics_paths=[timed],
    )
    fields.update(overrides)
    return DayResult(**fields)


def make_config(**overrides):
    fields = dict(
        host="smtp.gmail.example",
        port=465,
        username="me@example.com",
        password="personal-secret",
        email_to="me@example.com",
        email_to_work="me@work.example",
        work_host="smtp.office365.com",
        work_port=587,
        work_username="me@work.example",
        work_password="work-secret",
    )
    fields.update(overrides)
    return SmtpConfig(**fields)


class FakeSmtp:
    def __init__(self, host, port, log):
        self.log = log
        log.append(("connect", host, port))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        self.log.append(("ehlo",))

    def starttls(self, context=None):
        self.log.append(("starttls",))

    def login(self, user, password):
        self.log.append(("login", user, password))

    def send_message(self, msg):
        self.log.append(("send", msg))


def factory(log):
    return lambda host, port: FakeSmtp(host, port, log)


def attachments(msg):
    return {p.get_filename(): p.get_payload(decode=True).decode() for p in msg.iter_attachments()}


def test_timed_bracket_ics_attached_alongside_all_day(tmp_path):
    msg = build_message(make_config(), make_day(tmp_path))
    atts = attachments(msg)
    assert set(atts) == {"2027-01-11.ics", "2027-01-11-1300.ics", "2027-01-11.pdf"}
    timed = atts["2027-01-11-1300.ics"]
    assert "METHOD:REQUEST" in timed
    assert "DTSTART:20270111T130000" in timed
    assert "DTEND:20270111T140000" in timed
    assert "ORGANIZER:mailto:me@example.com" in timed
    assert "ATTENDEE" in timed and "me@example.com" in timed
    assert "2027-01-11-1300.ics (timed block invite)" in msg.get_body().get_content()


def test_timed_ics_not_sent_to_other_route(tmp_path):
    day = make_day(
        tmp_path,
        routes=["personal", "work"],
        section_routes={"schedule": ["personal"]},
        work_extract_path=tmp_path / "2027-01-11.pdf",
        work_kinds=["day"],
    )
    msg = build_message(make_config(), day, route="work")
    assert "2027-01-11-1300.ics" not in attachments(msg)


def test_work_route_uses_exchange_smtp_personal_uses_gmail(tmp_path):
    config = make_config()
    day = make_day(
        tmp_path, routes=["work"], work_extract_path=tmp_path / "2027-01-11.pdf", work_kinds=["day"]
    )
    log = []
    assert deliver_day(config, day, smtp_factory=factory(log), route="work")
    assert ("connect", "smtp.office365.com", 587) in log
    assert ("starttls",) in log
    assert ("login", "me@work.example", "work-secret") in log
    sent = next(e[1] for e in log if e[0] == "send")
    assert sent["From"] == "me@work.example"

    log.clear()
    assert deliver_day(config, make_day(tmp_path), smtp_factory=factory(log), route="personal")
    assert ("connect", "smtp.gmail.example", 465) in log
    assert ("login", "me@example.com", "personal-secret") in log


def test_work_smtp_falls_back_to_personal(tmp_path):
    config = make_config(work_host=None, work_port=None, work_username=None, work_password=None)
    assert config.server_for("work")[:2] == ("smtp.gmail.example", 465)
    assert config.enabled


def test_work_only_config_enabled():
    config = SmtpConfig(
        email_to_work="me@work.example",
        work_host="smtp.office365.com",
        work_username="me@work.example",
        work_password="work-secret",
    )
    assert config.enabled
    assert config.server_for("work") == (
        "smtp.office365.com",
        587,
        "me@work.example",
        "work-secret",
        False,
    )


def test_from_env_work_smtp():
    config = SmtpConfig.from_env(
        {
            "BPS_SMTP_HOST": "smtp.gmail.example",
            "BPS_SMTP_PORT": "465",
            "BPS_EMAIL_TO": "me@example.com",
            "BPS_EMAIL_TO_WORK": "me@work.example",
            "BPS_SMTP_WORK_HOST": "smtp.office365.com",
            "BPS_SMTP_WORK_PORT": "587",
            "BPS_SMTP_WORK_USER": "me@work.example",
            "BPS_SMTP_WORK_PASSWORD": "work-secret",
        }
    )
    assert config.work_host == "smtp.office365.com"
    assert config.work_port == 587
    with pytest.raises(ValueError, match="BPS_SMTP_WORK_PORT"):
        SmtpConfig.from_env({"BPS_SMTP_WORK_PORT": "nope"})

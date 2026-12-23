"""Project tagging everywhere + BPS_EMAIL_FOLDER test routing."""

from datetime import date

from boox_planner_sync.email_delivery import SmtpConfig, build_message, deliver_day, plus_address
from boox_planner_sync.ics import build_block_ics, build_ics, build_range_ics
from boox_planner_sync.pipeline import DayResult


def make_day(tmp_path):
    extract = tmp_path / "2027-01-03.pdf"
    extract.write_bytes(b"%PDF-fake")
    return DayResult(
        date=date(2027, 1, 3),
        pages=[72],
        kinds=["day"],
        extract_path=extract,
        ics_path=None,
        sequence=1,
    )


def test_plus_address():
    assert plus_address("me@example.com", "boox-test") == "me+boox-test@example.com"
    assert plus_address("me+x@example.com", "boox-test") == "me+x@example.com"
    assert plus_address("me@example.com", "Boox Test!") == "me+Boox-Test@example.com"
    assert plus_address("not-an-address", "boox-test") == "not-an-address"


def test_email_tagged_and_routed(tmp_path):
    config = SmtpConfig(
        host="smtp.example.com", email_to="me@example.com", email_folder="boox-test"
    )
    msg = build_message(config, make_day(tmp_path))
    assert msg["Subject"] == "[boox-planner-sync] Planner - 2027-01-03"
    assert msg["To"] == "me+boox-test@example.com"
    assert msg["X-Boox-Planner-Sync"] == "1"
    assert msg["X-Planner-UID"] == "planner-2027-01-03@boox-planner-sync"
    assert (
        "[boox-planner-sync] UID: planner-2027-01-03@boox-planner-sync"
        in msg.get_body().get_content()
    )


def _unfold(ics):
    return ics.replace("\r\n ", "")


def test_ics_descriptions_tagged():
    assert "[boox-planner-sync] UID: planner-2027-01-03@boox-planner-sync" in _unfold(
        build_ics(date(2027, 1, 3), 0, "x.pdf", ["day"])
    )
    assert "[boox-planner-sync] UID: planner-2027-01-03-1600@boox-planner-sync" in _unfold(
        build_block_ics(date(2027, 1, 3), 16, 0, 18, 0)
    )
    assert "[boox-planner-sync] UID: planner-range-" in _unfold(
        build_range_ics(date(2027, 9, 12), date(2027, 9, 18), 0, "x.pdf", "year")
    )


def test_imap_folder_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("BPS_IMAP_USER", "me@example.com")
    monkeypatch.setenv("BPS_IMAP_PASSWORD", "secret")
    appended = []

    class FakeImap:
        def login(self, u, p):
            pass

        def append(self, folder, flags, dt, payload):
            appended.append(folder)
            return ("OK", [])

        def logout(self):
            pass

    class FakeSmtp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            pass

    config = SmtpConfig(
        host="smtp.example.com", email_to="me@example.com", email_folder="boox-test"
    )
    assert (
        deliver_day(
            config,
            make_day(tmp_path),
            smtp_factory=lambda h, p: FakeSmtp(),
            imap_factory=lambda h, p, ssl: FakeImap(),
        )
        is True
    )
    assert appended == ["boox-test"]

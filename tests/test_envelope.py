"""Envelope glyph -> email draft: geometry, draft building, IMAP APPEND.

All IMAP is faked -- no network, no real credentials, nothing sent.
"""

from datetime import UTC, date, datetime

import pymupdf
import pytest

from boox_planner_sync.envelope import (
    ImapConfig,
    append_draft,
    append_envelope_draft,
    build_email_draft,
    detect_envelopes,
)
from boox_planner_sync.glyphs import HourRow, detect_glyphs

DAY = date(2027, 1, 2)


# Real planner geometry: labels x39.8-65.2, 8AM center y53.3, 28.3pt rows.
def real_rows():
    return [
        HourRow(
            hour=hour,
            minute=0,
            label_rect=pymupdf.Rect(39.8, center - 4, 65.2, center + 4),
            center_y=center,
            spacing=28.3,
        )
        for i, hour in enumerate(range(8, 21))
        for center in [53.3 + 28.3 * i]
    ]


def row_center(hour):
    return 53.3 + 28.3 * (hour - 8)


def envelope_outline_chevron(hour):
    """One-stroke rectangle (x10-34, 14pt tall) + chevron flap."""
    cy = row_center(hour)
    return [
        pymupdf.Rect(10, cy - 7, 34, cy + 7),  # outline
        pymupdf.Rect(11, cy - 7, 33, cy),  # flap chevron, point at centre
    ]


def envelope_frame_diagonals(hour):
    """Four frame strokes + two flap diagonals meeting at the centre."""
    cy = row_center(hour)
    return [
        pymupdf.Rect(10, cy - 7, 34, cy - 5.5),  # top
        pymupdf.Rect(10, cy + 5.5, 34, cy + 7),  # bottom
        pymupdf.Rect(10, cy - 7, 11.5, cy + 7),  # left side
        pymupdf.Rect(32.5, cy - 7, 34, cy + 7),  # right side
        pymupdf.Rect(10, cy - 7, 22, cy),  # flap diagonal, left
        pymupdf.Rect(22, cy - 7, 34, cy),  # flap diagonal, right
    ]


# --- detection: positives ----------------------------------------------------


@pytest.mark.parametrize("make", [envelope_outline_chevron, envelope_frame_diagonals])
def test_envelope_detected_at_correct_row(make):
    envelopes = detect_envelopes(make(13), real_rows())
    assert [(g.kind, g.row.hhmm) for g in envelopes] == [("envelope", "13:00")]
    assert envelopes[0].row.display == "1:00 PM"


def test_envelope_without_top_edge_still_detected():
    # Bottom + sides + flap diagonals: the flap replaces the top edge.
    cy = row_center(10)
    rects = [
        pymupdf.Rect(10, cy + 5.5, 34, cy + 7),
        pymupdf.Rect(10, cy - 7, 11.5, cy + 7),
        pymupdf.Rect(32.5, cy - 7, 34, cy + 7),
        pymupdf.Rect(10, cy - 7, 22, cy),
        pymupdf.Rect(22, cy - 7, 34, cy),
    ]
    assert [g.row.hhmm for g in detect_envelopes(rects, real_rows())] == ["10:00"]


def test_small_envelope_with_shallow_chevron_flap():
    cy = row_center(13)
    rects = [
        pymupdf.Rect(12, cy - 5.5, 30, cy + 5.5),  # 18x11 outline
        pymupdf.Rect(13, cy - 5, 29, cy + 0.5),  # shallow chevron flap
    ]
    assert [g.row.hhmm for g in detect_envelopes(rects, real_rows())] == ["13:00"]


def test_two_envelopes_and_writing_ignored():
    rects = (
        envelope_outline_chevron(9)
        + envelope_frame_diagonals(15)
        + [pymupdf.Rect(78, row_center(9) - 6, 120, row_center(9) + 6)]  # writing
    )
    envelopes = detect_envelopes(rects, real_rows())
    assert [g.row.hhmm for g in envelopes] == ["09:00", "15:00"]


def test_envelope_right_of_labels_is_writing_not_glyph():
    rects = [pymupdf.Rect(r.x0 + 70, r.y0, r.x1 + 70, r.y1) for r in envelope_outline_chevron(13)]
    assert detect_envelopes(rects, real_rows()) == []
    assert detect_envelopes(envelope_outline_chevron(13), []) == []


# --- detection: other glyphs alone are not envelopes --------------------------


def test_plus_alone_is_not_envelope():
    cy = row_center(13)
    rects = [pymupdf.Rect(19, cy - 7, 21, cy + 7), pymupdf.Rect(12, cy - 1, 30, cy + 1)]
    assert [g.kind for g in detect_glyphs(rects, real_rows())] == ["plus"]
    assert detect_envelopes(rects, real_rows()) == []


def test_minus_alone_is_not_envelope():
    cy = row_center(13)
    rects = [pymupdf.Rect(12, cy - 1, 30, cy + 1)]
    assert [g.kind for g in detect_glyphs(rects, real_rows())] == ["minus"]
    assert detect_envelopes(rects, real_rows()) == []


def test_square_alone_is_not_envelope():
    cy = row_center(13)
    rects = [pymupdf.Rect(16, cy - 6, 28, cy + 6)]
    assert [g.kind for g in detect_glyphs(rects, real_rows())] == ["square"]
    assert detect_envelopes(rects, real_rows()) == []


def test_triangle_alone_is_not_envelope():
    cy = row_center(13)
    rects = [
        pymupdf.Rect(12, cy + 5.5, 30, cy + 7),  # base
        pymupdf.Rect(12, cy - 7, 21, cy + 7),  # left diagonal to apex
        pymupdf.Rect(21, cy - 7, 30, cy + 7),  # right diagonal to apex
    ]
    assert [g.kind for g in detect_glyphs(rects, real_rows())] == ["triangle"]
    assert detect_envelopes(rects, real_rows()) == []


def test_rectangle_without_flap_is_not_envelope():
    cy = row_center(13)
    outline_only = [pymupdf.Rect(10, cy - 7, 34, cy + 7)]
    assert detect_envelopes(outline_only, real_rows()) == []
    frame_only = envelope_frame_diagonals(13)[:4]
    assert detect_envelopes(frame_only, real_rows()) == []
    # Outline plus a plain horizontal inside is not a flap either.
    with_line = outline_only + [pymupdf.Rect(12, cy - 1, 32, cy + 1)]
    assert detect_envelopes(with_line, real_rows()) == []


def test_flap_without_outline_is_not_envelope():
    cy = row_center(13)
    chevron_only = [pymupdf.Rect(11, cy - 7, 33, cy)]
    assert detect_envelopes(chevron_only, real_rows()) == []
    diagonals_only = envelope_frame_diagonals(13)[4:]
    assert detect_envelopes(diagonals_only, real_rows()) == []


# --- draft building ------------------------------------------------------------


def test_draft_subject_body_and_planner_headers():
    rows = real_rows()
    row = next(r for r in rows if r.hour == 13)
    msg = build_email_draft(
        ["Quarterly report", "Hi team,", "attached is the draft."],
        planner_date=DAY,
        row=row,
        now=datetime(2027, 1, 2, 15, 0),  # after the row: not scheduled
    )
    assert msg["Subject"] == "[boox-planner-sync] Quarterly report"
    assert msg["X-Planner-Date"] == "2027-01-02"
    assert msg["X-Planner-Hour"] == "1:00 PM"
    assert msg["X-Planner-Scheduled-Send"] is None
    body = msg.get_body(("plain",)).get_content()
    assert (
        body
        == "Hi team,\nattached is the draft.\n\nProvenance: date=2027-01-02 source=printed-date kind=day undated=false\n[boox-planner-sync] envelope draft\n"
    )
    assert msg["From"] is None and msg["To"] is None  # user addresses it


def test_draft_future_hour_gets_scheduled_send_header_and_note():
    msg = build_email_draft(
        "Reminder\nPlease review the attached file.",
        planner_date=DAY,
        hour=13,
        now=datetime(2027, 1, 2, 9, 30, tzinfo=UTC),
        sender="me@example.com",
    )
    assert msg["X-Planner-Scheduled-Send"] == "2027-01-02T13:00:00+00:00"
    assert msg["From"] == "me@example.com"
    body = msg.get_body(("plain",)).get_content()
    assert "intended send time 2027-01-02 1:00 PM" in body
    assert "draft only" in body
    assert "Please review the attached file." in body


def test_draft_past_or_exact_hour_is_not_scheduled():
    for now in (datetime(2027, 1, 2, 13, 0), datetime(2027, 1, 3, 9, 0)):
        msg = build_email_draft(["Subject", "Body"], planner_date=DAY, hour=13, now=now)
        assert msg["X-Planner-Scheduled-Send"] is None
        assert "intended send time" not in msg.get_body(("plain",)).get_content()


def test_draft_empty_and_single_line_and_header_injection():
    msg = build_email_draft([], planner_date=DAY, hour=9, now=datetime(2027, 1, 2, 10, 0))
    assert msg["Subject"] == "[boox-planner-sync] Planner draft 2027-01-02 9:00 AM"

    msg = build_email_draft(["  Only subject  "], planner_date=DAY, now=datetime(2027, 1, 2))
    assert msg["Subject"] == "[boox-planner-sync] Only subject"
    assert msg["X-Planner-Hour"] is None

    msg = build_email_draft(
        ["Hello\nBcc: victim@example.com", "Body"],
        planner_date=DAY,
        now=datetime(2027, 1, 2),
    )
    assert msg["Bcc"] is None
    assert "\n" not in msg["Subject"]


# --- IMAP config ---------------------------------------------------------------


def test_imap_off_unless_fully_configured():
    for env in (
        {},
        {"BPS_IMAP_HOST": "imap.example.com"},
        {"BPS_IMAP_HOST": "imap.example.com", "BPS_IMAP_USER": "me@example.com"},
        {"BPS_IMAP_USER": "me@example.com", "BPS_IMAP_PASSWORD": "placeholder"},
    ):
        assert not ImapConfig.from_env(env).enabled


def test_imap_env_defaults_and_parsing(capsys):
    config = ImapConfig.from_env(
        {
            "BPS_IMAP_HOST": "imap.example.com",
            "BPS_IMAP_USER": "me@example.com",
            "BPS_IMAP_PASSWORD": "placeholder",
        }
    )
    assert config.enabled
    assert config.folder == "Drafts"
    assert config.ssl is True
    assert config.effective_port == 993

    config = ImapConfig.from_env(
        {
            "BPS_IMAP_HOST": "imap.example.com",
            "BPS_IMAP_PORT": "1143",
            "BPS_IMAP_USER": "me@example.com",
            "BPS_IMAP_PASSWORD": "placeholder",
            "BPS_IMAP_FOLDER": "INBOX.Drafts",
            "BPS_IMAP_SSL": "false",
        }
    )
    assert (config.effective_port, config.folder, config.ssl) == (1143, "INBOX.Drafts", False)

    config = ImapConfig.from_env(
        {
            "BPS_IMAP_HOST": "imap.example.com",
            "BPS_IMAP_PORT": "not-a-port",
            "BPS_IMAP_USER": "me@example.com",
            "BPS_IMAP_PASSWORD": "placeholder",
        }
    )
    assert not config.enabled  # bad config disables, never raises
    assert "BPS_IMAP_PORT" in capsys.readouterr().err


# --- IMAP APPEND (faked) ---------------------------------------------------------


class FakeImap:
    """Records calls; append() succeeds unless told otherwise."""

    def __init__(self, host, port, ssl, log, append_results=None):
        self.log = log
        self.append_results = list(append_results or ["OK"])
        log.append(("connect", host, port, ssl))

    def login(self, user, password):
        self.log.append(("login", user, password))
        return "OK", [b"logged in"]

    def append(self, mailbox, flags, date_time, message):
        self.log.append(("append", mailbox, flags, date_time, message))
        typ = self.append_results.pop(0) if self.append_results else "OK"
        return typ, [b"appended" if typ == "OK" else b"refused"]

    def logout(self):
        self.log.append(("logout",))
        return "BYE", [b"bye"]

    def sendmail(self, *args):  # pragma: no cover - must never be called
        raise AssertionError("drafts must never be sent")


def fake_factory(log, append_results=None):
    return lambda host, port, ssl: FakeImap(host, port, ssl, log, append_results)


def make_config(**overrides):
    fields = dict(
        host="imap.example.com",
        username="me@example.com",
        password="placeholder",
    )
    fields.update(overrides)
    return ImapConfig(**fields)


def make_draft():
    return build_email_draft(
        ["Quarterly report", "Hi team,"],
        planner_date=DAY,
        hour=13,
        now=datetime(2027, 1, 2, 15, 0),
    )


def test_append_draft_logs_in_appends_with_draft_flag_and_logs_out():
    log = []
    assert append_draft(make_config(), make_draft(), imap_factory=fake_factory(log)) is True
    assert log[0] == ("connect", "imap.example.com", 993, True)
    assert ("login", "me@example.com", "placeholder") in log
    appends = [entry for entry in log if entry[0] == "append"]
    assert len(appends) == 1
    _kind, mailbox, flags, _date_time, payload = appends[0]
    assert mailbox == "Drafts"
    assert flags == r"(\Draft)"
    assert b"Subject: [boox-planner-sync] Quarterly report" in payload
    assert b"X-Planner-Date: 2027-01-02" in payload
    assert b"\r\n" in payload  # RFC 822 line endings
    assert log[-1] == ("logout",)
    assert not any(entry[0] == "sendmail" for entry in log)


def test_append_draft_custom_folder_and_plain_connection():
    log = []
    config = make_config(folder="INBOX.Drafts", ssl=False)
    assert append_draft(config, make_draft(), imap_factory=fake_factory(log)) is True
    assert log[0] == ("connect", "imap.example.com", 143, False)
    assert [e[1] for e in log if e[0] == "append"] == ["INBOX.Drafts"]


def test_append_draft_disabled_never_touches_imap():
    log = []
    for config in (None, ImapConfig(), ImapConfig(host="imap.example.com")):
        assert append_draft(config, make_draft(), imap_factory=fake_factory(log)) is False
    assert log == []


def test_append_draft_retries_without_flag_then_gives_up(capsys):
    log = []
    factory = fake_factory(log, append_results=["NO", "OK"])
    assert append_draft(make_config(), make_draft(), imap_factory=factory) is True
    assert [e[2] for e in log if e[0] == "append"] == [r"(\Draft)", None]

    log = []
    factory = fake_factory(log, append_results=["NO", "NO"])
    assert append_draft(make_config(), make_draft(), imap_factory=factory) is False
    assert "refused" in capsys.readouterr().err
    assert log[-1] == ("logout",)


def test_append_draft_failure_returns_false_and_logs(capsys):
    def broken_factory(host, port, ssl):
        raise OSError("connection refused")

    assert append_draft(make_config(), make_draft(), imap_factory=broken_factory) is False
    assert "connection refused" in capsys.readouterr().err


def test_append_envelope_draft_one_call():
    log = []
    ok = append_envelope_draft(
        make_config(),
        ["Quarterly report", "Hi team,"],
        planner_date=DAY,
        hour=13,
        now=datetime(2027, 1, 2, 9, 0),
        imap_factory=fake_factory(log),
    )
    assert ok is True
    payload = [e[4] for e in log if e[0] == "append"][0]
    assert b"From: me@example.com" in payload  # username doubles as From
    assert b"X-Planner-Scheduled-Send: 2027-01-02T13:00:00" in payload

    log = []
    assert (
        append_envelope_draft(
            ImapConfig(), ["Subject"], planner_date=DAY, imap_factory=fake_factory(log)
        )
        is False
    )
    assert log == []

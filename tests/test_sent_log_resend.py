"""Sent-object log/dedupe, resend glyph, email format, verify."""
from datetime import date

import pymupdf

from boox_planner_sync.email_delivery import (
    SmtpConfig, build_message, deliver_days, email_format_mode,
    markdown_to_plain)
from boox_planner_sync.glyphs import HourRow
from boox_planner_sync.ics import build_block_ics, build_ics
from boox_planner_sync.pipeline import DayResult
from boox_planner_sync.resend import (
    detect_resend_glyphs, resend_glyph_choice, resend_mode, resend_report)
from boox_planner_sync.sent_log import (
    is_unchanged, mirror_sent_log, object_hash, parse_ics_object, record_sent)
from boox_planner_sync.state import State
from boox_planner_sync.verify import verify_objects


class FakeSmtp:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, u, p):
        pass

    def send_message(self, msg):
        self.log.append(msg)


def _day(tmp_path, sequence=1, timed_title="Dentist", resend=None):
    extract = tmp_path / "2027-01-03.pdf"
    extract.write_bytes(b"%PDF-fake")
    timed = tmp_path / "2027-01-03-1100.ics"
    timed.write_text(build_block_ics(date(2027, 1, 3), 11, 0, 12, 0,
                                     sequence=sequence, title=timed_title))
    return DayResult(date=date(2027, 1, 3), pages=[0], kinds=["day"],
                     extract_path=extract, ics_path=None, sequence=sequence,
                     timed_ics_paths=[timed], resend_reports=resend or [])


def _cfg(**kw):
    return SmtpConfig(host="smtp.example.com", email_to="me@example.com", **kw)


def _attachments(msg):
    return [p.get_filename() for p in msg.walk() if p.get_filename()]


def test_hash_ignores_sequence_dtstamp_method():
    a = build_ics(date(2027, 1, 3), 1, "x.pdf", ["day"])
    b = build_ics(date(2027, 1, 3), 9, "x.pdf", ["day"], method="REQUEST",
                  organizer="a@example.com", attendees=["b@example.com"])
    assert object_hash(a) == object_hash(b)
    c = build_ics(date(2027, 1, 3), 1, "x.pdf", ["day", "notes"])
    assert object_hash(a) != object_hash(c)


def test_unchanged_object_never_resends(tmp_path):
    state = State(tmp_path / "state.json")
    log = []
    factory = lambda h, p: FakeSmtp(log)  # noqa: E731
    assert deliver_days(_cfg(), [_day(tmp_path)], smtp_factory=factory,
                        state=state) == 1
    assert len(log) == 1
    # Same content, bumped sequence: ignored entirely.
    assert deliver_days(_cfg(), [_day(tmp_path, sequence=5)],
                        smtp_factory=factory, state=state) == 0
    assert len(log) == 1
    # Changed timed title: sends, but unchanged all-day ICS omitted.
    assert deliver_days(_cfg(), [_day(tmp_path, sequence=6,
                                      timed_title="Physio")],
                        smtp_factory=factory, state=state) == 1
    names = _attachments(log[-1])
    assert "2027-01-03-1100.ics" in names
    assert "2027-01-03.ics" not in names
    # Log recorded with plain-text mirror lines queued.
    assert state.data["sent_objects"]
    assert any("2027-01-03" in line and "uid=" in line
               for line in state.data["sent_log_pending"])


def test_resend_glyph_bypasses_log_once(tmp_path):
    state = State(tmp_path / "state.json")
    log = []
    factory = lambda h, p: FakeSmtp(log)  # noqa: E731
    deliver_days(_cfg(), [_day(tmp_path)], smtp_factory=factory, state=state)
    report = [{"glyph": "resend", "resend_glyph": "return-arrow",
               "hour": "11:00 AM", "hour_value": 11, "minute_value": 0,
               "position": [10, 100, 30, 114], "sighting": "s1",
               "mode": "on", "triggered": True, "report_only": False,
               "would_trigger": "resend"}]
    day = _day(tmp_path, sequence=2, resend=report)
    assert deliver_days(_cfg(), [day], smtp_factory=factory, state=state) == 1
    assert "2027-01-03-1100.ics" in _attachments(log[-1])
    # Same sighting ink next poll: no second resend.
    assert deliver_days(_cfg(), [day], smtp_factory=factory, state=state) == 0
    # Report-only mode never bypasses.
    report[0] = {**report[0], "sighting": "s2", "mode": "report",
                 "triggered": False, "report_only": True}
    assert deliver_days(_cfg(), [_day(tmp_path, sequence=3, resend=report)],
                        smtp_factory=factory, state=state) == 0


def _rows():
    rows = []
    for i, hour in enumerate(range(7, 22)):
        y = 100 + i * 30
        rows.append(HourRow(hour=hour, minute=0, center_y=y, spacing=30,
                            label_rect=pymupdf.Rect(60, y - 6, 95, y + 6)))
    return rows


def test_return_arrow_detection_and_report_only_default():
    rows = _rows()
    y = rows[4].center_y  # 11 AM row
    rects = [
        pymupdf.Rect(20, y - 1, 44, y + 1),       # shaft
        pymupdf.Rect(20, y - 8, 30, y),           # upper chevron diag
        pymupdf.Rect(20, y, 30, y + 8),           # lower chevron diag
    ]
    glyphs = detect_resend_glyphs(rects, rows, choice="return-arrow")
    assert len(glyphs) == 1
    assert glyphs[0].row.hour == 11
    rec = resend_report(glyphs, mode=resend_mode({}), date_iso="2027-01-03")
    assert rec[0]["mode"] == "report" and rec[0]["report_only"] is True
    assert resend_glyph_choice({}) == "circled-asterisk"
    # A plain minus / single asterisk stroke set is not a resend glyph.
    assert detect_resend_glyphs([pymupdf.Rect(20, y - 1, 44, y + 1)], rows,
                                 choice="return-arrow") == []


def test_double_asterisk_and_circled_r_candidates():
    rows = _rows()
    y = rows[4].center_y

    def asterisk(cx):
        return [pymupdf.Rect(cx - 6, y - 1, cx + 6, y + 1),
                pymupdf.Rect(cx - 5, y - 6, cx + 5, y + 6),
                pymupdf.Rect(cx - 5, y - 6, cx + 5, y + 6),
                pymupdf.Rect(cx - 1, y - 7, cx + 1, y + 7)]
    glyphs = detect_resend_glyphs(asterisk(24) + asterisk(44), rows,
                                  choice="double-asterisk")
    assert len(glyphs) == 1
    rects = [pymupdf.Rect(18, y - 11, 40, y + 11),   # circle outline
             pymupdf.Rect(25, y - 6, 27, y + 6),     # R stem
             pymupdf.Rect(25, y - 6, 33, y)]         # R bowl
    glyphs = detect_resend_glyphs(rects, rows, choice="circled-r")
    assert len(glyphs) == 1


def test_email_format_html_default_clean_plain(tmp_path):
    assert email_format_mode({}) == "html"
    assert markdown_to_plain("## Head\n- **bold** item\n  - nested") == \
        "Head\n\u2022 bold item\n  \u2022 nested"
    day = _day(tmp_path)
    day.routes = ["work"]
    day.work_extract_path = day.extract_path
    day.work_kinds = ["day"]
    day.notes_markdown = "- call bank"
    day.notes_html = "<ul><li>call bank</li></ul>"
    cfg = _cfg(email_to_work="me@work.example.com")
    msg = build_message(cfg, day, route="work")
    plain = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    assert "\u2022 call bank" in plain and "- call bank" not in plain
    assert "<li>call bank</li>" in html
    cfg.email_format = "markdown"
    msg = build_message(cfg, day, route="work")
    assert "- call bank" in msg.get_body(("plain",)).get_content()
    assert msg.get_body(("html",)) is None


def test_mirror_sent_log_append_only(tmp_path):
    state = State(tmp_path / "state.json")
    obj = parse_ics_object(build_ics(date(2027, 1, 3), 1, "x.pdf", ["day"]))
    record_sent(state, "default", "personal", "2027-01-03", obj)
    assert is_unchanged(state, "default", "personal", obj)

    class FakeDav:
        def __init__(self):
            self.files = {}

        def download(self, path, dest):
            if path not in self.files:
                raise FileNotFoundError(path)
            dest.write_text(self.files[path])

        def upload(self, src, path):
            self.files[path] = src.read_text()

    dav = FakeDav()
    assert mirror_sent_log(state, dav, "Planner/Extracts", tmp_path) == 1
    text = dav.files["Planner/Extracts/sent-objects.txt"]
    assert "2027-01-03" in text and "planner-2027-01-03@" in text
    record_sent(state, "default", "personal", "2027-01-03", obj, resend=True)
    assert mirror_sent_log(state, dav, "Planner/Extracts", tmp_path) == 1
    assert dav.files["Planner/Extracts/sent-objects.txt"].count("\n") == 2


def test_verify_cross_reference(tmp_path):
    extract = tmp_path / "2027-01-03.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((40, 40), "Sunday, 3 January 2027")
    doc.save(extract)
    good = [build_ics(date(2027, 1, 3), 1, "2027-01-03.pdf", ["day"]),
            build_block_ics(date(2027, 1, 3), 11, 0, 12, 0, title="Dentist")]
    assert verify_objects(extract, good, ["11:00 AM Dentist"]) == []
    bad = [build_ics(date(2027, 1, 4), 1, "x.pdf", ["day"])]
    problems = verify_objects(extract, bad, ["9:00 AM Nope"],
                              expected_date="2027-01-03")
    assert any("starts 2027-01-04" in p for p in problems)
    dup = verify_objects(extract, good + good[:1], [])
    assert any("duplicate ICS UID" in p for p in dup)


def test_circled_asterisk_default_protruding_spokes():
    """Sean's chosen glyph: circle + 3-line asterisk (six spokes),
    spokes protruding through the circle. Circled-X (2 diagonals)
    and a plain asterisk (no circle) must not match."""
    rows = _rows()
    y = rows[4].center_y  # 11 AM row
    cx = 32
    circle = pymupdf.Rect(cx - 11, y - 11, cx + 11, y + 11)
    # Vertical spoke protruding above/below the circle, two
    # diagonals protruding at the corners.
    spokes = [pymupdf.Rect(cx - 1, y - 16, cx + 1, y + 16),
              pymupdf.Rect(cx - 14, y - 14, cx + 14, y + 14),
              pymupdf.Rect(cx - 14, y - 14, cx + 14, y + 14)]
    glyphs = detect_resend_glyphs([circle] + spokes, rows)  # default
    assert len(glyphs) == 1
    assert glyphs[0].row.hour == 11
    assert glyphs[0].resend_glyph == "circled-asterisk"
    rec = resend_report(glyphs, mode=resend_mode({}), date_iso="2027-01-03")
    assert rec[0]["resend_glyph"] == "circled-asterisk"
    assert rec[0]["report_only"] is True
    # Horizontal-spoke variant, spokes inside the circle.
    spokes_h = [pymupdf.Rect(cx - 10, y - 1, cx + 10, y + 1),
                pymupdf.Rect(cx - 9, y - 9, cx + 9, y + 9),
                pymupdf.Rect(cx - 9, y - 9, cx + 9, y + 9)]
    assert len(detect_resend_glyphs([circle] + spokes_h, rows)) == 1
    # Circled-X: circle + only two diagonals -> routing, not resend.
    assert detect_resend_glyphs([circle] + spokes[1:], rows) == []
    # Plain asterisk: three spokes, no circle -> work mark, not resend.
    assert detect_resend_glyphs(spokes, rows) == []
    # Envelope-ish: wide outline + flap diagonal -> not resend.
    envelope = [pymupdf.Rect(8, y - 8, 52, y + 8),
                pymupdf.Rect(8, y - 8, 30, y + 2),
                pymupdf.Rect(30, y - 8, 52, y + 2)]
    assert detect_resend_glyphs(envelope, rows) == []
    # Other glyphs remain configurable.
    assert resend_glyph_choice({"BPS_RESEND_GLYPH": "return-arrow"}) == \
        "return-arrow"
    assert resend_glyph_choice({"BPS_RESEND_GLYPH": "any"}) == "any"
    assert resend_glyph_choice({"BPS_RESEND_GLYPH": "bogus"}) == \
        "circled-asterisk"


def test_circled_asterisk_nested_appointments_both_attributed(tmp_path):
    """Hierarchy: glyph inside inner appointment (11-12) nested in
    outer (10-1) counts for both, innermost first, in report and
    in triggered resend."""
    from boox_planner_sync.resend import containing_appointments
    blocks = [
        {"uid": "outer@x", "summary": "Big Appt.",
         "start": (10, 0), "end": (13, 0)},
        {"uid": "inner@x", "summary": "Small Appt.",
         "start": (11, 0), "end": (12, 0)},
        {"uid": "later@x", "summary": "Dinner",
         "start": (16, 0), "end": (17, 0)},
    ]
    got = containing_appointments(11 * 60, blocks)
    assert [a["uid"] for a in got] == ["inner@x", "outer@x"]

    rows = _rows()
    y = rows[4].center_y
    cx = 32
    rects = [pymupdf.Rect(cx - 11, y - 11, cx + 11, y + 11),
             pymupdf.Rect(cx - 1, y - 16, cx + 1, y + 16),
             pymupdf.Rect(cx - 14, y - 14, cx + 14, y + 14),
             pymupdf.Rect(cx - 14, y - 14, cx + 14, y + 14)]
    glyphs = detect_resend_glyphs(rects, rows)
    assert len(glyphs) == 1
    rec = resend_report(glyphs, mode="on", date_iso="2027-01-03",
                        blocks=blocks)
    assert [a["uid"] for a in rec[0]["appointments"]] == \
        ["inner@x", "outer@x"]
    assert "Small Appt." in rec[0]["would_trigger"]
    assert rec[0]["would_trigger"].index("Small") < \
        rec[0]["would_trigger"].index("Big")

    # Triggered: both nested ICS resend despite sent log, once.
    extract = tmp_path / "2027-01-03.pdf"
    extract.write_bytes(b"%PDF-fake")
    outer = tmp_path / "2027-01-03-1000.ics"
    outer.write_text(build_block_ics(date(2027, 1, 3), 10, 0, 13, 0,
                                     title="Big Appt."))
    inner = tmp_path / "2027-01-03-1100.ics"
    inner.write_text(build_block_ics(date(2027, 1, 3), 11, 0, 12, 0,
                                     title="Small Appt."))
    # Align report UIDs with the generated ICS UIDs.
    from boox_planner_sync.sent_log import parse_ics_object
    rec[0]["appointments"] = [
        {"uid": parse_ics_object(inner.read_text())["uid"],
         "summary": "Small Appt.", "start": [11, 0], "end": [12, 0]},
        {"uid": parse_ics_object(outer.read_text())["uid"],
         "summary": "Big Appt.", "start": [10, 0], "end": [13, 0]},
    ]
    day = DayResult(date=date(2027, 1, 3), pages=[0], kinds=["day"],
                    extract_path=extract, ics_path=None, sequence=1,
                    timed_ics_paths=[outer, inner],
                    resend_reports=[])
    state = State(tmp_path / "state.json")
    log = []
    factory = lambda h, p: FakeSmtp(log)  # noqa: E731
    assert deliver_days(_cfg(), [day], smtp_factory=factory,
                        state=state) == 1
    day.resend_reports = rec
    day.sequence = 2
    assert deliver_days(_cfg(), [day], smtp_factory=factory,
                        state=state) == 1
    names = _attachments(log[-1])
    assert "2027-01-03-1000.ics" in names
    assert "2027-01-03-1100.ics" in names
    # Same sighting again: neither resends a second time.
    assert deliver_days(_cfg(), [day], smtp_factory=factory,
                        state=state) == 0

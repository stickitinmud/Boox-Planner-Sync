"""Glyph transcription tags: icon + zone position in email/ICS/OCR.

Every registered glyph except the bracket transcribes; the bracket's
slot is already in its timed ICS, so it never tags.
"""

from datetime import UTC, date, datetime

import pymupdf

from boox_planner_sync.email_delivery import (
    SmtpConfig,
    _day_from_record,
    _pending_record,
    build_message,
    glyph_lines_for_route,
    recognition_report_lines,
)
from boox_planner_sync.glyphs import (
    GLYPH_ICONS,
    GLYPH_KINDS,
    Glyph,
    HourRow,
    glyph_action_records,
    glyph_tag,
    glyph_tag_lines,
)
from boox_planner_sync.ics import build_attach_ics, build_block_ics, build_ics
from boox_planner_sync.pipeline import DayResult, process
from boox_planner_sync.state import State

JAN2 = date(2027, 1, 2)
NOW = datetime(2027, 1, 1, tzinfo=UTC)
ROW = HourRow(hour=13, minute=0, label_rect=pymupdf.Rect(40, 189, 65, 201),
              center_y=195.0, spacing=28.3)
END = HourRow(hour=15, minute=0, label_rect=pymupdf.Rect(40, 246, 65, 258),
              center_y=252.0, spacing=28.3)


def test_every_registered_glyph_except_bracket_has_icon_and_tag():
    assert set(GLYPH_ICONS) >= set(GLYPH_KINDS) - {"bracket"}
    assert "bracket" not in GLYPH_ICONS
    assert GLYPH_ICONS["envelope"] == "✉"
    for kind in GLYPH_KINDS:
        tag = glyph_tag({"glyph": kind, "zone": "margin", "hour": "1:00 PM"})
        if kind == "bracket":
            assert tag is None
        else:
            assert tag == f"{GLYPH_ICONS[kind]} {kind} [zone=margin, 1:00 PM]"


def test_tag_zone_positions():
    assert glyph_tag({"glyph": "envelope", "zone": "notes"}) == \
        "✉ envelope [zone=notes]"
    assert glyph_tag({"glyph": "circle-x", "zone": "schedule",
                      "hour": "9:30 AM"}) == "⊗ circle-x [zone=schedule, 9:30 AM]"
    assert glyph_tag({"glyph": "checked-task", "zone": "top-priorities",
                      "item": 2}) == "☑ checked-task [zone=top-priorities, item 2]"
    assert glyph_tag({"glyph": "square", "zone": "top-priorities",
                      "item": 2, "item_end": 3}) == \
        "□ square [zone=top-priorities, item 2-3]"
    # Unknown future kind still transcribes, iconless.
    assert glyph_tag({"glyph": "sparkle", "zone": "header"}) == \
        "sparkle [zone=header]"


def test_records_carry_tag_except_bracket():
    glyphs = [
        Glyph(kind="envelope", row=ROW, rects=[]),
        Glyph(kind="bracket", row=ROW, rects=[], end_row=END),
    ]
    records = glyph_action_records(glyphs, {"envelope": "email-draft",
                                            "bracket": "block-time"})
    assert records[0]["tag"] == "✉ envelope [zone=margin, 1:00 PM]"
    assert "tag" not in records[1]
    assert glyph_tag_lines(records) == ["✉ envelope [zone=margin, 1:00 PM]"]


def test_ics_descriptions_carry_glyph_tags():
    lines = ["✉ envelope [zone=margin, 1:00 PM]"]
    for text in (
        build_ics(JAN2, 0, "x.pdf", ["day"], now=NOW, glyph_lines=lines),
        build_block_ics(JAN2, 13, 0, 15, 0, now=NOW, glyph_lines=lines),
        build_attach_ics(JAN2, 13, now=NOW, glyph_lines=lines),
    ):
        unfolded = text.replace("\r\n ", "")
        assert "Glyphs:\\n✉ envelope [zone=margin\\, 1:00 PM]" in unfolded
    # No glyphs, no section.
    assert "Glyphs:" not in build_ics(JAN2, 0, "x.pdf", ["day"], now=NOW)


def _day(tmp_path, **kw):
    extract = tmp_path / "2027-01-02.pdf"
    extract.write_bytes(b"%PDF-fake")
    work = tmp_path / "2027-01-02-work.pdf"
    work.write_bytes(b"%PDF-fake")
    base = dict(
        date=JAN2, pages=[0], kinds=["day"], extract_path=extract,
        ics_path=None, sequence=1, routes=["personal", "work"],
        work_extract_path=work, work_kinds=["day"],
        glyph_tags={
            "personal": ["+ plus [zone=margin, 10:00 AM]"],
            "work": ["✉ envelope [zone=margin, 1:00 PM]"],
        },
        envelope_reports=[{
            "glyph": "envelope", "zone": "margin", "hour": "1:00 PM",
            "tag": "✉ envelope [zone=margin, 1:00 PM]",
            "position": [1, 2, 3, 4], "nearby_text": None,
            "would_trigger": "email-draft", "mode": "report",
            "triggered": False,
        }],
    )
    base.update(kw)
    return DayResult(**base)


def _config():
    return SmtpConfig(host="smtp.example.com", username="me@example.com",
                      password="x", email_to="me@example.com",
                      email_to_work="me@work.example.com")


def test_email_tags_are_route_filtered_and_not_duplicated(tmp_path):
    day = _day(tmp_path)
    personal = build_message(_config(), day, route="personal")
    plain = personal.get_body(("plain",)).get_content()
    assert "- + plus [zone=margin, 10:00 AM]" in plain
    assert "✉ envelope" not in plain  # work glyph stays out
    work = build_message(_config(), day, route="work")
    plain = work.get_body(("plain",)).get_content()
    # Envelope tag once, on its detailed line.
    assert plain.count("✉ envelope [zone=margin, 1:00 PM]") == 1
    assert "+ plus" not in plain
    ics = next(p.get_content() for p in work.iter_attachments()
               if p.get_content_type() == "text/calendar")
    assert "✉ envelope" in ics.replace("\r\n ", "")


def test_recognition_lines_fallback_from_records(tmp_path):
    day = _day(tmp_path, glyph_tags={}, envelope_reports=[],
               glyph_actions=[{"glyph": "triangle", "zone": "margin",
                               "hour": "1:00 PM", "action": "flag-followup"}])
    assert glyph_lines_for_route(day, "personal") == \
        ["△ triangle [zone=margin, 1:00 PM]"]
    assert glyph_lines_for_route(day, "work") == []  # never guess work-safe
    assert "- △ triangle [zone=margin, 1:00 PM]" in \
        recognition_report_lines(day, "personal")


def test_pending_record_roundtrips_glyph_tags(tmp_path):
    day = _day(tmp_path)
    restored = _day_from_record(_pending_record(day, route="work"))
    assert restored.glyph_tags == day.glyph_tags
    assert glyph_lines_for_route(restored, "work") == \
        ["✉ envelope [zone=margin, 1:00 PM]"]


def test_pipeline_ocr_txt_and_ics_carry_tags(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    doc = pymupdf.open(base)
    page = doc[idx["day"][JAN2]]
    # Plus in the margin beside the 10:00 row (labels at x=40).
    page.add_ink_annot([[(20, 72), (20, 86)]])
    page.add_ink_annot([[(12, 79), (28, 79)]])
    page.add_ink_annot([[(60, 79), (140, 79)]])  # writing beside it
    doc.save(new)
    doc.close()
    result = process(new, tmp_path / "out",
                     State(tmp_path / "state.json"), baseline_pdf=base,
                     ocr_enabled=False)
    (day,) = [d for d in result.days if d.date == JAN2]
    assert day.glyph_tags["personal"] == ["+ plus [zone=margin, 10:00 AM]"]
    # OCR off: the txt still transcribes the glyph sighting.
    assert day.ocr_path is not None
    assert "Glyphs:\n+ plus [zone=margin, 10:00 AM]" in \
        day.ocr_path.read_text()
    assert "+ plus [zone=margin\\, 10:00 AM]" in \
        day.ics_path.read_text().replace("\r\n ", "")

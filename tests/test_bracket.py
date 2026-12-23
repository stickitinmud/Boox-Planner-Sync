"""Corner-bracket glyph: span hours in margin = block appointment."""

from datetime import date

import pymupdf

from boox_planner_sync.glyphs import HourRow, detect_glyphs, glyph_action_records
from boox_planner_sync.ics import build_block_ics

ROWS = [
    HourRow(
        hour=h,
        minute=0,
        label_rect=pymupdf.Rect(39.8, y - 6, 65.2, y + 6),
        center_y=y,
        spacing=28.3,
    )
    for h, y in [(15, 251.6), (16, 280.0), (17, 308.3), (18, 336.6), (19, 365.0)]
]


def test_bracket_4_to_6_pm_with_caps():
    rects = [
        pymupdf.Rect(14, 280, 16.5, 336.6),  # vertical 4 PM -> 6 PM
        pymupdf.Rect(14, 279, 30, 281),  # top cap
        pymupdf.Rect(14, 335.6, 30, 337.6),  # bottom cap
    ]
    glyphs = detect_glyphs(rects, ROWS)
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "4:00 PM", "6:00 PM")
    ]
    assert glyph_action_records(glyphs, {"bracket": "block-time"}) == [
        {
            "glyph": "bracket",
            "hour": "4:00 PM",
            "action": "block-time",
            "end_hour": "6:00 PM",
            "zone": "margin",
        }
    ]


def test_bracket_no_caps_and_short_vertical_not_bracket():
    glyphs = detect_glyphs([pymupdf.Rect(14, 280, 16.5, 336.6)], ROWS)
    assert [g.kind for g in glyphs] == ["bracket"]
    short = detect_glyphs([pymupdf.Rect(14, 272, 16.5, 288)], ROWS)  # plus vertical size
    assert all(g.kind != "bracket" for g in short)


def test_block_ics_times_and_uid():
    text = build_block_ics(date(2027, 1, 2), 16, 0, 18, 0, sequence=3)
    assert "UID:planner-2027-01-02-1600@boox-planner-sync" in text
    assert "DTSTART:20270102T160000" in text
    assert "DTEND:20270102T180000" in text
    assert "4:00 PM-6:00 PM" in text


def test_block_ics_title_and_description_lines():
    text = build_block_ics(
        date(2027, 1, 2),
        16,
        0,
        18,
        0,
        title="Dentist, checkup",
        description_lines=["Bring card", "Ask about crown"],
    )
    unfolded = text.replace("\r\n ", "")
    assert "SUMMARY:Dentist\\, checkup" in unfolded
    assert "Bring card\\nAsk about crown" in unfolded
    assert "Planner block" not in unfolded


def _add_bracket_and_writing(src, dst, page_number):
    """Variant A: bracket spanning 10:00-11:00 rows, writing at 10:00."""
    doc = pymupdf.open(src)
    page = doc[page_number]
    page.add_ink_annot([[(14, 70), (14, 110)]])  # bracket vertical
    page.add_ink_annot([[(14, 70), (30, 70)]])  # top cap
    page.add_ink_annot([[(14, 110), (30, 110)]])  # bottom cap
    page.add_ink_annot([[(85, 79), (150, 82)]])  # 10:00 writing
    doc.save(dst)
    doc.close()


def test_pipeline_bracket_title_from_fake_ocr(variant_a, tmp_path):
    from boox_planner_sync.pipeline import process
    from boox_planner_sync.state import State

    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_bracket_and_writing(base, new, idx["day"][date(2027, 1, 2)])
    calls = []

    def fake_ocr(png):
        calls.append(png)
        return "Team sync"

    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=fake_ocr,
    )
    day = result.days[0]
    assert len(day.timed_ics_paths) == 1
    text = day.timed_ics_paths[0].read_text().replace("\r\n ", "")
    assert "SUMMARY:Team sync" in text
    assert "DTSTART:20270102T100000" in text
    assert "DTEND:20270102T110000" in text
    assert calls  # bracket row was OCR'd


def test_pipeline_bracket_ocr_failure_generic_summary(variant_a, tmp_path):
    from boox_planner_sync.pipeline import process
    from boox_planner_sync.state import State

    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_bracket_and_writing(base, new, idx["day"][date(2027, 1, 2)])

    def broken_ocr(png):
        raise RuntimeError("engine exploded")

    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=broken_ocr,
    )
    text = result.days[0].timed_ics_paths[0].read_text().replace("\r\n ", "")
    assert "SUMMARY:Planner block - 2027-01-02 10:00 AM-11:00 AM" in text


ROWS_LUNCH = [
    HourRow(
        hour=h,
        minute=0,
        label_rect=pymupdf.Rect(39.8, y - 6, 65.2, y + 6),
        center_y=y,
        spacing=28.3,
    )
    for h, y in [(12, 166.6), (13, 195.0), (14, 223.3), (16, 280.0), (18, 336.6)]
]


def test_single_hour_bracket_12_to_1_lunch():
    rects = [
        pymupdf.Rect(14, 166.6, 16.5, 195.0),  # vertical 12 PM -> 1 PM, ~1 spacing
        pymupdf.Rect(14, 165.6, 30, 167.6),  # top cap
        pymupdf.Rect(14, 194.0, 30, 196.0),  # bottom cap
    ]
    glyphs = detect_glyphs(rects, ROWS_LUNCH)
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "12:00 PM", "1:00 PM")
    ]


def test_single_hour_vertical_without_both_caps_not_bracket():
    vertical = pymupdf.Rect(14, 166.6, 16.5, 195.0)
    top_only = [vertical, pymupdf.Rect(14, 165.6, 30, 167.6)]
    assert all(g.kind != "bracket" for g in detect_glyphs(top_only, ROWS_LUNCH))
    assert all(g.kind != "bracket" for g in detect_glyphs([vertical], ROWS_LUNCH))


def test_plus_and_minus_not_single_hour_bracket():
    plus = [pymupdf.Rect(19, 188, 21, 202), pymupdf.Rect(12, 194, 28, 196)]
    assert [(g.kind, g.row.display) for g in detect_glyphs(plus, ROWS_LUNCH)] == [
        ("plus", "1:00 PM")
    ]
    minus = [pymupdf.Rect(14, 165.7, 30, 167.7)]
    assert [(g.kind, g.row.display) for g in detect_glyphs(minus, ROWS_LUNCH)] == [
        ("minus", "12:00 PM")
    ]

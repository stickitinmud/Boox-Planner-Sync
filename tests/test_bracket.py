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
        {"glyph": "bracket", "hour": "4:00 PM", "action": "block-time", "end_hour": "6:00 PM"}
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

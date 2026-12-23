"""Real-device regressions: one-stroke brackets, segmented spines,
one-stroke triangle vs square, glyph-dump output."""

import pymupdf

from boox_planner_sync.glyphs import HourRow, detect_glyphs, glyph_dump

ROWS = [
    HourRow(
        hour=h,
        minute=0,
        label_rect=pymupdf.Rect(39.8, y - 6, 65.2, y + 6),
        center_y=y,
        spacing=28.3,
    )
    for h, y in [
        (11, 138.4),
        (12, 166.6),
        (13, 195.0),
        (14, 223.3),
        (15, 251.6),
        (16, 280.0),
        (17, 308.3),
        (18, 336.6),
    ]
]


def _bracket_points(x0, y0, x1, y1):
    # One-stroke ``[``: top cap right-to-left, spine down, bottom cap.
    return [
        (x1, y0),
        ((x0 + x1) / 2, y0 + 1),
        (x0, y0 + 2),
        (x0 + 1, (y0 + y1) / 2),
        (x0, y1 - 2),
        ((x0 + x1) / 2, y1 - 1),
        (x1, y1),
    ]


def test_one_stroke_bracket_single_hour_lunch():
    rect = pymupdf.Rect(24, 166.6, 52, 195.0)  # caps over the label
    glyphs = detect_glyphs([rect], ROWS, strokes=[_bracket_points(24, 166.6, 52, 195.0)])
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "12:00 PM", "1:00 PM")
    ]


def test_one_stroke_bracket_two_hours_and_rect_only():
    rect = pymupdf.Rect(22, 280.0, 48, 336.6)
    with_points = detect_glyphs([rect], ROWS, strokes=[_bracket_points(22, 280.0, 48, 336.6)])
    assert [(g.kind, g.row.display, g.end_row.display) for g in with_points] == [
        ("bracket", "4:00 PM", "6:00 PM")
    ]
    rect_only = detect_glyphs([pymupdf.Rect(22, 280.0, 48, 336.6)], ROWS)
    assert [g.kind for g in rect_only] == ["bracket"]


def test_one_stroke_box_is_not_bracket():
    rect = pymupdf.Rect(22, 280.0, 48, 336.6)
    box_points = [(22, 280), (48, 280), (48, 336.6), (22, 336.6), (22, 280)]
    glyphs = detect_glyphs([rect], ROWS, strokes=[box_points])
    assert all(g.kind != "bracket" for g in glyphs)


def test_segmented_bracket_spine_merges():
    rects = [
        pymupdf.Rect(14, 280.0, 16.5, 300.0),
        pymupdf.Rect(15, 306.0, 17.5, 336.6),
        pymupdf.Rect(14, 279.0, 30, 281.0),
        pymupdf.Rect(14, 335.6, 30, 337.6),
    ]
    glyphs = detect_glyphs(rects, ROWS)
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "4:00 PM", "6:00 PM")
    ]


def test_one_stroke_triangle_not_square():
    rect = pymupdf.Rect(10, 242.0, 30, 260.0)  # around 3 PM row
    points = [(20, 242), (30, 260), (10, 260), (20, 242)]
    glyphs = detect_glyphs([rect], ROWS, strokes=[points])
    assert [(g.kind, g.row.display) for g in glyphs] == [("triangle", "3:00 PM")]


def test_one_stroke_square_still_square():
    rect = pymupdf.Rect(10, 128.0, 30, 148.0)  # around 11 AM row
    points = [(10, 128), (30, 128), (30, 148), (10, 148), (10, 128)]
    glyphs = detect_glyphs([rect], ROWS, strokes=[points])
    assert [(g.kind, g.row.display) for g in glyphs] == [("square", "11:00 AM")]


def test_glyph_dump_lines(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=442.2, height=592.44)
    for row in ROWS:
        page.insert_text((39.8, row.center_y + 4), row.display.replace(":00", ""))
    annot = page.add_ink_annot([[(14, 280), (14, 336.6)]])
    annot.update()
    path = tmp_path / "planner.pdf"
    doc.save(path)
    with pymupdf.open(path) as reopened:
        lines = glyph_dump(reopened[0])
    assert lines[0].startswith("rows=8 margin_x=")
    assert any("margin=yes" in line and "claimed=bracket@" in line for line in lines)

"""Wave 3: Sean's Jan 1 test page + Shape Perfection tolerance.

Geometry approximating the screenshot: square margin 11 AM, bracket
1-2 PM, triangle margin 3 PM, big box around 5 PM label+text.
Rows: label x 39.8-65.2, spacing 28.3, centers as calibrated.
"""

import pymupdf

from boox_planner_sync.glyphs import HourRow, detect_glyphs, parse_glyph_actions

CENTERS = {11: 138.4, 12: 166.6, 13: 195.0, 14: 223.3, 15: 251.6, 16: 280.0, 17: 308.3, 18: 336.6}
ROWS = [
    HourRow(
        hour=h,
        minute=0,
        label_rect=pymupdf.Rect(39.8, c - 6, 65.2, c + 6),
        center_y=c,
        spacing=28.3,
    )
    for h, c in CENTERS.items()
]
R = pymupdf.Rect


def kinds(glyphs):
    return {(g.kind, g.row.display) for g in glyphs}


def test_sean_test_page_all_four():
    rects = [
        R(8, 128, 28, 149),  # square margin 11 AM
        R(30, 181, 33, 210),  # bracket vertical 1-2 PM
        R(30, 179, 48, 182),  # bracket top cap
        R(30, 208, 46, 211),  # bracket bottom cap
        R(8, 262, 30, 265),  # triangle base 3 PM
        R(8, 240, 19, 263),  # triangle left diagonal
        R(19, 240, 30, 263),  # triangle right diagonal
        R(28, 292, 235, 326),  # box around 5 PM label+Testing
    ]
    glyphs = detect_glyphs(rects, ROWS)
    assert kinds(glyphs) == {
        ("square", "11:00 AM"),
        ("bracket", "1:00 PM"),
        ("triangle", "3:00 PM"),
        ("box-around", "5:00 PM"),
    }
    bracket = next(g for g in glyphs if g.kind == "bracket")
    assert bracket.end_row.display == "2:00 PM"


def test_box_frame_strokes():
    rects = [R(28, 292, 235, 295), R(28, 323, 235, 326), R(28, 292, 31, 326), R(232, 292, 235, 326)]
    assert kinds(detect_glyphs(rects, ROWS)) == {("box-around", "5:00 PM")}


def test_box_false_positives():
    # Long underline only; box missing bottom; margin envelope-size rect.
    assert detect_glyphs([R(28, 320, 235, 323)], ROWS) == []
    rects = [R(28, 292, 235, 295), R(28, 292, 31, 326), R(232, 292, 235, 326)]
    assert detect_glyphs(rects, ROWS) == []
    assert ("box-around", "5:00 PM") not in kinds(detect_glyphs([R(5, 298, 35, 318)], ROWS))


def _closed(rect):
    return [
        (rect.x0, rect.y0),
        (rect.x1, rect.y0),
        (rect.x1, rect.y1),
        (rect.x0, rect.y1),
        (rect.x0, rect.y0),
    ]


def test_perfected_single_closed_strokes():
    square, box = R(8, 128, 28, 149), R(28, 292, 235, 326)
    tri = R(8, 240, 30, 263)
    tri_pts = [(19, 240), (30, 263), (8, 263), (19, 240)]
    glyphs = detect_glyphs(
        [square, tri, box], ROWS, strokes=[_closed(square), tri_pts, _closed(box)]
    )
    assert kinds(glyphs) == {
        ("square", "11:00 AM"),
        ("triangle", "3:00 PM"),
        ("box-around", "5:00 PM"),
    }


def test_perfected_square_frame_and_rect_only():
    # 4-stroke square frame claims parts (no minus leak).
    rects = [R(8, 128, 28, 131), R(8, 146, 28, 149), R(8, 128, 11, 149), R(25, 128, 28, 149)]
    assert kinds(detect_glyphs(rects, ROWS)) == {("square", "11:00 AM")}
    # Rect-only perfected triangle reads as square (documented limit).
    assert kinds(detect_glyphs([R(8, 240, 30, 263)], ROWS)) == {("square", "3:00 PM")}


def test_box_action_record_only_configurable():
    assert parse_glyph_actions(None)["box-around"] == "none"
    assert parse_glyph_actions("box-around=flag-followup")["box-around"] == "flag-followup"

"""Multiple brackets on one day: separate, duplicate, overlapping, nested.

Choice under test (see ``_find_brackets``): distinct spans are all
recorded, including overlapping/nested ones; identical start/end
spans dedupe to a single bracket.
"""

import pymupdf

from boox_planner_sync.glyphs import HourRow, detect_glyphs, glyph_action_records

# Same geometry as test_bracket.py, extended two rows each way.
ROWS = [
    HourRow(
        hour=h,
        minute=0,
        label_rect=pymupdf.Rect(39.8, y - 6, 65.2, y + 6),
        center_y=y,
        spacing=28.3,
    )
    for h, y in [
        (14, 223.3),
        (15, 251.6),
        (16, 280.0),
        (17, 308.3),
        (18, 336.6),
        (19, 365.0),
        (20, 393.3),
    ]
]
Y = {row.hour: row.center_y for row in ROWS}


def bracket(x, start_hour, end_hour, caps=True, cap_width=16):
    """Vertical at *x* spanning the two hour rows, with optional caps."""
    y0, y1 = Y[start_hour], Y[end_hour]
    rects = [pymupdf.Rect(x, y0, x + 2.5, y1)]
    if caps:
        rects.append(pymupdf.Rect(x, y0 - 1, x + cap_width, y0 + 1))
        rects.append(pymupdf.Rect(x, y1 - 1, x + cap_width, y1 + 1))
    return rects


def spans(glyphs):
    return [(g.kind, g.row.display, g.end_row.display if g.end_row else None) for g in glyphs]


def test_two_separate_brackets_two_glyphs():
    rects = bracket(10, 15, 17) + bracket(10, 18, 20)
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [
        ("bracket", "3:00 PM", "5:00 PM"),
        ("bracket", "6:00 PM", "8:00 PM"),
    ]
    # Caps belong to their brackets, none leak as minus glyphs.
    assert [len(g.rects) for g in glyphs] == [3, 3]
    assert glyph_action_records(glyphs, {"bracket": "block-time"}) == [
        {
            "glyph": "bracket",
            "hour": "3:00 PM",
            "action": "block-time",
            "end_hour": "5:00 PM",
            "zone": "margin",
        },
        {
            "glyph": "bracket",
            "hour": "6:00 PM",
            "action": "block-time",
            "end_hour": "8:00 PM",
            "zone": "margin",
        },
    ]


def test_two_brackets_order_independent_of_annotation_order():
    rects = bracket(10, 15, 17) + bracket(10, 18, 20)
    forward = spans(detect_glyphs(rects, ROWS))
    backward = spans(detect_glyphs(list(reversed(rects)), ROWS))
    assert forward == backward


def test_double_drawn_bracket_dedupes_to_one():
    # Retraced vertical a few points right, caps redrawn too.
    rects = bracket(14, 16, 18) + bracket(17.5, 16, 18)
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [("bracket", "4:00 PM", "6:00 PM")]
    # Leftmost vertical kept; both cap pairs consumed, no stray minus.
    assert glyphs[0].rects[0].x0 == 14
    assert len(glyphs[0].rects) == 5


def test_identical_span_far_apart_still_dedupes():
    # Same start/end rows = same block, wherever in the margin drawn.
    rects = bracket(6, 16, 18, cap_width=14) + bracket(28, 16, 18, cap_width=10)
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [("bracket", "4:00 PM", "6:00 PM")]
    assert glyphs[0].rects[0].x0 == 6
    assert len(glyphs[0].rects) == 5  # far caps consumed via their own vertical


def test_overlapping_brackets_both_recorded():
    rects = bracket(8, 15, 18, cap_width=14) + bracket(20, 16, 19, cap_width=16)
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [
        ("bracket", "3:00 PM", "6:00 PM"),
        ("bracket", "4:00 PM", "7:00 PM"),
    ]
    assert [len(g.rects) for g in glyphs] == [3, 3]


def test_nested_brackets_both_recorded():
    rects = bracket(8, 15, 19, cap_width=14) + bracket(20, 16, 18, cap_width=16)
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [
        ("bracket", "3:00 PM", "7:00 PM"),
        ("bracket", "4:00 PM", "6:00 PM"),
    ]
    assert [len(g.rects) for g in glyphs] == [3, 3]


def test_nested_same_start_caps_go_to_own_bracket():
    # Both top caps sit at the 4 PM height; each must land on the
    # bracket whose vertical it starts at, not the first one seen.
    rects = bracket(8, 16, 20, cap_width=16) + bracket(20, 16, 18, cap_width=16)
    glyphs = detect_glyphs(rects, ROWS)
    # Same start: shortest first, regardless of annotation order.
    assert spans(glyphs) == [
        ("bracket", "4:00 PM", "6:00 PM"),
        ("bracket", "4:00 PM", "8:00 PM"),
    ]
    assert spans(detect_glyphs(list(reversed(rects)), ROWS)) == spans(glyphs)
    for glyph in glyphs:
        vertical, caps = glyph.rects[0], glyph.rects[1:]
        assert len(caps) == 2
        assert all(cap.x0 == vertical.x0 for cap in caps)


def test_nested_same_end_both_recorded():
    rects = bracket(8, 15, 19, cap_width=14) + bracket(20, 17, 19, cap_width=16)
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [
        ("bracket", "3:00 PM", "7:00 PM"),
        ("bracket", "5:00 PM", "7:00 PM"),
    ]


def test_minus_far_from_bracket_vertical_not_stolen_as_cap():
    # A minus at the bracket's top height but well clear of its
    # vertical in x is a minus, not a cap.
    rects = bracket(6, 16, 18, cap_width=14)
    rects.append(pymupdf.Rect(28, Y[16] - 1, 38, Y[16] + 1))
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [
        ("bracket", "4:00 PM", "6:00 PM"),
        ("minus", "4:00 PM", None),
    ]


def test_many_brackets_mixed_never_crashes_and_dedupes():
    rects = (
        bracket(8, 14, 17, cap_width=14)  # outer-ish 2-5 PM
        + bracket(20, 15, 18, cap_width=16)  # overlapping 3-6 PM
        + bracket(23.5, 15, 18, cap_width=14)  # retrace of the 3-6 PM
        + bracket(8, 19, 20, caps=False)  # too short: not a bracket
        + bracket(10, 18, 20, cap_width=14)  # separate 6-8 PM
    )
    glyphs = detect_glyphs(rects, ROWS)
    assert spans(glyphs) == [
        ("bracket", "2:00 PM", "5:00 PM"),
        ("bracket", "3:00 PM", "6:00 PM"),
        ("bracket", "6:00 PM", "8:00 PM"),
    ]

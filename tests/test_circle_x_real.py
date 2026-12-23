"""Circled-X as actually drawn (Jan 11/12 extracts): slanted loop
with a tail, clipped by the left page edge, X overshooting the
loop, sitting left of a bracket -- and an earlier one overlapping
the writing edge. All were missed and routed personal.

Geometry approximated from the flattened extracts: loop roughly
x 4-24, y 185-212 beside the 1 PM bracket (spine x~33, caps to
x~62); X arms overshoot to y 180 / 214 and past the loop sides.
"""

import math

import pymupdf

from boox_planner_sync.glyphs import HourRow, detect_glyphs

ROWS = [
    HourRow(
        h,
        0,
        pymupdf.Rect(39.8, 53.3 + (h - 8) * 28.3 - 5, 65.2, 53.3 + (h - 8) * 28.3 + 5),
        53.3 + (h - 8) * 28.3,
        28.3,
    )
    for h in range(8, 21)
]
# 1 PM row centre_y = 53.3 + 5*28.3 = 194.8


def rect_of(pts):
    return pymupdf.Rect(
        min(p[0] for p in pts),
        min(p[1] for p in pts),
        max(p[0] for p in pts),
        max(p[1] for p in pts),
    )


def loop(cx, cy, rx, ry, rot=-0.35, tail=True, clip_x=None):
    """Slanted ellipse loop; tail = stroke overshoots past the start
    and crosses near the top, as drawn. clip_x simulates the page
    edge cutting the stroke (vertices beyond it never land)."""
    pts = []
    start = -0.6
    for i in range(41):
        a = start + (2 * math.pi + (0.9 if tail else 0.0)) * i / 40
        x, y = rx * math.cos(a), ry * math.sin(a)
        pts.append(
            (
                cx + x * math.cos(rot) - y * math.sin(rot),
                cy + x * math.sin(rot) + y * math.cos(rot),
            )
        )
    if clip_x is not None:
        pts = [(max(x, clip_x), y) for x, y in pts]
    return pts


def kinds(strokes):
    rects = [rect_of(s) for s in strokes]
    return [(g.kind, g.row.hour) for g in detect_glyphs(rects, ROWS, strokes=strokes)]


BRACKET = (
    [(62, 182), (45, 181), (34, 182)]
    + [(33, y) for y in range(186, 212, 4)]
    + [(34, 214), (45, 215), (62, 214)]
)
WRITING = [(80, 196), (88, 186), (94, 198), (102, 188), (110, 197), (125, 190), (140, 196)]


def test_jan12_clipped_loop_overshoot_x_left_of_bracket():
    strokes = [
        loop(12, 197, 12, 15, clip_x=0.5),
        [(17, 180), (2, 205)],  # X arm overshoots top and left edge
        [(3, 186), (24, 211)],
        BRACKET,
        WRITING,
    ]
    assert sorted(kinds(strokes)) == [("bracket", 13), ("circle-x", 13)]


def test_jan11_loop_left_of_bracket():
    strokes = [
        loop(15, 199, 10, 14, rot=-0.3),
        [(20, 185), (6, 211)],
        [(7, 188), (25, 214)],  # overshoots below the loop
        [(70, 184), (38, 182), (34, 200), (36, 220), (75, 221)],
        WRITING,
    ]
    assert ("circle-x", 13) in kinds(strokes)


def test_circle_x_overlapping_writing_edge():
    # Earlier miss: glyph drawn over the label/writing boundary.
    strokes = [
        loop(74, 197, 11, 13, rot=-0.2),
        [(82, 182), (64, 210)],
        [(65, 185), (85, 208)],
        WRITING,
    ]
    assert kinds(strokes) == [("circle-x", 13)]


def test_empty_loop_in_writing_is_not_routing():
    # A handwritten 'o'/'a' loop must never route personal.
    assert kinds([loop(80, 197, 9, 11), WRITING]) == []


def test_x_in_one_stroke_and_attached_to_loop():
    one_stroke_x = [(4, 184), (24, 210), (24, 184), (4, 210)]
    assert kinds([loop(14, 197, 11, 14), one_stroke_x]) == [("circle-x", 13)]
    attached = loop(14, 197, 11, 14) + [(4, 184), (24, 211)]
    assert kinds([attached, [(22, 184), (5, 209)]]) == [("circle-x", 13)]


def test_empty_circle_margin_still_personal_glyph():
    assert sorted(kinds([loop(18, 195, 10, 12), BRACKET])) == [("bracket", 13), ("circle", 13)]


def test_no_false_positives():
    # Plus in the margin.
    plus = [[(18, 184), (18, 206)], [(8, 195), (28, 195)]]
    assert kinds(plus) == [("plus", 13)]
    # Square outline + diagonal (checkbox with a slash) is not circle-x.
    square = [(8, 185), (28, 185), (28, 205), (8, 205), (8, 185)]
    assert "circle-x" not in [k for k, _ in kinds([square, [(8, 185), (28, 205)]])]
    # Triangle + base.
    triangle = [[(18, 184), (28, 206), (8, 206), (18, 184)]]
    assert kinds(triangle) == [("triangle", 13)]
    # Bracket alone, box-around alone.
    assert kinds([BRACKET]) == [("bracket", 13)]
    box = [(30, 182), (150, 182), (150, 208), (30, 208), (30, 182)]
    assert kinds([box, WRITING]) == [("box-around", 13)]
    # Handwriting with a crossed t near a loop letter: no long
    # diagonal pair crossing at the loop centre.
    word = [
        loop(84, 197, 8, 10),
        [(98, 184), (98, 206)],
        [(90, 192), (106, 190)],
        WRITING,
    ]
    assert "circle-x" not in [k for k, _ in kinds(word)]
    # Loop with only one diagonal is an empty circle, not circle-x.
    assert kinds([loop(14, 197, 11, 14), [(4, 184), (24, 210)]]) == [("circle", 13)]

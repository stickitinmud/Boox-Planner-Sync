"""Median hour-row map over all day pages + quarter-hour brackets."""

import math

import pymupdf

from boox_planner_sync.glyphs import (
    HourRow,
    derive_hour_row_map,
    detect_glyphs,
    hour_rows_from_map,
    parse_time_labels,
    snap_to_quarter_hour,
)
from boox_planner_sync.pagemap import PROFILE_VERSION, derive_planner_profile
from boox_planner_sync.state import State

ROWS = [
    HourRow(h, 0, pymupdf.Rect(39.8, y - 6, 65.2, y + 6), y, 28.3)
    for h, y in [(15, 251.6), (16, 280.0), (17, 308.3), (18, 336.6), (19, 365.0)]
]


def _day(doc, labels):
    page = doc.new_page(width=442, height=592)
    for text, y in labels:
        page.insert_text((40, y), text, fontsize=8)
    return page


def test_median_map_over_all_day_pages_and_fallback_fills_obscured():
    doc = pymupdf.open()
    for shift in (0, 0, 10):  # one outlier page must not move the median
        _day(doc, [("8 AM", 53 + shift), ("4 PM", 280 + shift), ("8 PM", 393 + shift)])
    row_map = derive_hour_row_map(doc, [0, 1, 2])
    assert [(r["hour"], r["samples"]) for r in row_map] == [(8, 3), (16, 3), (20, 3)]
    assert row_map[1]["center_y"] < 285  # median, not the +10 outlier

    # Page with the 4 PM label missing/obscured: fallback fills it.
    page = _day(doc, [("8 AM", 53), ("8 PM", 393)])
    rows = parse_time_labels(page, fallback=hour_rows_from_map(row_map))
    assert [r.display for r in rows] == ["8:00 AM", "4:00 PM", "8:00 PM"]
    # No labels at all + explicit map (known day page): full map.
    blank = doc.new_page(width=442, height=592)
    assert len(parse_time_labels(blank, fallback=hour_rows_from_map(row_map))) == 3
    assert parse_time_labels(blank) == []


def test_profile_caches_hour_rows(variant_a):
    base, _idx = variant_a
    with pymupdf.open(base) as doc:
        profile = derive_planner_profile(doc)
    assert profile["hour_rows"]
    assert all(r["samples"] == profile["day_count"] for r in profile["hour_rows"])
    assert profile["profile_version"] == PROFILE_VERSION


def test_stale_cached_profile_without_hour_rows_rederives(tmp_path):
    state = State(tmp_path / "state.json")
    state.data["fingerprint"] = "fp"
    # Pre-v2 cache: matching fingerprint, no version, no hour_rows.
    state.store_profile({"fingerprint": "fp"})
    assert state.cached_profile("fp") is None
    # Versioned but hour_rows stripped: still stale.
    state.store_profile({"fingerprint": "fp", "profile_version": PROFILE_VERSION})
    assert state.cached_profile("fp") is None
    # Current shape: served from cache.
    fresh = {"fingerprint": "fp", "profile_version": PROFILE_VERSION, "hour_rows": []}
    state.store_profile(fresh)
    assert state.cached_profile("fp") == fresh


def test_snap_to_quarter_hour_deadband():
    assert snap_to_quarter_hour(16 * 60 + 10) == 16 * 60
    assert snap_to_quarter_hour(16 * 60 + 30) == 16 * 60 + 30
    assert snap_to_quarter_hour(17 * 60 + 45) == 17 * 60 + 45
    assert snap_to_quarter_hour(17 * 60 + 50) == 18 * 60


def test_long_bracket_half_hour_rounded_endpoints():
    # Measured 4:30 PM to ~5:45 PM rounds to 4:30-5:30 PM at the
    # default 30-minute increment (Sean, 2026-12-24: no quarters).
    y0, y1 = 294.15 - 10, 329.5 - 10  # caps above the quarter heights
    rects = [
        pymupdf.Rect(14, y0, 16.5, y1),
        pymupdf.Rect(14, y0 - 1, 30, y0 + 1),
        pymupdf.Rect(14, y1 - 1, 30, y1 + 1),
    ]
    glyphs = detect_glyphs(rects, ROWS)
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "4:30 PM", "5:30 PM")
    ]


def test_tight_bracket_keeps_row_snapping():
    # Small tight 3-4 PM bracket: caps enclose the row, no minutes.
    rects = [pymupdf.Rect(30, 245, 42, 262)]
    points = [(40, 245), (30, 245), (30, 254), (30, 262), (42, 262)]
    glyphs = detect_glyphs(rects, ROWS, strokes=[points])
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "3:00 PM", "4:00 PM")
    ]


# Right-hand months-on-side dailycal, measured on the real file:
# printed 8 AM-8 PM, label x0 44.04, 8 AM centre 62.87, spacing
# 28.35; the gutter left of the labels is where the bracket lives.
# May/August pages print the whole schedule 2.36 pt higher.
RH_SPACING = 28.35


def _rh_rows(shift=0.0):
    return [
        HourRow(
            8 + i,
            0,
            pymupdf.Rect(
                44.04, 62.87 + shift + i * RH_SPACING - 6, 69.0, 62.87 + shift + i * RH_SPACING + 6
            ),
            62.87 + shift + i * RH_SPACING,
            RH_SPACING,
        )
        for i in range(13)
    ]


def _rh_bracket(rows, start_min, end_min):
    def cap_y(minutes):
        centre = rows[0].center_y + (minutes - 480) / 60 * RH_SPACING
        return centre - 0.35 * RH_SPACING  # caps sit above the row

    y0, y1 = cap_y(start_min), cap_y(end_min)
    rects = [
        pymupdf.Rect(30, y0, 32.5, y1),
        pymupdf.Rect(30, y0 - 1, 46, y0 + 1),
        pymupdf.Rect(30, y1 - 1, 46, y1 + 1),
    ]
    return [
        (g.kind, g.row.display, g.end_row.display if g.end_row else None)
        for g in detect_glyphs(rects, rows)
    ]


def test_bracket_extrapolates_730am_to_10pm_right_hand_gutter():
    rows = _rh_rows()
    assert _rh_bracket(rows, 450, 540) == [("bracket", "7:30 AM", "9:00 AM")]
    assert _rh_bracket(rows, 480, 1275) == [("bracket", "8:00 AM", "9:30 PM")]  # 9:15 measured rounds to half hour
    assert _rh_bracket(rows, 480, 1290) == [("bracket", "8:00 AM", "9:30 PM")]
    assert _rh_bracket(rows, 480, 1320) == [("bracket", "8:00 AM", "10:00 PM")]
    assert _rh_bracket(rows, 450, 1320) == [("bracket", "7:30 AM", "10:00 PM")]
    # Tight extrapolated brackets too, not just long ones.
    assert _rh_bracket(rows, 450, 510) == [("bracket", "7:30 AM", "8:30 AM")]
    assert _rh_bracket(rows, 1260, 1320) == [("bracket", "9:00 PM", "10:00 PM")]


def test_bracket_extrapolation_window_is_bounded():
    rows = _rh_rows()
    assert _rh_bracket(rows, 435, 540) == []  # 7:15 AM: before window
    assert _rh_bracket(rows, 420, 540) == []  # 7:00 AM
    assert _rh_bracket(rows, 480, 1335) == []  # 10:15 PM: past window
    assert _rh_bracket(rows, 480, 1350) == []  # 10:30 PM


def test_bracket_extrapolation_may_august_shift_per_page():
    # Same ink geometry relative to the shifted printed rows must
    # read the same times; the shift is per-page, not median-map.
    rows = _rh_rows(shift=-2.36)
    assert _rh_bracket(rows, 450, 1320) == [("bracket", "7:30 AM", "10:00 PM")]
    assert _rh_bracket(rows, 480, 1290) == [("bracket", "8:00 AM", "9:30 PM")]


def test_fallback_rows_align_to_shifted_page():
    # May page (labels 2.36 pt up) with 8 PM obscured: the median-map
    # fallback row must inherit the page shift, not sit 5 min low.
    doc = pymupdf.open()
    texts = ["8 AM", "9 AM", "10 AM", "11 AM", "12 PM"] + [f"{h} PM" for h in range(1, 8)]
    labels = [(text, 62.87 - 2.36 + i * RH_SPACING) for i, text in enumerate(texts)]
    page = _day(doc, labels)  # 8 PM label missing/obscured
    rows = parse_time_labels(page, fallback=_rh_rows())
    assert [r.display for r in rows][-1] == "8:00 PM"
    # Filled row sits exactly one spacing below the page's 7 PM row.
    assert abs(rows[-1].center_y - (rows[-2].center_y + RH_SPACING)) < 0.6
    # And a bracket to 10 PM against those rows still snaps exact.
    assert _rh_bracket(rows, 480, 1320) == [("bracket", "8:00 AM", "10:00 PM")]


def test_circled_x_beside_extrapolated_bracket():
    rows = _rh_rows()
    centre = lambda minutes: rows[0].center_y + (minutes - 480) / 60 * RH_SPACING  # noqa: E731
    y0, y1 = centre(480) - 0.35 * RH_SPACING, centre(1320) - 0.35 * RH_SPACING
    rects = [
        pymupdf.Rect(40, y0, 42.5, y1),
        pymupdf.Rect(40, y0 - 1, 56, y0 + 1),
        pymupdf.Rect(40, y1 - 1, 56, y1 + 1),
    ]
    strokes = [None, None, None]
    cx, cy, r = 33, centre(1290), 7  # circled-X at 9:30 PM
    loop = [
        (cx + r * math.cos(a), cy + r * math.sin(a)) for a in (i * math.pi / 8 for i in range(17))
    ]
    for pts in (loop, [(cx - 5, cy - 5), (cx + 5, cy + 5)], [(cx - 5, cy + 5), (cx + 5, cy - 5)]):
        rects.append(
            pymupdf.Rect(
                min(x for x, _ in pts),
                min(y for _, y in pts),
                max(x for x, _ in pts),
                max(y for _, y in pts),
            )
        )
        strokes.append(pts)
    glyphs = detect_glyphs(rects, rows, strokes=strokes)
    assert [(g.kind, g.row.display) for g in glyphs] == [
        ("bracket", "8:00 AM"),
        ("circle-x", "9:30 PM"),
    ]
    assert glyphs[0].end_row.display == "10:00 PM"

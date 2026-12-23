"""Median hour-row map over all day pages + quarter-hour brackets."""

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


def test_long_bracket_quarter_hour_endpoints():
    # 4:30 PM (midpoint 4-5) to 5:45 PM, tall vertical with caps.
    y0, y1 = 294.15 - 10, 329.5 - 10  # caps above the quarter heights
    rects = [
        pymupdf.Rect(14, y0, 16.5, y1),
        pymupdf.Rect(14, y0 - 1, 30, y0 + 1),
        pymupdf.Rect(14, y1 - 1, 30, y1 + 1),
    ]
    glyphs = detect_glyphs(rects, ROWS)
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "4:30 PM", "5:45 PM")
    ]


def test_tight_bracket_keeps_row_snapping():
    # Small tight 3-4 PM bracket: caps enclose the row, no minutes.
    rects = [pymupdf.Rect(30, 245, 42, 262)]
    points = [(40, 245), (30, 245), (30, 254), (30, 262), (42, 262)]
    glyphs = detect_glyphs(rects, ROWS, strokes=[points])
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "3:00 PM", "4:00 PM")
    ]

"""Generic glyph framework: registry, action-keyed behavior."""

import pymupdf

from boox_planner_sync.glyphs import (
    DEFAULT_GLYPH_ACTIONS,
    DETECTORS,
    Glyph,
    GlyphDetector,
    HourRow,
    glyph_action_records,
    parse_glyph_actions,
    register_detector,
)

ROW = HourRow(
    hour=13, minute=0, label_rect=pymupdf.Rect(39.8, 189, 65.2, 201), center_y=195.0, spacing=28.3
)


def test_registry_defaults_match_actions():
    assert set(DETECTORS) == {
        "plus",
        "minus",
        "triangle",
        "square",
        "bracket",
        "envelope",
        "box-around",
        "checked-task",
        "circle",
        "circle-x",
    }
    assert DEFAULT_GLYPH_ACTIONS == {k: d.default_action for k, d in DETECTORS.items()}
    priorities = [d.priority for d in DETECTORS.values()]
    assert len(set(priorities)) == len(priorities)
    # Composite glyphs claim strokes before simple ones.
    assert DETECTORS["bracket"].priority < DETECTORS["minus"].priority
    assert DETECTORS["envelope"].priority < DETECTORS["square"].priority


def test_register_custom_glyph_and_remap_action():
    register_detector(GlyphDetector("sparkle", "flag-followup", 35, "sparkle"))
    try:
        actions = parse_glyph_actions("square=attach-existing")
        glyphs = [Glyph(kind="square", row=ROW, rects=[]), Glyph(kind="sparkle", row=ROW, rects=[])]
        records = glyph_action_records(glyphs, {**actions, "sparkle": "flag-followup"})
        assert {r["glyph"]: r["action"] for r in records} == {
            "square": "attach-existing",
            "sparkle": "flag-followup",
        }
    finally:
        DETECTORS.pop("sparkle", None)

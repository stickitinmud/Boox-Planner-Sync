"""Triangle glyph, glyph->action config, manifest records, timed-ICS stub.

Geometry mirrors the real planner strip: time labels start at x39.8,
rows are 28.3pt apart from 8:00 AM (center y53.3), so 12:00 PM is
y166.5, 1:00 PM y194.8, 2:00 PM y223.1, 3:00 PM y251.4. Margin
glyphs sit around x11-31, left of the labels.
"""

import json
from datetime import UTC, date, datetime

import pymupdf

from boox_planner_sync.glyphs import (
    HourRow,
    configured_glyph_actions,
    detect_glyphs,
    glyph_action_records,
    parse_glyph_actions,
    resolve_glyph_actions,
)
from boox_planner_sync.ics import build_timed_ics
from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State

JAN2 = date(2027, 1, 2)
PROV = {"date": "2027-01-02", "source": "printed-date", "undated": False, "page": 3, "kind": "day"}


def real_rows():
    rows = []
    for i, hour in enumerate(range(8, 21)):
        center = 53.3 + 28.3 * i
        rows.append(
            HourRow(
                hour=hour,
                minute=0,
                label_rect=pymupdf.Rect(39.8, center - 4, 65.2, center + 4),
                center_y=center,
                spacing=28.3,
            )
        )
    return rows


def kinds(rects, strokes=None):
    return [(g.kind, g.row.display) for g in detect_glyphs(rects, real_rows(), strokes=strokes)]


# Point-up triangle at 1:00 PM: apex (20, 188), base y~201, x11-29.
TRIANGLE_RECTS = [
    pymupdf.Rect(11, 188, 20, 202),  # left diagonal
    pymupdf.Rect(20, 188, 29, 202),  # right diagonal
    pymupdf.Rect(11, 200.5, 29, 202.5),  # base
]
PLUS_RECTS = [  # at 2:00 PM
    pymupdf.Rect(19.7, 216.2, 21.6, 229.4),
    pymupdf.Rect(13.2, 221.5, 28.3, 223.1),
]
MINUS_RECTS = [pymupdf.Rect(14.0, 165.7, 30.0, 167.7)]  # 12:00 PM
SQUARE_RECTS = [pymupdf.Rect(16.0, 244.0, 28.0, 256.0)]  # 3:00 PM


def test_triangle_three_stroke_rects():
    assert kinds(TRIANGLE_RECTS) == [("triangle", "1:00 PM")]
    # Slightly sloppy hand-drawn variant still closes.
    sloppy = [
        pymupdf.Rect(12, 189, 21, 201),
        pymupdf.Rect(20.5, 188.5, 30, 202),
        pymupdf.Rect(11.5, 200, 29.5, 202),
    ]
    assert kinds(sloppy) == [("triangle", "1:00 PM")]


def test_triangle_chevron_plus_base_rects():
    rects = [pymupdf.Rect(11, 188, 29, 200), pymupdf.Rect(11, 200.5, 29, 202.5)]
    assert kinds(rects) == [("triangle", "1:00 PM")]


def test_triangle_one_and_two_stroke_vertices():
    apex, bl, br = (20, 188), (11, 202), (29, 202)
    # One closed stroke tracing the perimeter.
    perimeter = [apex, (24.5, 195), br, (20, 202), bl, (15.5, 195), apex]
    assert kinds([pymupdf.Rect(11, 188, 29, 202)], strokes=[perimeter]) == [("triangle", "1:00 PM")]
    # Two strokes: chevron + base.
    rects = [pymupdf.Rect(11, 188, 29, 202), pymupdf.Rect(11, 201, 29, 203)]
    strokes = [[bl, (15.5, 195), apex, (24.5, 195), br], [bl, br]]
    assert kinds(rects, strokes=strokes) == [("triangle", "1:00 PM")]
    # Three strokes with vertices (standard Ink annotations).
    strokes = [[apex, bl], [apex, br], [bl, br]]
    assert kinds(TRIANGLE_RECTS, strokes=strokes) == [("triangle", "1:00 PM")]


def test_no_triangle_false_positives():
    # Plus/minus/square together: exactly those, no triangle, and the
    # triangle base/diagonals are not double-counted as minus/squares.
    assert kinds(TRIANGLE_RECTS + PLUS_RECTS + MINUS_RECTS + SQUARE_RECTS) == [
        ("minus", "12:00 PM"),
        ("triangle", "1:00 PM"),
        ("plus", "2:00 PM"),
        ("square", "3:00 PM"),
    ]
    assert kinds(PLUS_RECTS + MINUS_RECTS + SQUARE_RECTS) == [
        ("minus", "12:00 PM"),
        ("plus", "2:00 PM"),
        ("square", "3:00 PM"),
    ]
    # Square outline with vertices: top corners occupied, not a triangle.
    square_pts = [(14, 188), (28, 188), (28, 202), (14, 202), (14, 188)]
    assert kinds([pymupdf.Rect(14, 188, 28, 202)], strokes=[square_pts]) == [("square", "1:00 PM")]
    # Plus and minus with vertices.
    plus_rects = [pymupdf.Rect(19, 188, 21, 202), pymupdf.Rect(12, 194, 28, 196)]
    plus_pts = [[(20, 188), (20, 202)], [(12, 195), (28, 195)]]
    assert kinds(plus_rects, strokes=plus_pts) == [("plus", "1:00 PM")]
    assert kinds(MINUS_RECTS, strokes=[[(14, 166.7), (30, 166.7)]]) == [("minus", "12:00 PM")]
    # Square stacked over a minus is not a chevron-over-base triangle.
    stacked = [pymupdf.Rect(14, 186, 28, 200), pymupdf.Rect(13, 201, 29, 203)]
    assert "triangle" not in [k for k, _ in kinds(stacked)]
    # Open triangle (diagonals, no base) is not a triangle.
    assert "triangle" not in [k for k, _ in kinds(TRIANGLE_RECTS[:2])]
    # A triangle right of the labels is handwriting, never a glyph.
    shifted = [pymupdf.Rect(r.x0 + 60, r.y0, r.x1 + 60, r.y1) for r in TRIANGLE_RECTS]
    assert kinds(shifted) == []


def test_glyph_action_config_defaults_and_overrides(capsys):
    assert configured_glyph_actions({}) == {
        "plus": "ocr-create",
        "minus": "attach-existing",
        "triangle": "flag-followup",
        "square": "none",
        "bracket": "block-time",
        "envelope": "email-draft",
        "box-around": "none",
        "checked-task": "task-done",
        "circle": "none",
        "circle-x": "none",
    }
    env = {"BPS_GLYPH_ACTIONS": "triangle=ocr-create, plus=none"}
    actions = configured_glyph_actions(env)
    assert actions["triangle"] == "ocr-create"
    assert actions["plus"] == "none"
    assert actions["minus"] == "attach-existing"  # untouched default
    # Bogus entries warn and keep defaults.
    actions = parse_glyph_actions("plus=bogus,bogus=none,minus")
    assert actions["plus"] == "ocr-create"
    assert "BPS_GLYPH_ACTIONS" in capsys.readouterr().err


def test_resolve_glyph_actions_precedence():
    # Default: plus gates OCR.
    actions, gating = resolve_glyph_actions()
    assert gating == "plus"
    assert actions["triangle"] == "flag-followup"
    # Remapping ocr-create moves the OCR gate.
    actions, gating = resolve_glyph_actions(parse_glyph_actions("triangle=ocr-create,plus=none"))
    assert gating == "triangle"
    assert actions["plus"] == "none"
    # Explicit BPS_GLYPH_OCR wins over the mapping, records stay honest.
    actions, gating = resolve_glyph_actions(
        parse_glyph_actions("triangle=ocr-create,plus=flag-followup"), ocr_glyph="plus"
    )
    assert gating == "plus"
    assert actions["plus"] == "ocr-create"
    assert actions["triangle"] == "none"
    # No ocr-create mapped: OCR off.
    actions, gating = resolve_glyph_actions(parse_glyph_actions("plus=none"))
    assert gating is None


def test_glyph_action_records_12_hour():
    glyphs = detect_glyphs(MINUS_RECTS + TRIANGLE_RECTS + PLUS_RECTS, real_rows())
    assert glyph_action_records(glyphs, configured_glyph_actions({})) == [
        {"glyph": "minus", "hour": "12:00 PM", "action": "attach-existing",
         "zone": "margin", "tag": "− minus [zone=margin, 12:00 PM]"},
        {"glyph": "triangle", "hour": "1:00 PM", "action": "flag-followup",
         "zone": "margin", "tag": "△ triangle [zone=margin, 1:00 PM]"},
        {"glyph": "plus", "hour": "2:00 PM", "action": "ocr-create",
         "zone": "margin", "tag": "+ plus [zone=margin, 2:00 PM]"},
    ]


def test_timed_ics_stub():
    now = datetime(2027, 1, 1, tzinfo=UTC)
    text = build_timed_ics(JAN2, 13, 0, "flag-followup", now=now)
    assert "UID:planner-2027-01-02-1300-flag-followup@boox-planner-sync" in text
    assert "DTSTART:20270102T130000" in text  # floating local hour block
    assert "DTEND:20270102T140000" in text
    assert "1:00 PM" in text
    assert "stub\\, not sent" in text  # comma escaped per RFC 5545
    # Duration crossing midnight rolls into the next date.
    late = build_timed_ics(JAN2, 23, 30, "attach-existing", now=now)
    assert "DTSTART:20270102T233000" in late
    assert "DTEND:20270103T003000" in late


def _add_glyphs(src, dst, page_number, plus=True, minus=False, triangle=True):
    """Variant A day page: labels x40, rows 10:00 (y~78.6), 11:00 (y~102.6)."""
    doc = pymupdf.open(src)
    page = doc[page_number]
    if plus:
        page.add_ink_annot([[(20, 72), (20, 86)]])
        page.add_ink_annot([[(12, 79), (28, 79)]])
    if minus:
        page.add_ink_annot([[(12, 79), (28, 79)]])
    if triangle:
        page.add_ink_annot([[(20, 96), (12, 110)]])
        page.add_ink_annot([[(20, 96), (28, 110)]])
        page.add_ink_annot([[(12, 110), (28, 110)]])
    page.add_ink_annot([[(85, 79), (150, 82)]])  # 10:00 writing
    page.add_ink_annot([[(85, 103), (150, 106)]])  # 11:00 writing
    doc.save(dst)
    doc.close()


def test_pipeline_records_glyph_actions_manifest_and_state(variant_a, tmp_path, monkeypatch):
    monkeypatch.delenv("BPS_GLYPH_OCR", raising=False)
    monkeypatch.delenv("BPS_GLYPH_ACTIONS", raising=False)
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_glyphs(base, new, idx["day"][JAN2])

    calls = []
    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=lambda png: calls.append(png) or "Meet",
    )
    day = result.days[0]
    expected = [
        {
            "glyph": "plus",
            "hour": "10:00 AM",
            "action": "ocr-create",
            "zone": "margin",
            "tag": "+ plus [zone=margin, 10:00 AM]",
            "date": "2027-01-02",
            "provenance": PROV,
        },
        {
            "glyph": "triangle",
            "hour": "11:00 AM",
            "action": "flag-followup",
            "zone": "margin",
            "tag": "△ triangle [zone=margin, 11:00 AM]",
            "date": "2027-01-02",
            "provenance": PROV,
        },
    ]
    assert day.glyph_actions == expected
    assert len(calls) == 1  # triangle row is record-only, never OCR'd
    assert day.ocr_lines == ["10:00 AM Meet"]
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["days"][0]["glyph_actions"] == expected
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["days"]["2027-01-02"]["glyph_actions"] == expected
    assert state["history"][-1]["glyph_actions"] == expected
    # No timed ICS is written for the triangle yet: only the all-day file.
    assert [p.name for p in (tmp_path / "out" / "ics").iterdir()] == ["2027-01-02.ics"]


def test_pipeline_minus_triangle_records_only_no_ocr(variant_a, tmp_path, monkeypatch):
    monkeypatch.delenv("BPS_GLYPH_OCR", raising=False)
    monkeypatch.delenv("BPS_GLYPH_ACTIONS", raising=False)
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_glyphs(base, new, idx["day"][JAN2], plus=False, minus=True)

    def forbidden_ocr(png):  # pragma: no cover - must not be called
        raise AssertionError("OCR called without an ocr-create glyph")

    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=forbidden_ocr,
    )
    assert result.days[0].glyph_actions == [
        {
            "glyph": "minus",
            "hour": "10:00 AM",
            "action": "attach-existing",
            "zone": "margin",
            "tag": "− minus [zone=margin, 10:00 AM]",
            "date": "2027-01-02",
            "provenance": PROV,
        },
        {
            "glyph": "triangle",
            "hour": "11:00 AM",
            "action": "flag-followup",
            "zone": "margin",
            "tag": "△ triangle [zone=margin, 11:00 AM]",
            "date": "2027-01-02",
            "provenance": PROV,
        },
    ]
    assert result.days[0].ocr_lines == []


def test_pipeline_glyph_actions_remap_moves_ocr_gate(variant_a, tmp_path, monkeypatch):
    monkeypatch.delenv("BPS_GLYPH_OCR", raising=False)
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_glyphs(base, new, idx["day"][JAN2])
    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=lambda png: "Meet",
        glyph_actions="triangle=ocr-create,plus=none",
    )
    day = result.days[0]
    assert day.ocr_lines == ["11:00 AM Meet"]  # triangle row OCR'd instead
    assert day.glyph_actions == [
        {
            "glyph": "plus",
            "hour": "10:00 AM",
            "action": "none",
            "zone": "margin",
            "tag": "+ plus [zone=margin, 10:00 AM]",
            "date": "2027-01-02",
            "provenance": PROV,
        },
        {
            "glyph": "triangle",
            "hour": "11:00 AM",
            "action": "ocr-create",
            "zone": "margin",
            "tag": "△ triangle [zone=margin, 11:00 AM]",
            "date": "2027-01-02",
            "provenance": PROV,
        },
    ]

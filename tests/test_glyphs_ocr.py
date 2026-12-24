"""Plus-gated OCR: glyph geometry, label parsing, pipeline integration.

The plus coordinates are the owner's real strokes from his 2027-01-02 page
(pluses at 1PM/2PM/4PM, writing at 12PM with no plus).
"""

from datetime import date

import pymupdf

from boox_planner_sync.glyphs import (
    HourRow,
    configured_ocr_glyph,
    detect_glyphs,
    parse_time_labels,
)
from boox_planner_sync.ocr import default_ocr, ocr_page
from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State
from conftest import scribble

JAN2 = date(2027, 1, 2)


# Real planner geometry: labels x39.8-65.2, 8AM center y53.3, 28.3pt rows.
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


REAL_PLUS_RECTS = [
    # verticals
    pymupdf.Rect(25.6, 274.2, 27.9, 286.4),  # 4PM
    pymupdf.Rect(19.7, 218.2, 21.6, 231.4),  # 2PM
    pymupdf.Rect(18.3, 189.6, 20.6, 204.9),  # 1PM
    # horizontals
    pymupdf.Rect(19.6, 279.8, 33.0, 281.8),
    pymupdf.Rect(13.2, 223.5, 28.3, 225.1),
    pymupdf.Rect(10.7, 196.5, 31.6, 198.7),
]

# Handwriting strokes (12PM "Lunch" has no plus; entries at 1/2/4PM).
REAL_WRITING_RECTS = [
    pymupdf.Rect(78.3, 160.5, 90.9, 172.0),  # 12PM, no glyph
    pymupdf.Rect(74.9, 189.3, 78.0, 204.0),  # 1PM entry
    pymupdf.Rect(72.1, 217.6, 83.4, 228.1),  # 2PM entry
    pymupdf.Rect(72.4, 272.9, 78.9, 286.1),  # 4PM entry
]


def test_real_plus_strokes_detected_at_1_2_4pm():
    glyphs = detect_glyphs(REAL_PLUS_RECTS + REAL_WRITING_RECTS, real_rows())
    assert [(g.kind, g.row.hhmm) for g in glyphs] == [
        ("plus", "13:00"),
        ("plus", "14:00"),
        ("plus", "16:00"),
    ]
    # 12PM writing without a plus produces no glyph.
    assert all(g.row.hour != 12 for g in glyphs)


def test_minus_and_square_detection():
    rects = REAL_PLUS_RECTS + [
        pymupdf.Rect(14.0, 165.7, 30.0, 167.7),  # minus at 12PM
        pymupdf.Rect(16.0, 244.0, 28.0, 256.0),  # square at 3PM
    ]
    glyphs = detect_glyphs(rects, real_rows())
    by_kind = {(g.kind, g.row.hhmm) for g in glyphs}
    assert ("minus", "12:00") in by_kind
    assert ("square", "15:00") in by_kind
    assert ("plus", "13:00") in by_kind  # pluses unaffected


def test_glyph_config_env():
    assert configured_ocr_glyph({}) == "plus"
    assert configured_ocr_glyph({"BPS_GLYPH_OCR": "square"}) == "square"
    assert configured_ocr_glyph({"BPS_GLYPH_OCR": "bogus"}) == "plus"


def test_parse_time_labels_ampm_split_spans_and_24h():
    doc = pymupdf.open()
    page = doc.new_page(width=442.2, height=592.44)
    # Split spans like the real planner: number and AM/PM separate.
    page.insert_text((44.0, 57.3), "8", fontsize=8)
    page.insert_text((51.1, 57.3), "AM", fontsize=8)
    page.insert_text((40.4, 170.6), "12", fontsize=8)
    page.insert_text((51.7, 170.6), "PM", fontsize=8)
    page.insert_text((44.6, 199.0), "1", fontsize=8)
    page.insert_text((51.7, 199.0), "PM", fontsize=8)
    page.insert_text((44.6, 500.0), "53", fontsize=8)  # bare number: ignored
    rows = parse_time_labels(page)
    assert [r.hhmm for r in rows] == ["08:00", "12:00", "13:00"]

    doc2 = pymupdf.open()
    page2 = doc2.new_page(width=420, height=595)
    page2.insert_text((40, 84), "10:00", fontsize=14)
    page2.insert_text((40, 108), "13:30", fontsize=14)
    assert [r.hhmm for r in parse_time_labels(page2)] == ["10:00", "13:30"]


def _add_plus_and_writing(src, dst, page_number):
    """Copy planner, add a margin plus + writing at the 10:00 row.

    Variant A day pages print 10:00/11:00 at x40, row centers ~78.6/102.6.
    Only the 10:00 row gets a plus; 11:00 writing must not be OCR'd.
    """
    doc = pymupdf.open(src)
    page = doc[page_number]
    page.add_ink_annot([[(20, 72), (20, 86)]])  # plus vertical
    page.add_ink_annot([[(12, 79), (28, 79)]])  # plus horizontal
    page.add_ink_annot([[(85, 79), (150, 82)]])  # 10:00 writing
    page.add_ink_annot([[(85, 103), (150, 106)]])  # 11:00 writing, no plus
    doc.save(dst)
    doc.close()


def test_pipeline_fake_ocr_writes_txt_and_ics(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_plus_and_writing(base, new, idx["day"][JAN2])

    calls = []

    def fake_ocr(png):
        calls.append(png)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        return "Meet"

    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=fake_ocr,
    )
    assert len(calls) == 1  # only the plus row; 11:00 never OCR'd
    day = result.days[0]
    assert day.ocr_lines == ["10:00 AM Meet"]
    assert day.ocr_path is not None
    assert day.ocr_path.name == "2027-01-02.txt"
    assert day.ocr_path.read_text() == (
        "10:00 AM Meet\n\nGlyphs:\n+ plus [zone=margin, 10:00 AM]\n")
    ics = day.ics_path.read_bytes().decode().replace("\r\n ", "")
    assert "OCR:" in ics
    assert "10:00 AM Meet" in ics


def test_pipeline_no_glyph_no_ocr_call(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["day"][JAN2]])

    def forbidden_ocr(png):  # pragma: no cover - must not be called
        raise AssertionError("OCR called without a glyph")

    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_fn=forbidden_ocr,
    )
    assert result.days[0].ocr_path is None
    assert result.days[0].ocr_lines == []


def test_ocr_missing_command_does_not_crash(variant_a, tmp_path, capsys):
    assert default_ocr(b"png", cmd="boox-no-such-ocr-binary-xyz") is None
    assert "unavailable" in capsys.readouterr().err

    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_plus_and_writing(base, new, idx["day"][JAN2])
    result = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=base,
        ocr_cmd="boox-no-such-ocr-binary-xyz",
    )
    day = result.days[0]
    assert day.extract_path.exists()  # extract still emitted
    assert day.ocr_lines == []
    # No OCR text, but the glyph sighting still transcribes.
    assert day.ocr_path.read_text() == "Glyphs:\n+ plus [zone=margin, 10:00 AM]\n"


def test_ocr_page_glyph_kind_configurable(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _add_plus_and_writing(base, new, idx["day"][JAN2])
    with pymupdf.open(new) as doc:
        page = doc[idx["day"][JAN2]]
        # Default plus gates OCR; minus config finds no minus here.
        assert [e.line for e in ocr_page(page, ocr_fn=lambda png: "Meet")] == ["10:00 AM Meet"]
        assert ocr_page(page, glyph_kind="minus", ocr_fn=lambda png: "Meet") == []

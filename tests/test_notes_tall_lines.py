"""Tall handwriting in notes: line segmentation + crop isolation.

Evidence: Jan 16 notes, 2026-12-24 8:18 PM email. Large cursive,
each text line spanning ~2 ruled lines, descenders crossing into
the next line. OCR read line 1, garbled line 2, and the following
calligraphy/fountain/brush lines mostly vanished. Extract PDF was
flattened (no annotations), so these are synthetic stroke rects
modelled on that geometry: line centres ~28 pt apart (two ruled
lines), stroke heights 34-44 pt, centre jitter from ascender- vs
descender-heavy words.
"""
import pymupdf

from boox_planner_sync.notes_ocr import cluster_lines, structure_lines
from boox_planner_sync.ocr import render_ink_png


def _word(x, center_y, width=42, height=38):
    return pymupdf.Rect(x, center_y - height / 2, x + width,
                        center_y + height / 2)


def _tall_page_lines(n=5, spacing=28):
    """n lines of tall cursive words with centre jitter."""
    rects = []
    for i in range(n):
        cy = 120 + i * spacing
        # ascender word (centre high), plain word, descender word
        # (centre low), small x-height word
        rects.append(_word(200, cy - 5, height=42))
        rects.append(_word(250, cy, height=36))
        rects.append(_word(300, cy + 6, height=44))
        rects.append(_word(350, cy - 2, width=24, height=20))
    return rects


def test_tall_lines_not_merged_or_split():
    lines = cluster_lines(_tall_page_lines(5))
    assert len(lines) == 5
    assert [len(line.rects) for line in lines] == [4] * 5


def test_descender_cascade_does_not_swallow_following_lines():
    # First line ends descender-heavy; under centre-vs-union
    # clustering its centre drifts down and each following line
    # falls inside tolerance, merging the rest of the block.
    rects = _tall_page_lines(6, spacing=26)
    lines = cluster_lines(rects)
    assert len(lines) == 6
    assert all(len(line.rects) == 4 for line in lines)


def test_close_tall_lines_stay_distinct():
    # Centres 24 pt apart, heights 40: union-centre tolerance
    # (0.6 * 40 = 24) merged these; core bands do not overlap.
    rects = [_word(200, 120, height=40), _word(260, 122, height=40),
             _word(200, 144, height=40), _word(260, 146, height=40)]
    lines = cluster_lines(rects)
    assert [len(line.rects) for line in lines] == [2, 2]


def test_small_writing_lines_stay_distinct_and_whole():
    rects = []
    for i in range(4):
        cy = 120 + i * 15
        rects.append(_word(200, cy, height=11))
        rects.append(_word(250, cy + 2, height=13))
        rects.append(_word(300, cy - 2, width=20, height=9))
    lines = cluster_lines(rects)
    assert [len(line.rects) for line in lines] == [3] * 4


def test_i_dot_attaches_to_its_own_line_not_the_one_above():
    rects = _tall_page_lines(3)
    # Dot over a stem in line 2 (centre 148): dot centre 132 is
    # midway between line 1 (120) and line 2 centres.
    dot = pymupdf.Rect(268, 130, 272, 134)
    lines = cluster_lines(rects + [dot])
    assert len(lines) == 3
    assert dot in lines[1].rects


def test_heading_underline_with_descenders():
    rects = [
        _word(200, 120, width=90, height=40),   # heading, descenders
        pymupdf.Rect(198, 138, 300, 139.5),     # underline crossed by desc.
        _word(200, 160, width=80, height=36),
    ]
    lines = cluster_lines(rects)
    assert [line.underline for line in lines] == [True, False]


def _page_with_ink(rects):
    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    for r in rects:
        annot = page.add_rect_annot(pymupdf.Rect(*r))
        annot.update()
    return doc, page


def _dark_pixels(png: bytes) -> int:
    pix = pymupdf.Pixmap(png)
    return sum(1 for b in pix.samples if b < 128)


def test_line_crop_renders_only_that_lines_strokes():
    # Two tall lines overlapping vertically: each crop clip
    # intersects the other line's strokes, which must not render.
    rects = [(200, 100, 300, 140), (200, 128, 300, 168)]
    doc, page = _page_with_ink(rects)
    clip = pymupdf.Rect(197, 97, 303, 143)
    both = render_ink_png(page, clip)
    only_first = render_ink_png(
        page, clip, only=[pymupdf.Rect(200, 100, 300, 140)])
    assert _dark_pixels(only_first) < _dark_pixels(both)


def test_structure_lines_tall_block_one_ocr_call_per_line():
    rects = []
    for r in _tall_page_lines(4):
        rects.append((r.x0, r.y0, r.x1, r.y1))
    doc, page = _page_with_ink(rects)
    texts = iter(["These are the notes", "16th of January",
                  "calligraphy pen", "brush pen"])
    calls = []

    def ocr_fn(png):
        calls.append(png)
        return next(texts)

    lines = structure_lines(page, pymupdf.Rect(190, 80, 440, 320),
                            ocr_fn=ocr_fn)
    assert [line.text for line in lines] == [
        "These are the notes", "16th of January",
        "calligraphy pen", "brush pen"]
    assert len(calls) == 4

"""OCR+X exclude marker; ink-only per-row OCR crops."""
import pymupdf

from boox_planner_sync.notes_ocr import notes_markdown, ocr_excluded, structure_lines
from boox_planner_sync.ocr import ocr_ink_rect, render_ink_png, tight_ink_rect

NOTES = pymupdf.Rect(180, 200, 438, 580)


def _page(strokes, printed=None):
    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    if printed:
        page.insert_text((190, 230), printed, fontsize=20)
    for pts in strokes:
        annot = page.add_ink_annot([pts])
        annot.update()
    return doc, page


def _letters(x=188, y=208):
    # Three small letter-ish strokes ("OCR") under where the X goes.
    return [
        [(x, y), (x + 8, y), (x + 8, y + 12), (x, y + 12), (x, y)],
        [(x + 14, y), (x + 22, y + 6), (x + 14, y + 12)],
        [(x + 28, y + 12), (x + 28, y), (x + 36, y + 6), (x + 28, y + 12)],
    ]


def _big_x(x=184, y=204, w=52, h=24):
    return [[(x, y), (x + w, y + h)], [(x, y + h), (x + w, y)]]


def _body():
    return [[(190, 260), (300, 262)], [(190, 290), (280, 292)]]


def test_ocr_x_top_left_excludes_notes_block():
    doc, page = _page(_letters() + _big_x() + _body())
    assert ocr_excluded(page, NOTES) is True
    calls = []
    assert structure_lines(page, NOTES,
                           ocr_fn=lambda png: calls.append(png) or "x") == []
    assert calls == []  # engine never invoked for excluded block
    assert notes_markdown(page, ocr_fn=lambda png: "x") == ("", "")


def test_letters_without_x_do_not_exclude():
    doc, page = _page(_letters() + _body())
    assert ocr_excluded(page, NOTES) is False


def test_plain_x_without_letters_does_not_exclude():
    doc, page = _page(_big_x() + _body())
    assert ocr_excluded(page, NOTES) is False


def test_x_elsewhere_in_notes_does_not_exclude():
    doc, page = _page(_letters(300, 400) + _big_x(296, 396) + _body())
    assert ocr_excluded(page, NOTES) is False


def test_one_stroke_x_excludes():
    x = [[(184, 204), (236, 228), (236, 204), (184, 228)]]
    doc, page = _page(_letters() + x + _body())
    assert ocr_excluded(page, NOTES) is True


def test_ink_only_crop_has_no_printed_text():
    # Printed text in the crop, one ink stroke: rendered PNG must
    # differ from a printed-only page rendered the same way, and a
    # page with printed text but no ink renders blank.
    doc, page = _page([[(200, 240), (300, 242)]], printed="Top priorities")
    png = render_ink_png(page, pymupdf.Rect(180, 200, 438, 280))
    doc2, page2 = _page([], printed="Top priorities")
    blank = render_ink_png(page2, pymupdf.Rect(180, 200, 438, 280))
    doc3, page3 = _page([])
    assert blank == render_ink_png(page3, pymupdf.Rect(180, 200, 438, 280))
    assert png != blank


def test_ocr_ink_rect_tight_row_excludes_checkbox_and_skips_empty():
    # Tick inside checkbox at left, writing right of it.
    strokes = [[(186, 210), (194, 218)], [(210, 214), (300, 216)]]
    doc, page = _page(strokes)
    row = pymupdf.Rect(180, 200, 438, 230)
    box = pymupdf.Rect(182, 204, 198, 222)
    tight = tight_ink_rect(page, row, exclude=box)
    assert tight is not None and tight.x0 >= 205  # tick not in crop
    calls = []
    assert ocr_ink_rect(page, row, ocr_fn=lambda png: calls.append(png) or "task",
                        exclude=box) == "task"
    assert len(calls) == 1
    # Row with only the tick: no writing, engine not invoked.
    doc2, page2 = _page([[(186, 210), (194, 218)]])
    assert ocr_ink_rect(page2, row, ocr_fn=lambda png: "nope",
                        exclude=box) is None

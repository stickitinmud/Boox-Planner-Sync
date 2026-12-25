"""Jan 22 real-ink cross-reference (2026-12-25 morning test).

Top Priorities actual: "Top priorities / State elections /
US Congress / +123", the plus below the last printed box at
the left. Email OCR: "To priorities", phantom "spr",
'state " elections', "US Congress", "123" marked done/tick
(the plus misread as a tick in the box above).

Notes actual: "This is the notes section that / is being
tested. / It's just one of hundreds / of cases." Line 1 OCR'd
perfectly (long-line chunking works); line 3 fragmented into
ascender / x-height / descender clusters ("s / 1. If - I owe
f.h.dred / s us 0 1/s ...").

Synthetic geometry modelled on that ink: word strokes whose
rects span ascender-to-descender while most ink length sits
in the x-height band, Top Priorities pitch 14 pt with
descenders crossing into the next row, plus centred below
the last printed checkbox.
"""
import pymupdf

from boox_planner_sync.checklist import (
    ChecklistSlot, apply_leading_glyph, checkbox_report,
    classify_slots, leading_plus_or_t, row_ink_indices)
from boox_planner_sync.notes_ocr import cluster_lines
from boox_planner_sync.ocr import ocr_ink_rect_result


def _word(x, base, asc, desc, width=36):
    """Word stroke: rect spans asc..desc, ink mostly x-band."""
    rect = pymupdf.Rect(x, base - asc, x + width, base + desc)
    pts = [(x + 2, base - asc), (x + 2, base - 2)]
    # Dense x-height zigzag: most of the ink length.
    for k in range(13):
        pts.append((x + 2 + k * (width - 4) / 12,
                    base - 12 if k % 2 else base - 2))
    if desc:
        pts += [(x + width - 4, base + desc), (x + width - 2, base - 4)]
    return rect, pts


def test_notes_tall_ascender_descender_lines_not_fragmented():
    rects, lines_pts = [], []
    patterns = [(44, 0), (12, 20), (38, 0), (12, 16), (30, 0), (12, 0)]
    for li, base in enumerate([180, 208, 236, 264]):
        for wi in range(6):
            asc, desc = patterns[(wi + li) % len(patterns)]
            rect, pts = _word(180 + wi * 46, base, asc, desc)
            rects.append(rect)
            lines_pts.append(pts)
    lines = cluster_lines(rects, lines_pts)
    assert [len(line.rects) for line in lines] == [6, 6, 6, 6]


def test_notes_fragment_clusters_merge_best_pair_first():
    # Rect-only fallback: fragment core centres 18 pt apart at
    # 36 pt stroke height (ratio 0.5, past the old 0.45 merge
    # threshold) are one line; distinct lines 28 pt apart at
    # the same height stay distinct.
    def word(x, cy, h=36):
        return pymupdf.Rect(x, cy - h / 2, x + 38, cy + h / 2)

    rects = [word(180, 190), word(228, 208), word(276, 191),
             word(180, 236), word(228, 237)]
    lines = cluster_lines(rects)
    assert [len(line.rects) for line in lines] == [3, 2]


def _slots(n=8):
    slots = []
    for i in range(1, n + 1):
        cy = 100 + (i - 1) * 14
        slots.append(ChecklistSlot(
            source="planner-top-priorities",
            provenance={"date": "2027-01-22", "page": 93, "slot": i},
            checkbox=pymupdf.Rect(180, cy - 4, 188, cy + 4),
            row=pymupdf.Rect(174, cy - 7, 430, cy + 7)))
    return slots


def _jan22_ink():
    rects, pts = [], []
    # Slot 1 "Top priorities": descender strokes (p) whose rect
    # centres land in slot 2, ink density in slot 1.
    for x in (196, 240, 284):
        rect, line = _word(x, 104, asc=8, desc=16)
        rects.append(rect)
        pts.append(line)
    # Slot 3 "State elections", slot 5 "US Congress".
    for base in (132, 160):
        for x in (196, 244):
            rect, line = _word(x, base, asc=12, desc=0)
            rects.append(rect)
            pts.append(line)
    # "+123" below the last printed box (slot 8, centre 198):
    # plus in the checkbox column, centre 209, digits beside it.
    rects += [pymupdf.Rect(183, 203, 185, 215),   # plus vertical
              pymupdf.Rect(178, 208, 190, 210)]   # plus horizontal
    pts += [[(184, 203), (184, 215)], [(178, 209), (190, 209)]]
    for i in range(3):
        x = 198 + i * 10
        rects.append(pymupdf.Rect(x, 203, x + 6, 215))
        pts.append([(x, 203), (x + 6, 215)])
    return rects, pts


def test_descender_phantom_row_empty():
    slots = _slots()
    rects, pts = _jan22_ink()
    states = classify_slots(slots, rects, polylines=pts)
    by_slot = {s.provenance["slot"]: states[s.task_uid] for s in slots}
    assert by_slot[1] == "open"
    assert by_slot[2] == "empty"      # no phantom "spr" row
    assert by_slot[3] == "open"
    assert by_slot[5] == "open"
    # Row-assigned ink for slot 2 is empty, so its OCR crop
    # cannot render the descenders either.
    assert row_ink_indices(slots[1], rects, pts, slots) == []


def test_plus_below_last_box_is_title_not_tick():
    slots = _slots()
    rects, pts = _jan22_ink()
    states = classify_slots(slots, rects, polylines=pts)
    last = slots[-1]
    assert states[last.task_uid] == "open"        # not done
    report = {r["slot"]: r for r in
              checkbox_report(slots, states, rects, pts)}
    assert report[8]["mark"] == "plus"            # not tick
    assert report[8]["force_add"] is False
    kind, union = leading_plus_or_t(last, rects, pts)
    assert kind == "plus" and union is not None
    assert apply_leading_glyph("123", kind) == "+123"


def test_row_ocr_crop_only_assigned_ink():
    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    for r in [(196, 96, 232, 120), (196, 203, 204, 215)]:
        annot = page.add_rect_annot(pymupdf.Rect(*r))
        annot.update()
    calls = []

    def ocr_fn(png):
        calls.append(png)
        return "123"

    res = ocr_ink_rect_result(
        page, pymupdf.Rect(174, 191, 430, 205), ocr_fn=ocr_fn,
        only=[pymupdf.Rect(196, 203, 204, 215)])
    assert res.text == "123" and len(calls) == 1
    # Crop is tight to the assigned ink, not the descender above.
    pix = pymupdf.Pixmap(calls[0])
    assert pix.height < (30 + 12) * 300 / 72
    # Assigned ink wholly inside exclude: no OCR call at all.
    assert ocr_ink_rect_result(
        page, pymupdf.Rect(174, 191, 430, 205), ocr_fn=ocr_fn,
        exclude=pymupdf.Rect(190, 200, 210, 220),
        only=[pymupdf.Rect(196, 203, 204, 215)]) is None
    assert len(calls) == 1

"""Synthetic planner PDFs: two structurally different variants.

Variant A: cover, all day pages, then a notes section, then reflect.
           Dates printed as "Tuesday 2 January 2027".
Variant B: month page, day/notes/reflect interleaved per day (reflect
           before notes), ISO dates, different page size.
Notes/reflect pages carry no printed date -- they can only be mapped via
the hyperlinks from their day page, like the real planner.
"""

from __future__ import annotations

from datetime import date, timedelta

import pymupdf
import pytest

DATES = [date(2027, 1, 1) + timedelta(days=i) for i in range(5)]


def _page(doc, width, height, lines):
    page = doc.new_page(width=width, height=height)
    y = 60
    for line in lines:
        page.insert_text((40, y), line, fontsize=14)
        y += 24
    return page


def _link(page, target_page_number, y=300):
    page.insert_link(
        {
            "kind": pymupdf.LINK_GOTO,
            "from": pymupdf.Rect(40, y, 160, y + 20),
            "page": target_page_number,
            "to": pymupdf.Point(0, 0),
        }
    )


def build_variant_a(path):
    doc = pymupdf.open()
    _page(doc, 420, 595, ["Planner 2027"])  # cover, page 0
    day_idx = {}
    for d in DATES:
        day_idx[d] = doc.page_count
        _page(doc, 420, 595, [d.strftime("%A %-d %B %Y"), "10:00", "11:00"])
    notes_idx, reflect_idx = {}, {}
    for d in DATES:
        notes_idx[d] = doc.page_count
        _page(doc, 420, 595, ["Notes"])
    for d in DATES:
        reflect_idx[d] = doc.page_count
        _page(doc, 420, 595, ["Reflect"])
    for d in DATES:
        _link(doc[day_idx[d]], notes_idx[d], y=300)
        _link(doc[day_idx[d]], reflect_idx[d], y=340)
        _link(doc[notes_idx[d]], day_idx[d])
        _link(doc[reflect_idx[d]], day_idx[d])
    doc.save(path)
    doc.close()
    return {"day": day_idx, "notes": notes_idx, "reflect": reflect_idx}


def build_variant_b(path):
    doc = pymupdf.open()
    _page(doc, 595, 842, ["January 2027"])  # month page
    idx = {"day": {}, "notes": {}, "reflect": {}}
    for d in DATES:
        idx["day"][d] = doc.page_count
        _page(doc, 595, 842, [d.isoformat(), "09:00", "10:00"])
        idx["reflect"][d] = doc.page_count
        _page(doc, 595, 842, ["Reflection"])
        idx["notes"][d] = doc.page_count
        _page(doc, 595, 842, ["Meeting notes"])
    for d in DATES:
        _link(doc[idx["day"][d]], idx["notes"][d], y=300)
        _link(doc[idx["day"][d]], idx["reflect"][d], y=340)
    doc.save(path)
    doc.close()
    return idx


def scribble(src, dst, page_numbers, strokes=2):
    """Copy *src* to *dst* adding ink annotations on the given pages."""
    doc = pymupdf.open(src)
    for num in page_numbers:
        page = doc[num]
        for s in range(strokes):
            y = 150 + s * 30
            page.add_ink_annot(
                [[(60, y), (120, y + 8), (200, y - 6), (280, y + 4)]]
            )
    doc.save(dst)
    doc.close()


def erase(src, dst, page_numbers):
    doc = pymupdf.open(src)
    for num in page_numbers:
        page = doc[num]
        for annot in list(page.annots() or []):
            page.delete_annot(annot)
    doc.save(dst)
    doc.close()


@pytest.fixture
def variant_a(tmp_path):
    path = tmp_path / "planner-a.pdf"
    idx = build_variant_a(path)
    return path, idx


@pytest.fixture
def variant_b(tmp_path):
    path = tmp_path / "planner-b.pdf"
    idx = build_variant_b(path)
    return path, idx

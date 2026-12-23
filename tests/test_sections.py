"""All page types/sections: classification, ranges, index, reflect."""

from collections import Counter
from datetime import date
from pathlib import Path

import pymupdf
import pytest

from boox_planner_sync.pagemap import derive_page_map
from boox_planner_sync.pipeline import process
from boox_planner_sync.sections import (
    date_cells,
    detect_date_ranges,
    index_entries,
    index_records,
    reflect_sections,
)
from boox_planner_sync.state import State

REAL = Path(__file__).resolve().parents[2] / "user" / "files" / "2027.pdf"
pytestmark = pytest.mark.skipif(not REAL.exists(), reason="reference planner not present")


@pytest.fixture(scope="module")
def doc():
    with pymupdf.open(REAL) as d:
        yield d


@pytest.fixture(scope="module")
def page_map(doc):
    return derive_page_map(doc)


def test_every_page_classified(page_map):
    counts = Counter(p.kind for p in page_map.pages.values())
    assert counts == {
        "cover": 1,
        "year": 1,
        "quarter": 4,
        "month": 12,
        "week": 53,
        "day": 365,
        "reflect": 365,
        "notes": 365,
        "notes-index": 3,
        "note": 114,
    }
    assert page_map.pages[1255].meta["note_number"] == 87
    assert page_map.pages[1168].meta["note_from"] == 77


def test_date_cells_dated_by_link(doc, page_map):
    cells = date_cells(doc[6], page_map)  # January month view
    days = {c.day for c in cells}
    assert date(2027, 1, 10) in days and date(2027, 1, 16) in days


def _box(page, rect):
    annot = page.add_rect_annot(rect)
    annot.set_border(width=1.5)
    annot.update()


def test_boxed_week_is_multi_day_range(doc, page_map):
    page = doc[6]  # January month view, box Jan 10-16 (one row)
    cells = {c.day: c for c in date_cells(page, page_map)}
    row = [cells[date(2027, 1, d)].rect for d in range(10, 17)]
    rect = row[0]
    for r in row[1:]:
        rect |= r
    _box(page, rect + (-4, -4, 4, 4))
    ranges = detect_date_ranges(page, page_map)
    assert [(r.start, r.end, r.contiguous) for r in ranges] == [
        (date(2027, 1, 10), date(2027, 1, 16), True)
    ]


def test_reflect_sections(doc):
    names = [s.name for s in reflect_sections(doc[436])]
    assert names == ["grateful-for", "best-thing", "daily-log"]


def test_index_entry_links_to_note_page(doc):
    entries = {e.number: e for e in index_entries(doc[1168], 1168)}
    assert entries[87].note_page == 1255  # Note 87 page, 0-based
    assert entries[98].note_page == 1266


def test_index_title_ink_recorded(doc):
    page = doc[1168]
    entry = {e.number: e for e in index_entries(page, 1168)}[87]
    _box(
        page,
        pymupdf.Rect(
            entry.title_rect.x0 + 2,
            entry.title_rect.y0 + 1,
            entry.title_rect.x0 + 60,
            entry.title_rect.y1 - 1,
        ),
    )
    records = index_records(page, 1168)
    assert [r["note_number"] for r in records] == [87]
    assert records[0]["note_page"] == 1256 and records[0]["title"] is None


def test_pipeline_range_ics_and_page_extract(tmp_path):
    # Baseline = pristine planner; then box Jan 10-16 on month view.
    work = tmp_path / "planner.pdf"
    with pymupdf.open(REAL) as d:
        pm = derive_page_map(d)
        cells = {c.day: c for c in date_cells(d[6], pm)}
        rect = cells[date(2027, 1, 10)].rect
        for day in range(11, 17):
            rect |= cells[date(2027, 1, day)].rect
        _box(d[6], rect + (-4, -4, 4, 4))
        d.save(work)
    state = State(tmp_path / "state.json")
    result = process(work, tmp_path / "out", state, baseline_pdf=REAL, ocr_enabled=False)
    assert len(result.pages) == 1 and result.pages[0].kind == "month"
    ics = (tmp_path / "out" / "ics" / "range-2027-01-10_2027-01-16.ics").read_text()
    assert "DTSTART;VALUE=DATE:20270110" in ics
    assert "DTEND;VALUE=DATE:20270117" in ics  # exclusive
    assert result.pages[0].extract_path.exists()

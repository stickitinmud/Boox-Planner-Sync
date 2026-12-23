"""Months-on-side (MOS) dailycal variant detection.

MOS planners (rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf)
print no breadcrumb and no year on day/reflect/notes pages: big day
number, weekday, month, side month/quarter tabs. They were rejected
as non-planner PDFs and silently ignored in folder mode.
"""

from datetime import date, timedelta

import pymupdf
import pytest

from boox_planner_sync.pagemap import derive_page_map
from conftest import scribble
from test_multi_planner import FakeDavMulti, make_poller

DATES = [date(2027, 1, 1) + timedelta(days=i) for i in range(5)]
NAME = "rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf"
PATH = f"BooxCalendar/{NAME}"
SIDE_TABS = ["Q1", "Q2", "Q3", "Q4", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
             "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _page(doc, lines):
    page = doc.new_page(width=442, height=592)
    y = 30
    for line in lines:
        page.insert_text((30, y), line, fontsize=11)
        y += 15
    return page


def _mos_heading(d):
    return [str(d.day), d.strftime("%A"), d.strftime("%B"),
            "Calendar", "To Do", "Notes", *SIDE_TABS]


def build_mos(path, day_body=None, reflect_body=None, notes_per_day=1):
    doc = pymupdf.open()
    _page(doc, ["2027"])  # title: year alone
    _page(doc, ["2027", "January", "February", "March"])  # annual-ish
    idx = {"day": {}, "reflect": {}, "notes": {}}
    for d in DATES:
        idx["day"][d] = doc.page_count
        body = (day_body or {}).get(d, ["Schedule", "8 AM", "9 AM", "10 AM",
                    "Top priorities", "□", "□", "Notes | More", "Reflect",
                    "All notes", "January", "W", "S", "M", "T", "W", "T", "F", "S"])
        _page(doc, [*_mos_heading(d), *body])
    for d in DATES:
        idx["reflect"][d] = doc.page_count
        body = (reflect_body or {}).get(d, ["Goals", "Daily log",
                    "Things I'm grateful for",
                    "The best thing that happened today"])
        _page(doc, [*_mos_heading(d), *body])
    for d in DATES:
        idx["notes"][d] = doc.page_count
        for _ in range(notes_per_day):
            _page(doc, _mos_heading(d))  # blank daily-notes page
    index_page = doc.page_count
    _page(doc, ["Index Notes", "Calendar", "To Do", "Notes", *SIDE_TABS,
                *[f"{n:02d}" for n in range(1, 39)]])
    _page(doc, ["Note 1", "Calendar", "To Do", "Notes", *SIDE_TABS])
    # Hyperlink graph like the real dailycal: each daily page links
    # More -> its notes page, Reflect -> its reflect page,
    # All notes -> the shared index (never day-bound).
    for d in DATES:
        page = doc[idx["day"][d]]
        for x, (label, target) in enumerate(
            [("More", idx["notes"][d]), ("Reflect", idx["reflect"][d]),
             ("All notes", index_page)]
        ):
            rect = pymupdf.Rect(30 + x * 90, 540, 110 + x * 90, 558)
            page.insert_text((rect.x0, 554), label, fontsize=11)
            page.insert_link(
                {"kind": pymupdf.LINK_GOTO, "from": rect, "page": target,
                 "to": pymupdf.Point(0, 0)}
            )
    doc.save(path)
    doc.close()
    return idx


@pytest.fixture
def mos(tmp_path):
    path = tmp_path / NAME
    return path, build_mos(path)


def test_mos_page_map(mos):
    path, idx = mos
    with pymupdf.open(path) as doc:
        page_map = derive_page_map(doc)
    for d in DATES:
        assert page_map.pages[idx["day"][d]].kind == "day"
        assert page_map.pages[idx["day"][d]].date == d
        assert page_map.pages[idx["reflect"][d]].kind == "reflect"
        assert page_map.pages[idx["reflect"][d]].date == d
        assert page_map.pages[idx["notes"][d]].kind == "notes"
        assert page_map.pages[idx["notes"][d]].date == d
    kinds = [p.kind for p in page_map.pages.values()]
    assert "notes-index" in kinds and "note" in kinds


def test_mos_last_day_glyph_merged_heading_still_day(tmp_path):
    """Real failure: 2027-12-31 notes page appeared twice (day page
    436 + notes page 1166). Headings pick up appended icon glyphs
    ("Scheduleg", "Top prioritiesQ"); any single day signal, or the
    hour labels alone, must classify the page as day."""
    last = DATES[-1]
    for body in (["Scheduleg", "8 AM", "9 AM", "10 AM"],
                 ["Top prioritiesQ", "□", "□"],
                 ["8 AM", "9 AM", "10 AM", "11 AM"]):
        path = tmp_path / NAME
        idx = build_mos(path, day_body={last: body})
        with pymupdf.open(path) as doc:
            page_map = derive_page_map(doc)
        assert page_map.pages[idx["day"][last]].kind == "day"
        assert page_map.pages[idx["notes"][last]].kind == "notes"


def test_mos_duplicate_notes_resolved_by_section_position(tmp_path):
    """Even with no extractable body signals at all on the last
    date's day (or reflect) page, the duplicated notes kind is
    resolved by section position instead of refusing the planner:
    the earlier duplicate takes the kind that date is missing."""
    last = DATES[-1]
    path = tmp_path / NAME
    idx = build_mos(path, day_body={last: []})
    with pymupdf.open(path) as doc:
        page_map = derive_page_map(doc)
    assert page_map.pages[idx["day"][last]].kind == "day"
    assert page_map.pages[idx["reflect"][last]].kind == "reflect"
    assert page_map.pages[idx["notes"][last]].kind == "notes"

    idx = build_mos(path, reflect_body={last: []})
    with pymupdf.open(path) as doc:
        page_map = derive_page_map(doc)
    assert page_map.pages[idx["day"][last]].kind == "day"
    assert page_map.pages[idx["reflect"][last]].kind == "reflect"
    assert page_map.pages[idx["notes"][last]].kind == "notes"


def test_mos_multiple_notes_pages_per_day_tolerated(tmp_path):
    """pages_per_day > 1 is a legitimate template option; extra
    notes pages for a date keep kind notes, no refusal."""
    path = tmp_path / NAME
    idx = build_mos(path, notes_per_day=3)
    with pymupdf.open(path) as doc:
        page_map = derive_page_map(doc)
    for d in DATES:
        kinds = [p.kind for p in page_map.by_date(d)]
        assert kinds == ["day", "notes", "notes", "notes", "reflect"]
        assert page_map.pages[idx["notes"][d]].kind == "notes"


def test_mos_folder_mode_registers_not_ignored(mos, tmp_path):
    path, idx = mos
    fake = FakeDavMulti()
    fake.files[PATH] = (path, '"m1"')
    lines = []
    poller = make_poller(
        tmp_path, fake, "", planner_dir="BooxCalendar",
        output_path="BooxCalendar/Extracts",
    )
    poller.log = lines.append
    assert poller.poll_once().initialized
    scope = poller.state.data["planners"][PATH]
    assert scope["webdav_etag"] == '"m1"'
    assert "ignored_etag" not in scope
    assert f"registered planner (baseline): {PATH}" in lines

    new = tmp_path / "new.pdf"
    scribble(path, new, [idx["day"][date(2027, 1, 2)]])
    fake.files[PATH] = (new, '"m2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [date(2027, 1, 2)]
    stem = NAME[:-4]
    assert f"BooxCalendar/Extracts/{stem}/ics/2027-01-02.ics" in fake.uploads


def test_legacy_ignored_marker_retries_after_upgrade(mos, tmp_path):
    """Klopper state: file ignored by the old classifier, etag
    unchanged. The upgraded poller must retry it, not skip forever."""
    path, _idx = mos
    fake = FakeDavMulti()
    fake.files[PATH] = (path, '"m1"')
    poller = make_poller(
        tmp_path, fake, "", planner_dir="BooxCalendar",
        output_path="BooxCalendar/Extracts",
    )
    scope = poller.state.for_planner(PATH).data
    scope["ignored_etag"] = '"m1"'
    scope["ignored_reason"] = (
        "notes page for 2027-12-31 appears twice (436 and 1166); "
        "refusing to guess"
    )
    scope["ignored_version"] = "pagemap-v3"
    poller.state.save()
    assert poller.poll_once().initialized
    scope = poller.state.data["planners"][PATH]
    assert scope["webdav_etag"] == '"m1"'
    assert "ignored_etag" not in scope

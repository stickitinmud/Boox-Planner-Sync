import pymupdf
import pytest

from boox_planner_sync.pagemap import PageMapError, derive_page_map, parse_date
from conftest import DATES


def test_parse_date_formats():
    from datetime import date

    assert parse_date("Tuesday 2 January 2027") == date(2027, 1, 2)
    assert parse_date("January 2, 2027") == date(2027, 1, 2)
    assert parse_date("2027-01-02") == date(2027, 1, 2)
    assert parse_date("2. Januar 2027") == date(2027, 1, 2)
    assert parse_date("no date here") is None


@pytest.mark.parametrize("fixture", ["variant_a", "variant_b"])
def test_map_derived_for_both_variants(fixture, request):
    """Hot-swap proof: same code maps two different planner layouts."""
    path, idx = request.getfixturevalue(fixture)
    with pymupdf.open(path) as doc:
        page_map = derive_page_map(doc)
    assert page_map.dates() == DATES
    for d in DATES:
        pages = page_map.by_date(d)
        assert [p.kind for p in pages] == ["day", "notes", "reflect"]
        assert pages[0].page == idx["day"][d]
        assert pages[1].page == idx["notes"][d]
        assert pages[2].page == idx["reflect"][d]


def test_duplicate_day_date_tolerated_first_wins(tmp_path):
    # Duplicates are allowed: keep the first dated page, never
    # refuse the whole planner over one duplicated date.
    doc = pymupdf.open()
    for _ in range(2):
        page = doc.new_page()
        page.insert_text((40, 60), "2 January 2027")
    path = tmp_path / "dup.pdf"
    doc.save(path)
    doc.close()
    with pymupdf.open(path) as doc:
        page_map = derive_page_map(doc)
    assert page_map.pages[0].kind == "day"
    assert page_map.pages[1].kind != "day"


def test_non_planner_rejected(tmp_path):
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), "hello")
    path = tmp_path / "x.pdf"
    doc.save(path)
    doc.close()
    with pymupdf.open(path) as doc, pytest.raises(PageMapError):
        derive_page_map(doc)

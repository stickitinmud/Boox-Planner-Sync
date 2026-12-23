"""Hyperlink-graph mapper primary, text fallback.

Regression: Dec 31 daily p.436 misread as notes colliding with
true More p.1166; index/notes after must not inherit Dec 31.
Catalog: catalog/dailycal-2027-map.json sections/days reproduced
generically (synthetic fixture + example PDF when present).
"""

import json
from datetime import date
from pathlib import Path

import pymupdf
import pytest

from boox_planner_sync.pagemap import derive_page_map
from test_mos_dailycal import DATES, build_mos

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = (
    REPO / "examples" / "planners"
    / "rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf"
)
CATALOG = REPO / "catalog" / "dailycal-2027-map.json"


def test_synthetic_dailycal_link_graph_authority(tmp_path):
    # Last day body blank: text alone classifies it as notes
    # (the Dec 31 error); More/Reflect/All-notes links must win.
    path = tmp_path / "dailycal.pdf"
    idx = build_mos(path, day_body={DATES[-1]: []})
    with pymupdf.open(path) as doc:
        pm = derive_page_map(doc)
    last = DATES[-1]
    assert pm.pages[idx["day"][last]].kind == "day"
    assert pm.pages[idx["day"][last]].date == last
    assert pm.pages[idx["notes"][last]].kind == "notes"
    assert pm.pages[idx["notes"][last]].date == last
    assert pm.pages[idx["reflect"][last]].kind == "reflect"
    toc = pm.meta_toc()
    assert toc["validation"]["days"] == 5
    assert toc["validation"]["unique_daily"] == 5
    assert toc["validation"]["all_notes_shared"] is True
    # Index + Note 1 undated, never inherit last date.
    for info in pm.pages.values():
        if info.kind in ("notes-index", "note"):
            assert info.date is None


@pytest.mark.skipif(not EXAMPLE.exists(), reason="example planner not present")
def test_example_dailycal_reproduces_catalog():
    catalog = json.loads(CATALOG.read_text())
    with pymupdf.open(EXAMPLE) as doc:
        assert doc.page_count == 1283
        assert sum(len(list(p.annots() or [])) for p in doc) == 0  # blank
        pm = derive_page_map(doc)
    toc = pm.meta_toc(EXAMPLE.name)
    assert toc["sections"] == catalog["sections"]
    assert toc["days"] == catalog["days"]
    assert toc["validation"]["days"] == 365
    assert toc["validation"]["unique_daily"] == 365
    assert toc["validation"]["unique_reflect"] == 365
    assert toc["validation"]["unique_more"] == 365
    assert toc["validation"]["unclassified"] == 0
    dec31 = [d for d in toc["days"] if d["date"] == "2027-12-31"][0]
    assert dec31 == {
        "date": "2027-12-31", "weekday": "Friday", "daily_page": 436,
        "reflect_page": 801, "more_notes_page": 1166, "all_notes_page": 1167,
    }
    assert pm.pages[435].kind == "day" and pm.pages[435].date == date(2027, 12, 31)
    assert pm.pages[1165].kind == "notes" and pm.pages[1165].date == date(2027, 12, 31)
    for info in pm.pages.values():
        if info.page >= 1166:  # pp.1167+ index/indexed notes
            assert info.date is None
    assert len(toc["quarters"]) == 4
    assert len(toc["months"]) == 12
    assert len(toc["weeks"]) == 53


def test_cli_map_toc_and_summary(tmp_path, capsys):
    from boox_planner_sync.cli import main

    path = tmp_path / "dailycal.pdf"
    build_mos(path)
    assert main(["map", str(path), "--summary"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["validation"]["days"] == 5
    assert main(["map", str(path), "--toc"]) == 0
    toc = json.loads(capsys.readouterr().out)
    assert len(toc["days"]) == 5 and toc["sections"]

import json
from datetime import date

from boox_planner_sync.ics import build_ics, build_range_ics
from boox_planner_sync.pipeline import process
from boox_planner_sync.provenance import undated_fallback
from boox_planner_sync.state import State
from conftest import scribble

TODAY = date(2026, 12, 23)
JAN2 = date(2027, 1, 2)


def test_undated_fallback_flagged():
    p = undated_fallback(TODAY, page=0, kind="cover")
    assert p.record() == {
        "date": "2026-12-23",
        "source": "fallback-today",
        "undated": True,
        "page": 1,
        "kind": "cover",
    }
    assert "undated=true" in p.line()


def test_day_ics_provenance():
    ics = build_ics(JAN2, 0, "x.pdf", ["day"]).replace("\r\n ", "")
    assert "Provenance: date=2027-01-02 source=printed-date undated=false" in ics
    assert "source=date-range-cells" in build_range_ics(
        JAN2,
        date(2027, 1, 5),
        0,
        "x.pdf",
        "month",
        provenance={
            "date": "2027-01-02",
            "source": "date-range-cells",
            "undated": False,
            "page": 2,
            "kind": "month",
        },
    )


def test_cover_ink_emits_undated_extract(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    scribble(base, new, [0, idx["day"][JAN2]])
    r = process(new, tmp_path / "out", State(tmp_path / "s.json"), baseline_pdf=base, today=TODAY)
    assert r.days[0].provenance["source"] == "printed-date"
    assert r.days[0].provenance["undated"] is False
    page = [p for p in r.pages if p.kind == "cover"][0]
    assert page.provenance["undated"] is True
    assert page.provenance["date"] == "2026-12-23"
    assert page.extract_path.name == "2026-12-23-cover-0001-undated.pdf"
    assert page.extract_path.exists()
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["pages"][0]["provenance"]["undated"] is True
    assert manifest["days"][0]["provenance"]["date"] == "2027-01-02"

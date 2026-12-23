"""Stroke-timestamp provenance, erase-X revision/conflict flag,
touched-pages-only logging, breadcrumb-free planner mapping."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pymupdf

from boox_planner_sync.pagemap import derive_page_map
from boox_planner_sync.pipeline import process
from boox_planner_sync.provenance import stroke_timestamp
from boox_planner_sync.state import State
from conftest import scribble
from test_multi_planner import FakeDavMulti, make_poller
from test_reflect_index_lookup import _indexed_planner
from test_retroactive_routing import DAY, circle_x, erase_where, run, variant, writing

REPO = Path(__file__).resolve().parent.parent
DAILYCAL = (
    REPO / "examples" / "planners" / "rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf"
)


def test_stroke_timestamp_parses_boox_stamp():
    doc = pymupdf.open()
    page = doc.new_page()
    annot = page.add_ink_annot([[(10, 10), (50, 10)]])
    annot.set_info({"title": "1", "modDate": "D:20261220101500"})
    annot.update()
    stamp = stroke_timestamp(page)
    assert stamp is not None and stamp.date() == date(2026, 12, 20)


def test_undated_indexed_note_prefers_stroke_timestamp_over_sync(tmp_path):
    path = _indexed_planner(tmp_path)
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process(path, out, State(state_path), today=date(2026, 12, 23))
    doc = pymupdf.open(path)
    page = doc[6]  # notes index, entry 1 title ink, written Dec 20
    annot = page.add_ink_annot([[(90, 106), (150, 108), (210, 106)]])
    annot.set_info({"title": "1", "modDate": "D:20261220101500"})
    annot.update()
    doc.saveIncr()
    doc.close()
    result = process(path, out, State(state_path), today=date(2026, 12, 23))
    page_result = result.pages[0]
    record = page_result.index_records[0]
    assert record["date"] is None  # entry itself still undated
    assert record["stroke_date"] == "2026-12-20"
    assert record["provenance"]["source"] == "stroke-timestamp"
    assert record["provenance"]["date"] == "2026-12-20"  # not sync date
    assert record["provenance"]["undated"] is True
    assert page_result.provenance["source"] == "stroke-timestamp"
    assert "2026-12-20-notes-index" in page_result.extract_path.name
    assert page_result.extract_path.name.endswith("-undated.pdf")


def test_erase_x_revision_same_uid_sequence_plus_one(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def work(doc, i):
        writing(doc, i["day"][DAY])
        circle_x(doc, i["day"][DAY], 18, 195)

    v1, _ = variant(tmp_path, "v1.pdf", work)
    day1 = run(tmp_path, v1, baseline=base).days[0]
    assert day1.routes == ["work"] and day1.sequence == 0
    uid = day1.route_event_uids["work"]
    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: cx < 29)
    day = run(tmp_path, v2).days[0]
    assert day.routes == ["personal"]
    assert day.sequence == day1.sequence + 1
    assert day.route_event_uids["personal"] == uid  # same UID, revision


def test_all_ink_erased_flags_conflict_entry_kept(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def work(doc, i):
        writing(doc, i["day"][DAY])
        circle_x(doc, i["day"][DAY], 18, 195)

    v1, _ = variant(tmp_path, "v1.pdf", work)
    run(tmp_path, v1, baseline=base)
    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: True)
    day = run(tmp_path, v2).days[0]
    assert day.skipped_erasure is True
    assert day.conflict is not None
    assert day.conflict.startswith("all-ink-erased-entry-kept")


def test_logging_touched_pages_only(variant_a, tmp_path):
    base_a, idx_a = variant_a
    fake = FakeDavMulti()
    fake.files["BooxCalendar/2027.pdf"] = (base_a, '"x1"')
    lines: list[str] = []
    poller = make_poller(
        tmp_path, fake, "", planner_dir="BooxCalendar", output_path="BooxCalendar/Extracts"
    )
    poller.log = lines.append
    poller.poll_once()
    lines.clear()
    jan2 = date(2027, 1, 2)
    new_a = tmp_path / "na.pdf"
    scribble(base_a, new_a, [idx_a["day"][jan2]])
    fake.files["BooxCalendar/2027.pdf"] = (new_a, '"x2"')
    poller.poll_once()
    processed = [line for line in lines if line.startswith("processed planner:")]
    assert processed
    assert f"touched page(s) {idx_a['day'][jan2] + 1};" in processed[0]


def test_dailycal_pdf_has_no_breadcrumbs_and_still_maps():
    # The months-on-side/dailycal PDF carries no breadcrumb header
    # (year/month/weekday lines) on day/reflect/notes pages; the
    # mapper must not depend on one.
    with pymupdf.open(DAILYCAL) as doc:
        page_map = derive_page_map(doc)
        for page_no in (71, 436, 801):  # Jan 1 day / reflect / notes
            lines = [line.strip() for line in doc[page_no].get_text().splitlines()[:3]]
            assert not (len(lines) >= 2 and lines[0] == "2027" and lines[1] == "January")
    kinds = {}
    for info in page_map.pages.values():
        if info.date is not None:
            kinds[info.kind] = kinds.get(info.kind, 0) + 1
    assert kinds == {"day": 365, "reflect": 365, "notes": 365}

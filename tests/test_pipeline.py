from datetime import date

import pymupdf

from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State
from conftest import erase, scribble

JAN2 = date(2027, 1, 2)
JAN4 = date(2027, 1, 4)


def run(tmp_path, baseline, new):
    return process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=baseline,
    )


def test_delta_grouped_by_page_date(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    # Touch Jan 2 day+notes+reflect and Jan 4 notes only.
    scribble(
        base,
        new,
        [idx["day"][JAN2], idx["notes"][JAN2], idx["reflect"][JAN2],
         idx["notes"][JAN4]],
    )
    result = run(tmp_path, base, new)

    assert [d.date for d in result.days] == [JAN2, JAN4]
    jan2, jan4 = result.days
    assert jan2.kinds == ["day", "notes", "reflect"]
    assert jan2.pages == [idx["day"][JAN2], idx["notes"][JAN2],
                          idx["reflect"][JAN2]]
    # Jan 4: only its notes page carries ink, so only that page is extracted.
    assert jan4.kinds == ["notes"]
    assert result.unmapped_changed == []

    with pymupdf.open(jan2.extract_path) as extract:
        assert extract.page_count == 3
    ics = jan2.ics_path.read_text()
    assert "UID:planner-2027-01-02@boox-planner-sync" in ics
    assert "SEQUENCE:0" in ics
    assert "DTSTART;VALUE=DATE:20270102" in ics
    assert "DTEND;VALUE=DATE:20270103" in ics
    assert "METHOD:CANCEL" not in ics


def test_no_change_no_output(variant_a, tmp_path):
    base, _ = variant_a
    result = run(tmp_path, base, base)
    assert result.changed == []
    assert result.days == []


def test_revision_bumps_sequence_same_uid(variant_a, tmp_path):
    base, idx = variant_a
    state_path = tmp_path / "state" / "state.json"
    out = tmp_path / "out"

    v1 = tmp_path / "v1.pdf"
    scribble(base, v1, [idx["day"][JAN2]])
    r1 = process(v1, out, State(state_path), baseline_pdf=base)
    assert r1.days[0].sequence == 0

    v2 = tmp_path / "v2.pdf"
    scribble(v1, v2, [idx["notes"][JAN2]])
    r2 = process(v2, out, State(state_path))  # baseline from state
    assert [d.date for d in r2.days] == [JAN2]
    assert r2.days[0].sequence == 1
    # Extract now shows the full day (day + notes), same UID.
    assert r2.days[0].kinds == ["day", "notes"]
    ics = r2.days[0].ics_path.read_text()
    assert "UID:planner-2027-01-02@boox-planner-sync" in ics
    assert "SEQUENCE:1" in ics


def test_erasure_never_deletes(variant_a, tmp_path):
    base, idx = variant_a
    state_path = tmp_path / "state" / "state.json"
    out = tmp_path / "out"

    v1 = tmp_path / "v1.pdf"
    scribble(base, v1, [idx["day"][JAN2], idx["reflect"][JAN2]])
    r1 = process(v1, out, State(state_path), baseline_pdf=base)
    extract_before = r1.days[0].extract_path.read_bytes()
    ics_before = r1.days[0].ics_path.read_text()

    v2 = tmp_path / "v2.pdf"
    erase(v1, v2, [idx["day"][JAN2], idx["reflect"][JAN2]])
    r2 = process(v2, out, State(state_path))

    assert len(r2.days) == 1
    assert r2.days[0].skipped_erasure is True
    # Existing extract and event untouched, nothing cancelled/deleted.
    assert r1.days[0].extract_path.read_bytes() == extract_before
    assert r1.days[0].ics_path.read_text() == ics_before


def test_first_run_initializes_baseline(variant_b, tmp_path):
    base, _ = variant_b
    result = process(
        base, tmp_path / "out", State(tmp_path / "state" / "state.json")
    )
    assert result.initialized is True
    assert result.days == []

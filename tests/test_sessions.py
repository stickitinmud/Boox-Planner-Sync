"""Session grouping: bracket + touched notes/reflect -> session extract.

A bracket is a session boundary. When a day has bracket(s) and the
same sync touches that day's notes/reflect pages, each bracket gets a
flattened extract at extracts/YYYY/MM/YYYY-MM-DD-HHMM.pdf holding the
day schedule page plus the touched notes/reflect pages. Multiple
brackets each get an extract with the same touched pages attached.
Day extract, all-day ICS and timed bracket ICS are unchanged.
"""

import json
from datetime import date

import pymupdf

from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State
from conftest import scribble

JAN2 = date(2027, 1, 2)


def _bracket(page, y_top, y_bottom):
    page.add_ink_annot([[(14, y_top), (14, y_bottom)]])  # vertical
    page.add_ink_annot([[(14, y_top), (30, y_top)]])  # top cap
    page.add_ink_annot([[(14, y_bottom), (30, y_bottom)]])  # bottom cap


def _ink(page):
    page.add_ink_annot([[(85, 150), (150, 153), (220, 147)]])


def _bracket_and_touch(src, dst, idx, aux_kinds=("notes",), day=JAN2):
    """Variant A/B day page: bracket spanning the first two hour rows
    (10:00-11:00 in A, 09:00-10:00 in B), ink on the given aux pages."""
    doc = pymupdf.open(src)
    page = doc[idx["day"][day]]
    _bracket(page, 70, 110)
    _ink(page)
    for kind in aux_kinds:
        _ink(doc[idx[kind][day]])
    doc.save(dst)
    doc.close()


def _run(tmp_path, baseline, new, state_name="state"):
    return process(
        new,
        tmp_path / "out",
        State(tmp_path / state_name / "state.json"),
        baseline_pdf=baseline,
    )


def test_bracket_plus_notes_and_reflect_emits_session_extract(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _bracket_and_touch(base, new, idx, aux_kinds=("notes", "reflect"))

    result = _run(tmp_path, base, new)
    day = result.days[0]

    session_path = tmp_path / "out" / "extracts" / "2027" / "01" / "2027-01-02-1000.pdf"
    assert day.session_extract_paths == [session_path]
    assert len(day.sessions) == 1
    session = day.sessions[0]
    assert (session.date, session.start, session.end) == (JAN2, "10:00", "11:00")
    assert session.extract_path == session_path
    assert session.pages == [idx["day"][JAN2], idx["notes"][JAN2], idx["reflect"][JAN2]]
    with pymupdf.open(session_path) as extract:
        assert extract.page_count == 3  # day + touched notes + touched reflect
        # Flattened like the day extract: images, no annotations.
        assert all(page.get_images() for page in extract)
        assert all(not list(page.annots() or []) for page in extract)

    # Day extract, all-day ICS and timed bracket ICS unchanged.
    assert day.extract_path == tmp_path / "out" / "extracts" / "2027" / "01" / "2027-01-02.pdf"
    with pymupdf.open(day.extract_path) as extract:
        assert extract.page_count == 3
    assert "UID:planner-2027-01-02@boox-planner-sync" in day.ics_path.read_text()
    assert len(day.timed_ics_paths) == 1
    assert "DTSTART:20270102T100000" in day.timed_ics_paths[0].read_text()

    record = {
        "date": "2027-01-02",
        "start": "10:00",
        "end": "11:00",
        "extract": "extracts/2027/01/2027-01-02-1000.pdf",
        "pages": [p + 1 for p in session.pages],
        "provenance": {
            "date": "2027-01-02",
            "source": "printed-date",
            "undated": False,
            "page": session.pages[0] + 1,
            "kind": "day",
        },
        "page_provenance": [
            {
                "date": "2027-01-02",
                "source": "printed-date",
                "undated": False,
                "page": session.pages[0] + 1,
                "kind": "day",
            },
            {
                "date": "2027-01-02",
                "source": "link-target",
                "undated": False,
                "page": session.pages[1] + 1,
                "kind": "notes",
            },
            {
                "date": "2027-01-02",
                "source": "link-target",
                "undated": False,
                "page": session.pages[2] + 1,
                "kind": "reflect",
            },
        ],
    }
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["days"][0]["sessions"] == [record]
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["days"]["2027-01-02"]["sessions"] == [record]
    extract_events = [h for h in state["history"] if h["event"] == "extract"]
    assert extract_events[-1]["sessions"] == [record]


def test_bracket_without_aux_touched_emits_no_session(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _bracket_and_touch(base, new, idx, aux_kinds=())

    day = _run(tmp_path, base, new).days[0]

    assert day.sessions == []
    assert day.session_extract_paths == []
    assert len(day.timed_ics_paths) == 1  # timed bracket ICS still emitted
    assert not (tmp_path / "out" / "extracts" / "2027" / "01" / "2027-01-02-1000.pdf").exists()
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["days"][0]["sessions"] == []


def test_notes_touched_without_bracket_emits_no_session(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["notes"][JAN2]])

    day = _run(tmp_path, base, new).days[0]

    assert day.sessions == []
    assert day.session_extract_paths == []
    assert day.extract_path.exists()


def test_reflect_only_touched_attaches_reflect(variant_b, tmp_path):
    base, idx = variant_b
    new = tmp_path / "new.pdf"
    _bracket_and_touch(base, new, idx, aux_kinds=("reflect",))

    day = _run(tmp_path, base, new).days[0]

    # Variant B rows start at 09:00, so the session file is -0900.
    session_path = tmp_path / "out" / "extracts" / "2027" / "01" / "2027-01-02-0900.pdf"
    assert day.session_extract_paths == [session_path]
    assert day.sessions[0].pages == [idx["day"][JAN2], idx["reflect"][JAN2]]
    with pymupdf.open(session_path) as extract:
        assert extract.page_count == 2


def test_multiple_brackets_each_get_extract_with_same_pages(variant_a, tmp_path):
    base, idx = variant_a
    # Variant A prints only 10:00/11:00; add 12:00/13:00 rows to the
    # baseline so a second bracket has rows to span.
    extended = tmp_path / "extended.pdf"
    doc = pymupdf.open(base)
    page = doc[idx["day"][JAN2]]
    page.insert_text((40, 132), "12:00", fontsize=14)
    page.insert_text((40, 156), "13:00", fontsize=14)
    doc.save(extended)
    doc.close()

    new = tmp_path / "new.pdf"
    doc = pymupdf.open(extended)
    page = doc[idx["day"][JAN2]]
    _bracket(page, 70, 110)  # 10:00-11:00
    _bracket(page, 118, 158)  # 12:00-13:00
    _ink(page)
    _ink(doc[idx["notes"][JAN2]])
    doc.save(new)
    doc.close()

    day = _run(tmp_path, extended, new).days[0]

    assert [(s.start, s.end) for s in day.sessions] == [("10:00", "11:00"), ("12:00", "13:00")]
    assert [p.name for p in day.session_extract_paths] == [
        "2027-01-02-1000.pdf",
        "2027-01-02-1200.pdf",
    ]
    # Same touched pages attached to each bracket's extract.
    assert day.sessions[0].pages == day.sessions[1].pages
    for path in day.session_extract_paths:
        with pymupdf.open(path) as extract:
            assert extract.page_count == 2  # day + notes
    assert len(day.timed_ics_paths) == 2
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert [s["start"] for s in manifest["days"][0]["sessions"]] == ["10:00", "12:00"]


def test_bracket_from_earlier_sync_bounds_later_notes(variant_a, tmp_path):
    base, idx = variant_a
    state_path = tmp_path / "state" / "state.json"
    out = tmp_path / "out"

    v1 = tmp_path / "v1.pdf"
    _bracket_and_touch(base, v1, idx, aux_kinds=())
    r1 = process(v1, out, State(state_path), baseline_pdf=base)
    assert r1.days[0].sessions == []

    # Notes arrive in a later sync; the day page itself is untouched,
    # but its bracket still bounds the session.
    v2 = tmp_path / "v2.pdf"
    scribble(v1, v2, [idx["notes"][JAN2]])
    r2 = process(v2, out, State(state_path))

    day = r2.days[0]
    assert [p.name for p in day.session_extract_paths] == ["2027-01-02-1000.pdf"]
    assert day.sessions[0].pages == [idx["day"][JAN2], idx["notes"][JAN2]]
    state = json.loads(state_path.read_text())
    assert state["days"]["2027-01-02"]["sessions"][0]["start"] == "10:00"


def test_bracket_ics_sequence_bumps_and_session_updates_on_later_poll(variant_a, tmp_path):
    base, idx = variant_a
    first = tmp_path / "first.pdf"
    _bracket_and_touch(base, first, idx, aux_kinds=("notes",))
    day1 = _run(tmp_path, base, first).days[0]
    ics1 = day1.timed_ics_paths[0].read_text()
    session_bytes1 = day1.session_extract_paths[0].read_bytes()

    # Later poll: more annotations inside the session (notes page).
    second = tmp_path / "second.pdf"
    doc = pymupdf.open(first)
    page = doc[idx["notes"][JAN2]]
    page.add_ink_annot([[(85, 200), (160, 205), (240, 198)]])
    doc.save(second)
    doc.close()
    day2 = process(second, tmp_path / "out", State(tmp_path / "state" / "state.json")).days[0]
    ics2 = day2.timed_ics_paths[0].read_text()

    uid = "UID:planner-2027-01-02-1000@boox-planner-sync"
    assert uid in ics1 and uid in ics2  # same event identity

    def seq(text):
        return int(next(x.split(":")[1] for x in text.splitlines() if x.startswith("SEQUENCE")))

    seq1, seq2 = seq(ics1), seq(ics2)
    assert seq2 == seq1 + 1
    assert day2.session_extract_paths == day1.session_extract_paths
    assert day2.session_extract_paths[0].read_bytes() != session_bytes1

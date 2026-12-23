"""2026.pdf regressions: duplicate Dec 31, flat vertices, GUI restart.

- Dec 31 day page (436) + dated notes page (1166) + notes-index /
  Note 1-4 section: planner must register, 436 stays day, 1166
  stays dated notes, numbered notes stay undated and their ink
  processes as note pages.
- Flat-vertex annotations (polygon/square) crashed signatures
  with "cannot unpack non-iterable float object".
- Pull+Poll must restart the GUI so new code/buttons appear.
"""

from datetime import date

import pymupdf

from boox_planner_sync.diff import annot_points, page_signature
from boox_planner_sync.pagemap import derive_page_map
from conftest import scribble
from test_gui import make_app
from test_mos_dailycal import build_mos
from test_multi_planner import FakeDavMulti, make_poller


def test_annot_points_all_vertex_shapes():
    assert annot_points([[(1, 2), (3, 4)], [(5, 6)]]) == [(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)]
    assert annot_points([(1, 2), (3, 4)]) == [(1.0, 2.0), (3.0, 4.0)]  # flat polygon
    assert annot_points([1, 2, 3, 4]) == [(1.0, 2.0), (3.0, 4.0)]  # flat numbers
    assert annot_points(None) == [] and annot_points([]) == []
    assert annot_points(["junk", None]) == []


def test_flat_vertex_annotation_signature_no_crash(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    page.add_polygon_annot([(60, 60), (160, 60), (110, 140)])
    page.add_rect_annot(pymupdf.Rect(60, 200, 160, 260))
    page.add_ink_annot([[(60, 300), (160, 308)]])
    sig = page_signature(page)
    assert sig.ink_points >= 5
    doc.close()


def _build_2026_like(path):
    """MOS planner + notes-index + Note 1-4, Dec-31-style duplicate:
    last day page body signals blank, so it classifies as notes and
    duplicates the real dated notes page."""
    idx = build_mos(path, day_body={date(2027, 1, 5): []})
    doc = pymupdf.open(path)
    # build_mos already ends index + Note 1; append Note 2-4.
    note_pages = {1: doc.page_count - 1}
    for n in (2, 3, 4):
        note_pages[n] = doc.page_count
        page = doc.new_page(width=442, height=592)
        page.insert_text((30, 30), f"Note {n}", fontsize=11)
    doc.saveIncr()
    doc.close()
    return idx, note_pages


def test_duplicate_dec31_tolerated_notes_1_to_4_undated(tmp_path):
    path = tmp_path / "2026.pdf"
    idx, note_pages = _build_2026_like(path)
    with pymupdf.open(path) as doc:
        page_map = derive_page_map(doc)
    last = date(2027, 1, 5)
    assert page_map.pages[idx["day"][last]].kind == "day"  # 436 kept
    assert page_map.pages[idx["notes"][last]].kind == "notes"  # 1166 dated notes
    assert page_map.pages[idx["notes"][last]].date == last
    for n, page in note_pages.items():
        info = page_map.pages[page]
        assert info.kind == "note" and info.date is None
        assert info.meta["note_number"] == n
    assert "notes-index" in [p.kind for p in page_map.pages.values()]


def test_notes_1_to_4_ink_processes_as_note_pages(tmp_path):
    path = tmp_path / "2026.pdf"
    _idx, note_pages = _build_2026_like(path)
    fake = FakeDavMulti()
    fake.files["BooxCalendar/2026.pdf"] = (path, '"a1"')
    poller = make_poller(
        tmp_path, fake, "", planner_dir="BooxCalendar",
        output_path="BooxCalendar/Extracts",
    )
    assert poller.poll_once().initialized
    scope = poller.state.data["planners"]["BooxCalendar/2026.pdf"]
    assert "ignored_etag" not in scope

    new = tmp_path / "new.pdf"
    scribble(path, new, [note_pages[n] for n in (1, 2, 3, 4)])
    fake.files["BooxCalendar/2026.pdf"] = (new, '"a2"')
    result = poller.poll_once()
    assert sorted(p.kind for p in result.pages) == ["note"] * 4
    assert sorted(p.page for p in result.pages) == sorted(note_pages.values())


def test_gui_pull_poll_schedules_restart_and_button(tmp_path):
    calls = []
    result = make_app(tmp_path, calls).run_action("pull-poll")
    assert result["ok"] is True
    assert result["gui_restart"]["scheduled"] is True
    assert any(c[0] == "systemd-run" and "restart" in c for c in calls)
    # Restart GUI action + button present.
    result = make_app(tmp_path, calls).run_action("restart-gui")
    assert result["ok"] is True and result["gui_restart"]["scheduled"] is True
    from boox_planner_sync.gui import PAGE

    assert 'id="restart-gui"' in PAGE and "Restart GUI" in PAGE


def test_gui_no_restart_when_pull_fails(tmp_path):
    calls = []
    result = make_app(tmp_path, calls, fail_on=["git", "pull"]).run_action("pull-poll")
    assert result["ok"] is False
    assert "gui_restart" not in result
    assert not any(c[0] == "systemd-run" for c in calls)

"""GUI checklist mismatch card: provenance, crop, extract, labels.

Sean 2026-12-24: entry OCR "Let's ." score 0.364 from the
Jan 13 page, no way to see the original, and "Use Google:
this is a task" button wording was confusing.
"""

import base64
import json

import pymupdf

from boox_planner_sync.checklist import ChecklistConfig, ChecklistSlot
from boox_planner_sync.checklist_sync import (
    apply_observations, checklist_state, read_planner_checklist,
    resolve_mismatch)
from boox_planner_sync.gui import PAGE, GuiApp
from boox_planner_sync.state import State


def _obs(text="Let's .", day="2027-01-13", slot=3, thumb=None):
    slot_obj = ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": day, "page": 84, "kind": "day",
                    "slot": slot, "box_source": "printed"},
        checkbox=pymupdf.Rect(0, 0, 11, 11),
        row=pymupdf.Rect(0, 0, 200, 20))
    return {"slot": slot_obj, "state": "open", "ocr_text": text,
            "ink_thumbnail_b64": thumb}


def test_mismatch_record_carries_provenance_and_thumbnail(tmp_path):
    st = State(tmp_path / "state.json")
    thumb = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    apply_observations(st, [_obs(thumb=thumb)],
                       ChecklistConfig(enabled=True),
                       google_titles=["Lets go"],
                       allow_backfill=True)
    (m,) = checklist_state(st)["mismatches"]
    assert m["ocr_text"] == "Let's ."
    assert m["provenance"] == {
        "date": "2027-01-13", "page": 84, "slot": 3,
        "section": "Top Priorities",
        "source": "planner-top-priorities",
        "box_source": "printed", "file_stem": None}
    assert m["ink_thumbnail_b64"] == thumb


def _app(tmp_path, state_data):
    state_path = tmp_path / "state" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state_data))
    return GuiApp(repo=tmp_path, state_path=state_path, environ={})


def test_gui_backfills_provenance_from_task_record(tmp_path):
    uid = "planner-task-2027-01-13-tp3@boox-planner-sync"
    app = _app(tmp_path, {"checklist": {
        "tasks": {uid: {
            "task_uid": uid, "title": "Let's .", "state": "open",
            "source": "planner-top-priorities",
            "provenance": {"date": "2027-01-13", "page": 84,
                           "slot": 3, "box_source": "printed"}}},
        # Old-style record: no provenance, no thumbnail.
        "mismatches": [{"task_uid": uid, "ocr_text": "Let's .",
                        "best_score": 0.364,
                        "candidates": ["this is a task"]}]}})
    (m,) = app.checklist_mismatches()["mismatches"]
    assert m["provenance_known"] is True
    assert m["provenance"]["date"] == "2027-01-13"
    assert m["provenance"]["page"] == 84
    assert m["provenance"]["slot"] == 3
    assert m["provenance"]["section"] == "Top Priorities"
    assert m["ink_thumbnail_b64"] is None
    assert m["extract_available"] is False


def test_gui_backfills_from_uid_page_honestly_unknown(tmp_path):
    uid = "planner-task-2027-01-13-tph2@boox-planner-sync"
    app = _app(tmp_path, {"checklist": {
        "tasks": {},
        "mismatches": [{"task_uid": uid, "ocr_text": "Let's .",
                        "best_score": 0.364, "candidates": []}]}})
    (m,) = app.checklist_mismatches()["mismatches"]
    assert m["provenance"]["date"] == "2027-01-13"
    assert m["provenance"]["slot"] == 2
    assert m["provenance"]["page"] is None  # never recorded
    assert m["provenance"]["box_source"] == "hand-drawn"


def test_gui_unknown_origin_and_junk_thumbnail_dropped(tmp_path):
    app = _app(tmp_path, {"checklist": {
        "tasks": {},
        "mismatches": [{"task_uid": "u1", "ocr_text": "Zebra",
                        "candidates": ["Call Steve", 42],
                        "ink_thumbnail_b64": "not-a-png",
                        "secret": "must not leak"}]}})
    (m,) = app.checklist_mismatches()["mismatches"]
    assert m["provenance_known"] is False
    assert m["ink_thumbnail_b64"] is None
    # Implausible candidate filtered; diagnosis says why.
    assert m["candidates"] == []
    assert m["diagnosis"]["category"] == "correct-no-existing-match"
    assert "secret" not in m


def test_extract_pdf_found_in_local_out_and_traversal_refused(tmp_path):
    extract = (tmp_path / "state" / "work" / "out" / "2027x"
               / "extracts" / "2027" / "01" / "2027-01-13.pdf")
    extract.parent.mkdir(parents=True)
    extract.write_bytes(b"%PDF-fake")
    app = _app(tmp_path, {"checklist": {"tasks": {}, "mismatches": []}})
    assert app.find_extract_pdf("2027-01-13") == extract.resolve()
    assert app.find_extract_pdf("2027-01-14") is None
    for bad in ("../2027-01-13", "2027-01-13/../../etc/passwd",
                "2027/01/13", "", None, "2027-1-3"):
        assert app.find_extract_pdf(bad) is None


def test_extract_symlink_escaping_root_refused(tmp_path):
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-secret")
    link = (tmp_path / "state" / "work" / "out" / "extracts"
            / "2027" / "01" / "2027-01-13.pdf")
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    app = _app(tmp_path, {"checklist": {"tasks": {}, "mismatches": []}})
    assert app.find_extract_pdf("2027-01-13") is None


def test_resolve_mismatch_searches_planner_scopes(tmp_path):
    uid = "planner-task-2027-01-13-tp3@boox-planner-sync"
    st = State(tmp_path / "state.json")
    scope = st.for_planner("BooxCalendar/2027x.pdf")
    cs = checklist_state(scope)
    cs["tasks"][uid] = {"task_uid": uid, "title": "Let's .",
                        "state": "open"}
    cs["mismatches"] = [{"task_uid": uid, "ocr_text": "Let's ."}]
    assert resolve_mismatch(st, uid, "google:this is a task")
    assert cs["tasks"][uid]["title"] == "this is a task"
    assert cs["mismatches"] == []


def test_button_labels_unambiguous():
    assert "Keep OCR text:" in PAGE
    assert "This is existing Google task:" in PAGE
    assert "Use Google:" not in PAGE
    assert "Keep server/OCR" not in PAGE
    # Date prominent first, bare score, no "best score" fluff.
    assert "below threshold" in PAGE
    assert "best score" not in PAGE
    assert "best fuzzy" not in PAGE


def test_dismiss_scoped_mismatch_persists_and_never_requeues(tmp_path):
    # Sean 2026-12-24: Dismiss on Jan 13 "Let's ." did nothing.
    # Mismatch lived in a per-planner scope; resolve only
    # checked top-level and the UI swallowed the failure.
    st = State(tmp_path / "state.json")
    scope = st.for_planner("BooxCalendar/2027x.pdf")
    cfg = ChecklistConfig(enabled=True)
    apply_observations(scope, [_obs()], cfg,
                       google_titles=["Lets go"],
                       allow_backfill=True)
    cs = checklist_state(scope)
    (m,) = cs["mismatches"]
    assert resolve_mismatch(st, m["task_uid"], "dismiss") is True
    assert cs["mismatches"] == []
    assert cs["dismissed_mismatches"]
    # Next poll re-reading the same slot/text: task exists, and
    # even if it were recreated the dismissal key suppresses
    # re-queueing the same reading.
    apply_observations(scope, [_obs()], cfg,
                       google_titles=["Lets go"],
                       allow_backfill=True)
    assert cs["mismatches"] == []
    del cs["tasks"][m["task_uid"]]
    apply_observations(scope, [_obs()], cfg,
                       google_titles=["Lets go"],
                       allow_backfill=True)
    assert cs["mismatches"] == []
    # A different reading of the same slot may queue again.
    del cs["tasks"][m["task_uid"]]
    apply_observations(scope, [_obs(text="Go lets")], cfg,
                       google_titles=["Lets go"],
                       allow_backfill=True)
    assert len(cs["mismatches"]) == 1


def test_dismiss_without_task_record_still_works(tmp_path):
    st = State(tmp_path / "state.json")
    cs = checklist_state(st)
    cs["mismatches"] = [{"task_uid": "orphan", "ocr_text": "Let's ."}]
    assert resolve_mismatch(st, "orphan", "dismiss") is True
    assert cs["mismatches"] == []
    assert resolve_mismatch(st, "nope", "dismiss") is False


def test_extract_endpoint_http_token_and_traversal(tmp_path):
    import threading
    import urllib.error
    import urllib.request

    from boox_planner_sync.gui import make_server

    extract = (tmp_path / "state" / "work" / "out" / "extracts"
               / "2027" / "01" / "2027-01-13.pdf")
    extract.parent.mkdir(parents=True)
    extract.write_bytes(b"%PDF-fake-extract")
    state_path = tmp_path / "state" / "state.json"
    state_path.write_text(json.dumps(
        {"checklist": {"tasks": {}, "mismatches": []}}))
    app = GuiApp(repo=tmp_path, state_path=state_path,
                 environ={"BPS_GUI_TOKEN": "tok"})
    server = make_server("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def fetch(path, headers=None):
        req = urllib.request.Request(base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        code, _ = fetch("/api/checklist/extract?date=2027-01-13")
        assert code == 401  # token header required
        code, body = fetch("/api/checklist/extract?date=2027-01-13",
                           {"X-BPS-Token": "tok"})
        assert code == 200 and body == b"%PDF-fake-extract"
        code, _ = fetch(
            "/api/checklist/extract?date=..%2F..%2Fstate.json",
            {"X-BPS-Token": "tok"})
        assert code == 404
    finally:
        server.shutdown()


def test_read_planner_checklist_captures_ink_thumbnail(tmp_path):
    # Real ink on a synthetic day page is covered elsewhere;
    # here the thumbnail helper path via a minimal doc with a
    # stamp annotation row is exercised through _obs instead.
    # Assert the helper itself renders + caps.
    from boox_planner_sync.checklist_sync import _ink_thumbnail_b64

    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    shape = page.new_shape()
    shape.draw_polyline([(180, 100), (220, 90), (260, 105)])
    shape.finish(color=(0, 0, 0), width=1.5)
    shape.commit()
    thumb = _ink_thumbnail_b64(page, pymupdf.Rect(170, 80, 300, 120))
    assert thumb is not None
    assert base64.b64decode(thumb).startswith(b"\x89PNG")
    assert callable(read_planner_checklist)

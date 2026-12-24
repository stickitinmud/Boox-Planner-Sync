"""Mismatch diagnosis: plain reason per queue entry, no queue
for no-plausible-candidate readings (Jan 13 "Let's ." 0.364)."""

import json

import pymupdf

from boox_planner_sync import stats
from boox_planner_sync.checklist import ChecklistConfig, ChecklistSlot
from boox_planner_sync.checklist_sync import (
    apply_observations, checklist_state)
from boox_planner_sync.gui import GuiApp
from boox_planner_sync.state import State
from boox_planner_sync.tasklist import diagnose_title_match


def _obs(text, slot=3, day="2027-01-13", box="printed", conf=None,
         force=False):
    slot_obj = ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": day, "page": 84, "kind": "day",
                    "slot": slot, "box_source": box},
        checkbox=pymupdf.Rect(0, 0, 11, 11),
        row=pymupdf.Rect(0, 0, 200, 20), box_source=box)
    return {"slot": slot_obj, "state": "open", "ocr_text": text,
            "ocr_confidence": conf, "force_add": force}


def test_lets_no_plausible_match_auto_creates_not_queued(tmp_path):
    st = State(tmp_path / "state.json")
    summary = apply_observations(
        st, [_obs("Let's .", conf=0.9)], ChecklistConfig(enabled=True),
        google_titles=["this is a task", "Call Steve"],
        allow_backfill=True)
    cs = checklist_state(st)
    assert cs["mismatches"] == []
    assert summary["auto_created_no_match"] == 1
    assert summary["mismatch_diagnoses"] == {
        "correct-no-existing-match": 1}
    assert cs["mismatch_diagnosis_counts"][
        "correct-no-existing-match"] == 1
    (task,) = cs["tasks"].values()
    assert task["title"] == "Let's ."


def test_old_lets_entry_auto_dismissed_next_poll(tmp_path):
    st = State(tmp_path / "state.json")
    cs = checklist_state(st)
    cs["mismatches"] = [{
        "task_uid": "planner-task-2027-01-13-tp3@boox-planner-sync",
        "ocr_text": "Let's .", "best_score": 0.364,
        "candidates": ["this is a task"]}]
    summary = apply_observations(
        st, [], ChecklistConfig(enabled=True), google_titles=[])
    assert cs["mismatches"] == []
    assert summary["auto_dismissed_mismatches"] == 1
    assert cs["dismissed_mismatches"][0]["choice"] == "auto-dismiss"


def test_diagnosis_categories():
    d = diagnose_title_match("Call Ste", ["Call Steve"], 0.95,
                             ocr_confidence=0.4)
    assert d["category"] == "ocr-misread-likely"
    assert d["action"] == "queue" and "misread" in d["plain_reason"]
    d = diagnose_title_match("Call Steve", ["Call Steve", "Call Steven"],
                             0.75)
    assert d["category"] in ("duplicate-tuple-exists", "ambiguous-near-tie")
    d = diagnose_title_match("call steve!", ["Call Steve"], 0.75)
    assert d["category"] == "case-punctuation-only"
    assert d["action"] == "auto-adopt"
    d = diagnose_title_match("Buy milk", ["Buy milk", "Buy milk "], 0.75)
    assert d["action"] != "auto-adopt" or d["category"] == \
        "duplicate-tuple-exists"
    # Near-tie above threshold is never auto-merged.
    d = diagnose_title_match("Call Stev", ["Call Steve", "Call Steva"],
                             0.75)
    assert d["category"] == "ambiguous-near-tie"
    assert d["action"] == "queue"
    d = diagnose_title_match("Zebra", ["Call Steve"], 0.75,
                             ocr_confidence=0.3)
    assert d["category"] == "ocr-misread-no-candidate"
    assert d["action"] == "auto-create-new"
    d = diagnose_title_match("123", ["123"], 0.75, duplicate=True)
    assert d["category"] == "duplicate-tuple-exists"


def test_queued_entry_carries_diagnosis_and_plausible_candidates(tmp_path):
    st = State(tmp_path / "state.json")
    apply_observations(
        st, [_obs("Call Ste", conf=0.4)],
        ChecklistConfig(enabled=True, fuzzy_threshold=0.95),
        google_titles=["Call Steve", "Zebra quantum", "Buy milk"],
        allow_backfill=True)
    (m,) = checklist_state(st)["mismatches"]
    assert m["diagnosis"]["category"] == "ocr-misread-likely"
    assert m["reason"] == "ocr-misread-likely"
    assert m["candidates"] == ["Call Steve"]  # not arbitrary slice
    assert m["candidate_scores"][0]["score"] > 0.8


def test_slot_bleed_hand_drawn_adjacent_duplicate_queued(tmp_path):
    st = State(tmp_path / "state.json")
    # Hand-drawn slot 2 first (phantom), printed slot 3 same text.
    apply_observations(
        st, [_obs("Buy milk", slot=2, box="hand-drawn"),
             _obs("Buy milk", slot=3)],
        ChecklistConfig(enabled=True),
        google_titles=["Call Steve"], allow_backfill=True)
    cats = [m["diagnosis"]["category"]
            for m in checklist_state(st)["mismatches"]]
    assert "slot-bleed-phantom" in cats


def test_force_add_duplicate_never_queued(tmp_path):
    st = State(tmp_path / "state.json")
    apply_observations(
        st, [_obs("123", force=True)], ChecklistConfig(enabled=True),
        google_titles=["123"], allow_backfill=True)
    assert checklist_state(st)["mismatches"] == []
    assert len(checklist_state(st)["tasks"]) == 1


def test_gui_diagnosis_for_old_entry_and_aggregate_counts(tmp_path):
    uid = "planner-task-2027-01-13-tp3@boox-planner-sync"
    state_path = tmp_path / "state" / "state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({"checklist": {
        "tasks": {}, "mismatch_diagnosis_counts": {
            "correct-no-existing-match": 4},
        "mismatches": [{"task_uid": uid, "ocr_text": "Let's .",
                        "best_score": 0.364,
                        "candidates": ["this is a task"]}]}}))
    app = GuiApp(repo=tmp_path, state_path=state_path, environ={})
    view = app.checklist_mismatches()
    (m,) = view["mismatches"]
    assert m["diagnosis"]["category"] == "correct-no-existing-match"
    assert "no plausible" in m["diagnosis"]["plain_reason"]
    assert m["candidates"] == []
    assert view["diagnosis_counts"] == {"correct-no-existing-match": 1}
    assert view["diagnosis_counts_cumulative"] == {
        "correct-no-existing-match": 4}


def test_stats_aggregate_diagnosis_counts():
    stats.start_run()
    stats.record_mismatch_diagnosis("ambiguous-near-tie")
    stats.record_mismatch_diagnosis("ambiguous-near-tie")
    stats.record_mismatch_diagnosis("correct-no-existing-match")
    snap = stats.finish_run(outcome="ok")
    assert snap["mismatch_diagnoses"] == {
        "ambiguous-near-tie": 2, "correct-no-existing-match": 1}
    assert stats.sanitize(snap)["mismatch_diagnoses"] == \
        snap["mismatch_diagnoses"]

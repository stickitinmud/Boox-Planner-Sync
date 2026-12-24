from datetime import date

import pymupdf

from boox_planner_sync.checklist import (
    ChecklistSlot,
    classify_done,
    classify_slots,
)
from boox_planner_sync.tasklist import fuzzy_title_match, render_mirror, task_record


def test_square_open_done_and_border_touch():
    box = pymupdf.Rect(20, 20, 31, 31)
    assert classify_done(box, []) == "open"
    assert classify_done(
        box,
        [pymupdf.Rect(20, 20, 21, 31)],
    ) == "open"
    assert classify_done(
        box,
        [pymupdf.Rect(22, 22, 29, 29)],
        min_ink=1.0,
    ) == "done"


def test_planner_slot_identity_and_empty_slot():
    slot = ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": "2027-01-10", "page": 81, "kind": "day", "slot": 2},
        checkbox=pymupdf.Rect(20, 20, 31, 31),
        row=pymupdf.Rect(20, 10, 180, 40),
    )
    assert slot.task_uid == "planner-task-2027-01-10-tp2@boox-planner-sync"
    assert classify_slots([slot], []) == {slot.task_uid: "empty"}


def test_todo_slot_identity():
    slot = ChecklistSlot(
        source="todo-pdf",
        provenance={
            "file_stem": "to-do",
            "page": 3,
            "row": 5,
        },
        checkbox=pymupdf.Rect(36, 108, 47, 119),
        row=pymupdf.Rect(36, 108, 330, 134),
    )
    assert slot.task_uid == "todo-task-to-do-p3-r5@boox-planner-sync"


def test_fuzzy_google_text_wins_when_unique():
    candidate, score = fuzzy_title_match(
        "Call Stve at 2 PM",
        ["Call Steve at 2 PM", "Buy groceries"],
    )
    assert candidate == "Call Steve at 2 PM"
    assert score >= 0.75


def test_fuzzy_multiple_equal_candidates_are_mismatch():
    candidate, _score = fuzzy_title_match("Call", ["Call", "Call"])
    assert candidate is None


def test_running_mirror_and_done_log_text():
    task = task_record(
        task_uid="planner-task-2027-01-10-tp1@boox-planner-sync",
        title="Call bank",
        state="open",
        source="planner-top-priorities",
        provenance={"date": "2027-01-10", "slot": 1},
        now="2027-01-10T12:00:00Z",
    )
    text = render_mirror({task["task_uid"]: task}, date(2027, 1, 10))
    assert "Open tasks (updated" in text
    assert "[ ] Call bank" in text


def test_ink_length_tick_vs_crossing():
    from boox_planner_sync.checklist import classify_done, ink_length_in_rect
    box = pymupdf.Rect(20, 20, 31, 31)
    tick = [[(21, 26), (24, 30), (30, 21)]]
    assert ink_length_in_rect(box, tick) >= 4.0
    assert classify_done(box, [], polylines=tick) == "done"
    crossing = [[(0, 25), (60, 25)]]  # long writing stroke through box
    # segment midpoint outside padded box: contributes ~0
    assert classify_done(box, [], polylines=crossing) in ("open", "ambiguous")
    assert classify_done(box, [], polylines=[[(22, 22), (23, 23)]]) == "ambiguous"


def test_fuzzy_threshold_adjustable():
    from boox_planner_sync.checklist import ChecklistConfig
    from boox_planner_sync.tasklist import fuzzy_title_match
    assert ChecklistConfig.from_env({}).fuzzy_threshold == 0.75
    assert ChecklistConfig.from_env(
        {"BPS_CHECKLIST_FUZZY_THRESHOLD": "0.60"}).fuzzy_threshold == 0.60
    assert ChecklistConfig.from_env(
        {"BPS_CHECKLIST_FUZZY_THRESHOLD": "junk"}).fuzzy_threshold == 0.75
    assert fuzzy_title_match("Call Stve", ["Call Steve"], 0.99)[0] is None
    assert fuzzy_title_match("Call Stve", ["Call Steve"], 0.60)[0] == "Call Steve"


def test_todo_slots_from_generated_pdf(tmp_path):
    import subprocess, sys
    from boox_planner_sync.checklist import todo_slots
    out = tmp_path / "todo.pdf"
    subprocess.run([sys.executable, "scripts/make_todo_pdf.py", str(out), "2"],
                   check=True, capture_output=True)
    doc = pymupdf.open(out)
    slots = todo_slots(doc[0], 1, "todo")
    assert len(slots) >= 10
    assert slots[0].task_uid == "todo-task-todo-p1-r1@boox-planner-sync"

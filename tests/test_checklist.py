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

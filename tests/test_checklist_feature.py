from datetime import date

import pymupdf

from boox_planner_sync.carryover import (
    deterministic_annotation_id,
    sunday_for_week,
)
from boox_planner_sync.checklist import (
    classify_checkbox,
    planner_task_uid,
    todo_task_uid,
)
from boox_planner_sync.tasklist import (
    fuzzy_match_google,
    render_text_mirror,
    task_text_similarity,
    upsert_task,
)


def test_square_checkbox_done_open_and_border_negative():
    box = pymupdf.Rect(20, 20, 31, 31)
    assert classify_checkbox(box, []) == "empty"
    assert classify_checkbox(box, [pymupdf.Rect(25, 25, 27, 27)]) == "done"
    # Ink in the border band only is a negative and cannot complete.
    assert classify_checkbox(box, [pymupdf.Rect(20, 24, 21.2, 26)]) == "empty"


def test_deterministic_ids_and_fuzzy_google_identity():
    day = date(2026, 12, 21)
    assert planner_task_uid(day, 2) == ("planner-task-2026-12-21-tp2@boox-planner-sync")
    assert todo_task_uid("todo-2027", 3, 7) == ("todo-task-todo-2027-p3-r7@boox-planner-sync")
    item, status = fuzzy_match_google(
        "Buy milks",
        [{"title": "Buy milk"}, {"title": "Call dentist"}],
        threshold=0.75,
    )
    assert status == "matched"
    assert item["title"] == "Buy milk"
    assert task_text_similarity("Buy milk", "Buy milks") >= 0.75


def test_mirror_is_deterministic_and_done_is_not_resurrected():
    tasks = {}
    record = {
        "task_uid": "planner-task-2026-12-21-tp1@boox-planner-sync",
        "title": "Prepare report",
        "state": "open",
        "completed_at": None,
        "google_order": 1,
    }
    upsert_task(tasks, record)
    assert "[ ] Prepare report" in render_text_mirror(tasks)
    record["state"] = "done"
    record["completed_at"] = "2026-12-22T10:00:00Z"
    upsert_task(tasks, record)
    record["state"] = "open"
    upsert_task(tasks, record)
    assert tasks[record["task_uid"]]["state"] == "done"


def test_carryover_is_weekly_and_deterministic():
    saturday = date(2026, 12, 26)
    assert sunday_for_week(saturday) == date(2026, 12, 27)
    uid = "planner-task-2026-12-21-tp1@boox-planner-sync"
    assert deterministic_annotation_id("2026-W52", uid) == deterministic_annotation_id(
        "2026-W52", uid
    )

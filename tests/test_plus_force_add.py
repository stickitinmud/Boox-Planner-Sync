"""Plus placement semantics (2026-12-24, Jan 15 page).

Plus ON the printed checkbox = force-add even if the title
already exists (deliberate duplicate). Plus beside the box is
title text "+123"; a tall standalone t beside is "t 123".
Plain duplicates are suppressed across dates, whitespace-
insensitively: plain "123" on Jan 15 does not submit when
"123" / "1 2 3" already exists from Jan 14.
"""
import pymupdf

from boox_planner_sync.checklist import (
    ChecklistConfig, ChecklistSlot, apply_leading_glyph,
    checkbox_report, classify_slots, leading_plus_or_t,
    normalize_task_title, plus_on_checkbox)
from boox_planner_sync.checklist_sync import (
    apply_observations, checklist_state)
from boox_planner_sync.state import State

BOX = pymupdf.Rect(100, 100, 111, 111)
ROW = pymupdf.Rect(100, 98, 320, 114)


def slot(n=2, day="2027-01-15"):
    return ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": day, "page": 86, "kind": "day", "slot": n},
        checkbox=pymupdf.Rect(BOX), row=pymupdf.Rect(ROW))


def plus(cx, cy, arm=5):
    return [pymupdf.Rect(cx - 1, cy - arm, cx + 1, cy + arm),
            pymupdf.Rect(cx - arm, cy - 1, cx + arm, cy + 1)]


def digits(x=130):
    return [pymupdf.Rect(x + i * 8, 101, x + i * 8 + 5, 110)
            for i in range(3)]


def test_plus_on_checkbox_is_force_not_done():
    rects = plus(105.5, 105.5) + digits()
    assert plus_on_checkbox(slot(), rects)
    states = classify_slots([slot()], rects)
    assert states[slot().task_uid] == "open"  # not done
    report = checkbox_report([slot()], states, rects)
    assert report[0]["force_add"] is True
    assert report[0]["mark"] == "plus"


def test_tick_still_done_and_not_force():
    rects = [pymupdf.Rect(102, 104, 109, 110)] + digits()
    assert not plus_on_checkbox(slot(), rects)
    states = classify_slots([slot()], rects)
    assert states[slot().task_uid] == "done"


def test_plus_beside_box_is_title_text():
    rects = plus(120, 105.5) + digits(130)
    assert not plus_on_checkbox(slot(), rects)
    kind, _ = leading_plus_or_t(slot(), rects)
    assert kind == "plus"
    assert apply_leading_glyph("123", kind) == "+123"
    assert apply_leading_glyph("+123", kind) == "+123"


def test_tall_t_beside_box_is_t_title():
    # Vertical extends well below the row, crossbar up high.
    rects = [pymupdf.Rect(119, 100, 121, 122),
             pymupdf.Rect(115, 104, 125, 106)] + digits(134)
    kind, _ = leading_plus_or_t(slot(), rects)
    assert kind == "t"
    assert apply_leading_glyph("123", kind) == "t 123"


def test_t_of_a_word_is_not_split_off():
    # "task": t crossbar high but next letter hard against it.
    rects = [pymupdf.Rect(119, 100, 121, 112),
             pymupdf.Rect(115, 103, 125, 105),
             pymupdf.Rect(126, 103, 132, 111),
             pymupdf.Rect(134, 103, 140, 111)]
    kind, _ = leading_plus_or_t(slot(), rects)
    assert kind is None


def obs(n=2, day="2027-01-15", text="123", force=False):
    return {"slot": slot(n, day), "state": "open",
            "ocr_text": text, "force_add": force}


def test_plain_duplicate_across_dates_suppressed(tmp_path):
    st, cfg = State(tmp_path / "s.json"), ChecklistConfig(enabled=True)
    apply_observations(st, [obs(day="2027-01-14", text="123")], cfg,
                       allow_backfill=True)
    # Same title next day, whitespace variant: not submitted.
    r = apply_observations(st, [obs(text="1 2 3 ")], cfg,
                           allow_backfill=True)
    assert r["skipped_duplicate"] == 1 and r["new"] == 0
    assert len(checklist_state(st)["tasks"]) == 1


def test_plain_duplicate_of_google_title_suppressed(tmp_path):
    st, cfg = State(tmp_path / "s.json"), ChecklistConfig(enabled=True)
    r = apply_observations(st, [obs(text="1 2 3")], cfg,
                           google_titles=["123"], allow_backfill=True)
    assert r["skipped_duplicate"] == 1
    assert not checklist_state(st)["tasks"]


def test_force_add_bypasses_duplicate_suppression(tmp_path):
    st, cfg = State(tmp_path / "s.json"), ChecklistConfig(enabled=True)
    apply_observations(st, [obs(day="2027-01-14", text="123")], cfg,
                       allow_backfill=True)
    r = apply_observations(st, [obs(text="123", force=True)], cfg,
                           google_titles=["123"], allow_backfill=True)
    assert r["new"] == 1 and r["skipped_duplicate"] == 0
    tasks = list(checklist_state(st)["tasks"].values())
    assert len(tasks) == 2
    assert tasks[1]["force_add"] is True


def test_distinct_titles_not_suppressed(tmp_path):
    st, cfg = State(tmp_path / "s.json"), ChecklistConfig(enabled=True)
    apply_observations(st, [obs(day="2027-01-14", text="123")], cfg,
                       allow_backfill=True)
    r = apply_observations(
        st, [obs(n=4, text="+123"), obs(n=6, text="t 123")], cfg,
        allow_backfill=True)
    assert r["new"] == 2  # +123 and t 123 differ from plain 123


def test_google_force_add_posts_new_and_is_not_healed_away(tmp_path):
    from boox_planner_sync.google_adapter import GoogleClient, GoogleConfig
    calls = []
    existing = [{"id": "g123", "title": "123",
                 "due": "2027-01-15T00:00:00.000Z"}]

    def transport(method, url, headers, body):
        calls.append((method, url, body))
        if url.endswith("/users/@me/lists?maxResults=100"):
            return 200, {"items": [{"id": "L1", "title": "Boox-Planner"}]}
        if method == "GET":
            return 200, {"items": existing}
        if method == "POST":
            return 200, {"id": "g123force"}
        return 200, {}

    cfg = GoogleConfig(token_file=str(tmp_path / "t.json"),
                       checklist_tasks_list="Boox-Planner")
    client = GoogleClient(cfg, transport=transport)
    client._access_token = lambda force_refresh=False: "x"
    task = {"task_uid": "planner-task-2027-01-15-tp2@boox-planner-sync",
            "title": "123", "state": "open", "google_task_id": None,
            "force_add": True,
            "provenance": {"date": "2027-01-15", "slot": 2}}
    assert client.upsert_checklist_task(task) == "g123force"
    # Original's later sync must not delete the forced copy.
    original = dict(task, force_add=False, google_task_id="g123",
                    _preserve_duplicates=True,
                    task_uid="planner-task-2027-01-15-tp4@boox-planner-sync")
    assert client.upsert_checklist_task(original) == "g123"
    assert not [c for c in calls if c[0] == "DELETE"]


def test_normalize_whitespace_and_case():
    assert normalize_task_title("1 2 3 ") == normalize_task_title("123")
    assert normalize_task_title("Buy  Milk.") == \
        normalize_task_title("buy milk")
    assert normalize_task_title("+123") != normalize_task_title("123")

from datetime import datetime, timezone
from pathlib import Path

import pymupdf

from boox_planner_sync.carryover import carryover_due, run_carryover
from boox_planner_sync.checklist import ChecklistConfig, ChecklistSlot
from boox_planner_sync.checklist_sync import (
    apply_observations, checklist_state, resolve_mismatch,
    saturday_clearing, sync_tasks, write_mirrors)
from boox_planner_sync.state import State


def make_state(tmp_path):
    return State(tmp_path / "state.json")


def obs(uid_slot=1, state="open", text="Call Steve", day="2026-12-21"):
    slot = ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": day, "page": 10, "kind": "day", "slot": uid_slot},
        checkbox=pymupdf.Rect(0, 0, 11, 11), row=pymupdf.Rect(0, 0, 200, 20))
    return {"slot": slot, "state": state, "ocr_text": text}


def test_baseline_then_delivery(tmp_path):
    st, cfg = make_state(tmp_path), ChecklistConfig(enabled=True)
    s = apply_observations(st, [obs()], cfg)
    assert s["baseline"] and s["new"] == 1
    task = list(checklist_state(st)["tasks"].values())[0]
    assert task["baseline"] is True
    # done never reverts
    apply_observations(st, [obs(state="done")], cfg)
    apply_observations(st, [obs(state="open")], cfg)
    assert task["state"] == "done"


def test_fuzzy_adopt_and_mismatch_queue(tmp_path):
    st, cfg = make_state(tmp_path), ChecklistConfig(enabled=True)
    apply_observations(st, [obs(text="Call Stve")], cfg,
                       google_titles=["Call Steve"], allow_backfill=True)
    task = list(checklist_state(st)["tasks"].values())[0]
    assert task["title"] == "Call Steve" and task["title_source"] == "google-fuzzy"
    st2 = make_state(tmp_path / "b")
    # Plausible but below a strict threshold: queued, not merged.
    apply_observations(st2, [obs(text="Call Ste")],
                       ChecklistConfig(enabled=True, fuzzy_threshold=0.95),
                       google_titles=["Call Steve"], allow_backfill=True)
    assert checklist_state(st2)["mismatches"]
    uid = list(checklist_state(st2)["tasks"])[0]
    assert resolve_mismatch(st2, uid, "google:Call Steve")
    assert checklist_state(st2)["tasks"][uid]["title"] == "Call Steve"
    assert not checklist_state(st2)["mismatches"]


class FakeCaldav:
    def __init__(self): self.tasks = {}
    def upsert_checklist_task(self, task):
        t = dict(task)
        if self.tasks.get(task["task_uid"], {}).get("state") == "done":
            t["state"] = "done"  # manual completion read-back
        self.tasks[task["task_uid"]] = t
        return t


class FakeGoogle:
    def __init__(self): self.tasks = {}
    def list_checklist_tasks(self):
        return [{"title": t["title"], "status": "needsAction"}
                for t in self.tasks.values()]
    def upsert_checklist_task(self, task):
        self.tasks[task["task_uid"]] = dict(task)
        return "g1"
    def delete_checklist_task(self, uid):
        return self.tasks.pop(uid, None) is not None


class FakeDav:
    def __init__(self): self.files = {}
    def upload(self, src, path): self.files[path] = Path(src).read_text()
    def download(self, path, dest):
        if path not in self.files: raise FileNotFoundError(path)
        Path(dest).write_text(self.files[path])


def test_sync_mirrors_clearing(tmp_path):
    st, cfg = make_state(tmp_path), ChecklistConfig(enabled=True)
    apply_observations(st, [obs()], cfg, allow_backfill=True)
    cal, goo, dav = FakeCaldav(), FakeGoogle(), FakeDav()
    r = sync_tasks(st, cfg, cal, goo)
    assert r["caldav"] == 1 and r["google"] == 1 and not r["errors"]
    m = write_mirrors(st, cfg, dav, tmp_path)
    assert m["mirror"] and "[ ] Call Steve" in dav.files[cfg.text_path]
    # manual completion in Nextcloud suppresses / wins
    uid = list(checklist_state(st)["tasks"])[0]
    cal.tasks[uid]["state"] = "done"
    r = sync_tasks(st, cfg, cal, goo)
    assert r["manual_done"] == 1
    assert checklist_state(st)["tasks"][uid]["state"] == "done"
    m = write_mirrors(st, cfg, dav, tmp_path)
    assert m["donelog"] == 1 and "Call Steve" in dav.files[cfg.donelog_path]
    m2 = write_mirrors(st, cfg, dav, tmp_path)
    assert m2["donelog"] == 0  # idempotent
    c = saturday_clearing(st, goo)
    assert c["deleted_google"] == 1
    assert saturday_clearing(st, goo)["deleted_google"] == 0


def test_carryover_scheduling_and_gate(tmp_path):
    sat = datetime(2026, 12, 26, 21, 30)  # Saturday
    assert carryover_due(sat, None, True, False)["action"] == "run"
    assert carryover_due(sat, None, True, True)["action"] == "retry"
    assert carryover_due(sat, None, False, False)["action"] == "retry"
    mon = datetime(2026, 12, 28, 21, 30)
    assert carryover_due(mon, None, True, False)["action"] == "skip"
    st, cfg = make_state(tmp_path), ChecklistConfig(
        enabled=True, carryover_mode="annotation")
    apply_observations(st, [obs()], cfg, allow_backfill=True)
    doc = pymupdf.open(); page = doc.new_page()
    # gate closed (no merge test): no writes even when due
    r = run_carryover(st, cfg, page=page, zone_rect=pymupdf.Rect(0, 0, 300, 200),
                      now=sat, dry_run=False)
    assert r["gate_open"] is False and r["rendered"] == []
    assert list(page.annots() or []) == []
    # gate open: renders, deterministic, replace-not-stack
    checklist_state(st)["merge_test_passed"] = True
    r = run_carryover(st, cfg, page=page, zone_rect=pymupdf.Rect(0, 0, 300, 200),
                      now=sat, dry_run=False)
    assert len(r["rendered"]) == 1
    checklist_state(st)["carryover_last_week"] = None
    r2 = run_carryover(st, cfg, page=page, zone_rect=pymupdf.Rect(0, 0, 300, 200),
                       now=sat, dry_run=False)
    assert len(list(page.annots() or [])) == 1


def test_gui_mismatch_view_and_resolve(tmp_path):
    import json
    from boox_planner_sync.gui import GuiApp
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"checklist": {
        "tasks": {"u1": {"task_uid": "u1", "title": "Zebra", "state": "open"}},
        "mismatches": [{"task_uid": "u1", "ocr_text": "Zebra",
                        "candidates": ["Call Steve"]}]}}))
    app = GuiApp(repo=tmp_path, state_path=state_path, environ={})
    view = app.checklist_mismatches()
    assert view["open"] == 1 and len(view["mismatches"]) == 1
    assert app.resolve_checklist_mismatch("u1", "google:Call Steve")["ok"]
    assert app.checklist_mismatches()["mismatches"] == []

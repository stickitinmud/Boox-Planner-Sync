"""Per-poll OCR crop cache + unchanged Google sync skip.

Klopper 2026-12-24 21:49: one touched page (2027-01-18), 1 day
emitted, service consumed 7m48s CPU; no-change polls ~1.6s.
Audit: pipeline OCRs Top Priorities slots for the email
checklist, checklist sync then re-read the same slots, and
bracket/plus/envelope rows can repeat a schedule crop -- each
repeat a full TrOCR beam search on a T450 for a bit-identical
PNG. Identical crops within a poll must reach the engine once.
"""

from __future__ import annotations

import pymupdf
import pytest

from boox_planner_sync import stats
from boox_planner_sync.checklist import ChecklistConfig, ChecklistSlot
from boox_planner_sync.checklist_sync import (
    apply_observations, checklist_state, sync_tasks)
from boox_planner_sync.ocr import (
    _run_ocr, clear_ocr_cache, ocr_fn_for_cmd)
from boox_planner_sync.state import State


@pytest.fixture(autouse=True)
def _clean():
    clear_ocr_cache()
    stats.finish_run()
    yield
    clear_ocr_cache()
    stats.finish_run()


def counting_fn(payload="Call Steve"):
    calls = []

    def fn(png):
        calls.append(png)
        return {"text": payload, "confidence": 0.9,
                "alternatives": [], "tokens": [],
                "weakest_token": None}

    fn.calls = calls
    fn._bps_cache_key = ("test-engine", payload)
    return fn


def test_identical_crop_reaches_engine_once():
    fn = counting_fn()
    stats.start_run("poll")
    a = _run_ocr(b"png-slot-1", fn)
    b = _run_ocr(b"png-slot-1", fn)  # checklist sync re-read
    c = _run_ocr(b"png-slot-2", fn)
    assert a.text == b.text == "Call Steve" and c.text
    assert len(fn.calls) == 2
    snap = stats.finish_run()
    assert snap["ocr_crops"] == 3
    assert snap["ocr_cache_hits"] == 1
    assert snap["ocr_unique_crops"] == 2
    # Hit adds no chars/words/confidence double-count.
    assert snap["ocr_words"] == 4
    assert snap["ocr_confidence_count"] == 2


def test_separate_closures_same_cmd_share_cache(monkeypatch):
    # Pipeline and checklist sync build separate closures for the
    # same BPS_OCR_CMD; keying on closure identity would miss.
    seen = []
    import boox_planner_sync.ocr as ocr_mod

    def fake_default(png, cmd=None, force=False):
        seen.append(png)
        from boox_planner_sync.ocr import OcrResult
        return OcrResult("TASK", confidence=0.9)

    monkeypatch.setattr(ocr_mod, "default_ocr_result", fake_default)
    pipeline_fn = ocr_fn_for_cmd("trocr_ocr.py")
    checklist_fn = ocr_fn_for_cmd("trocr_ocr.py", force=True)
    assert _run_ocr(b"same", pipeline_fn).text == "TASK"
    assert _run_ocr(b"same", checklist_fn).text == "TASK"
    assert len(seen) == 1
    # A different engine command is a different reading.
    other_fn = ocr_fn_for_cmd("tesseract stdin stdout")
    _run_ocr(b"same", other_fn)
    assert len(seen) == 2


def test_failures_not_cached_and_clear_resets():
    calls = []

    def flaky(png):
        calls.append(png)
        return None if len(calls) == 1 else "recovered"

    flaky._bps_cache_key = ("test-engine", "flaky")

    assert _run_ocr(b"x", flaky) is None
    assert _run_ocr(b"x", flaky).text == "recovered"
    assert _run_ocr(b"x", flaky).text == "recovered"
    assert len(calls) == 2  # third served from cache
    clear_ocr_cache()  # poll boundary
    assert _run_ocr(b"x", flaky).text == "recovered"
    assert len(calls) == 3


def test_cached_result_is_a_copy():
    fn = counting_fn()
    a = _run_ocr(b"p", fn)
    a.text = "mutated by caller"
    b = _run_ocr(b"p", fn)
    assert b.text == "Call Steve"


def _obs(text="Call Steve"):
    slot = ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": "2026-12-21", "page": 10,
                    "kind": "day", "slot": 1},
        checkbox=pymupdf.Rect(0, 0, 11, 11),
        row=pymupdf.Rect(0, 0, 200, 20))
    return {"slot": slot, "state": "open", "ocr_text": text}


class FakeGoogle:
    def __init__(self):
        self.upserts = 0

    def list_checklist_tasks(self):
        return []

    def upsert_checklist_task(self, task):
        self.upserts += 1
        return "g1"


class FakeCaldav:
    def __init__(self):
        self.upserts = 0

    def upsert_checklist_task(self, task):
        self.upserts += 1
        return dict(task)


def test_unchanged_google_task_not_repatched(tmp_path):
    st = State(tmp_path / "state.json")
    cfg = ChecklistConfig(enabled=True)
    apply_observations(st, [_obs()], cfg, allow_backfill=True)
    goo, cal = FakeGoogle(), FakeCaldav()
    r1 = sync_tasks(st, cfg, cal, goo)
    assert r1["google"] == 1 and goo.upserts == 1
    # Next changed poll, task untouched: no Google PATCH.
    # CalDAV still upserts -- its GET is manual-done readback.
    r2 = sync_tasks(st, cfg, cal, goo)
    assert r2["google"] == 0 and r2["google_skipped"] == 1
    assert goo.upserts == 1 and cal.upserts == 2
    # Heal pass forces re-upsert (duplicate healing).
    r3 = sync_tasks(st, cfg, cal, goo, force=True)
    assert r3["google"] == 1 and goo.upserts == 2
    # A real change re-upserts without force.
    task = list(checklist_state(st)["tasks"].values())[0]
    task["state"] = "done"
    r4 = sync_tasks(st, cfg, cal, goo)
    assert r4["google"] == 1 and goo.upserts == 3

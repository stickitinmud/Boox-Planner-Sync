"""Stats for nerds: collector, poll persistence, GUI card."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from boox_planner_sync import stats
from boox_planner_sync.gui import PAGE, GuiApp
from boox_planner_sync.ocr import _run_ocr
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config, Poller
from conftest import scribble

JAN3 = date(2027, 1, 3)


def teardown_function():
    stats.finish_run()  # never leak a collector into other tests


def test_collector_aggregates_ocr_and_engine():
    stats.start_run("poll")
    stats.record_ocr("over the hill", 0.9, 0.8, False,
                     {"text": " 0", "probability": 0.31}, 1.5)
    stats.record_ocr("task", 0.5, 0.6, True,
                     {"text": "ta", "probability": 0.44}, 0.5)
    stats.record_ocr(None, None, None, False, None, 0.1)  # empty crop
    stats.record_engine(persistent=True, started=True, seconds=4.0)
    stats.record_engine(persistent=True, started=False, seconds=0.7)
    stats.record_engine(persistent=True, started=False, seconds=0.3)
    stats.record_engine(persistent=False, started=True, seconds=0.2)
    stats.record_glyphs(["envelope", "circle-x", "envelope"])
    stats.record_emails(2)
    stats.record_tasks(google=3, caldav=1)
    snap = stats.finish_run(outcome="changed")
    assert snap["outcome"] == "changed"
    assert snap["duration_seconds"] >= 0
    assert snap["ocr_crops"] == 3
    assert snap["ocr_words"] == 4
    assert snap["ocr_chars"] == len("over the hill") + len("task")
    assert snap["ocr_avg_confidence"] == 0.7
    assert snap["ocr_avg_raw_confidence"] == 0.7
    assert snap["ocr_confidence_count"] == 2
    assert snap["ocr_low_confidence"] == 1
    assert snap["weakest_token"] == {"text": " 0", "probability": 0.31}
    assert snap["ocr_engine_starts"] == 2  # persistent spawn + one-shot
    assert snap["ocr_engine_first_seconds"] == 4.0
    assert snap["ocr_engine_generation_seconds"] == 1.0
    assert snap["ocr_engine_requests"] == 3
    assert snap["ocr_oneshot_count"] == 1
    assert snap["glyphs_detected"] == 3
    assert snap["glyph_kinds"] == {"circle-x": 1, "envelope": 2}
    assert snap["emails_sent"] == 2
    assert snap["tasks_synced"] == 4
    # No OCR text / bodies in the snapshot.
    assert "over the hill" not in json.dumps(snap)


def test_record_hooks_noop_outside_run():
    assert stats.current() is None
    stats.record_ocr("x", 0.9, 0.9, False, None, 1.0)
    stats.record_engine(persistent=True, started=True, seconds=1.0)
    stats.record_emails(5)
    assert stats.finish_run() is None


def test_sanitize_allowlist_drops_secrets_and_junk():
    raw = {
        "kind": "poll", "outcome": "changed", "duration_seconds": 1.23456,
        "ocr_crops": 3, "ocr_avg_confidence": None,
        "glyph_kinds": {"envelope": 2, "bad": "x"},
        "weakest_token": {"text": " 0", "probability": 0.31, "body": "secret"},
        "body": "secret", "password": "hunter2", "ocr_text": "secret",
        "emails_sent": True,  # bool is not a count
    }
    out = stats.sanitize(raw)
    blob = json.dumps(out)
    assert "secret" not in blob and "hunter2" not in blob
    assert out["ocr_crops"] == 3
    assert out["ocr_avg_confidence"] is None
    assert out["glyph_kinds"] == {"envelope": 2}
    assert out["weakest_token"] == {"text": " 0", "probability": 0.31}
    assert "emails_sent" not in out
    assert stats.sanitize(None) is None
    assert stats.sanitize({}) is None
    assert stats.sanitize("nope") is None


def test_run_ocr_funnel_counts_crop():
    stats.start_run("poll")
    payload = {"text": "hello world", "confidence": 0.42,
               "alternatives": [],
               "tokens": [{"text": " hel", "probability": 0.3,
                           "position": 0, "char_offset": 0}],
               "weakest_token": {"text": " hel", "probability": 0.3}}
    result = _run_ocr(b"png", lambda png: payload)
    assert result is not None and result.text
    snap = stats.finish_run()
    assert snap["ocr_crops"] == 1
    assert snap["ocr_words"] == 2
    assert snap["ocr_low_confidence"] == 1  # 0.42 < 0.70 and token < 0.50
    assert snap["weakest_token"]["probability"] == 0.3


class FakeDav:
    def __init__(self, planner: Path):
        self.planner = planner
        self.current_etag = '"v1"'
        self.uploads: dict[str, bytes] = {}

    def etag(self, path):
        return self.current_etag

    def download(self, path, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.planner.read_bytes())

    def upload(self, src, path):
        self.uploads[path] = Path(src).read_bytes()


def make_poller(tmp_path, fake):
    config = Config(
        webdav_url="https://example.invalid/dav",
        username="u",
        password="p",
        planner_path="Planner/planner.pdf",
        stability_wait=0,
    )
    return Poller(config, State(tmp_path / "state" / "state.json"),
                  tmp_path / "work", client=fake, sleep=lambda _: None)


def test_poll_persists_last_run_stats(variant_a, tmp_path):
    base, idx = variant_a
    fake = FakeDav(base)
    poller = make_poller(tmp_path, fake)
    poller.poll_once()  # baseline
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    snap = state["last_run_stats"]
    assert snap["kind"] == "poll"
    assert snap["planners_checked"] == 1
    assert snap["duration_seconds"] >= 0
    assert snap["finished_at"]

    # No-change poll still records (duration/outcome), zeroed counters.
    assert poller.poll_once() is None
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    snap = state["last_run_stats"]
    assert snap["outcome"] == "no-change"
    assert snap["ocr_crops"] == 0
    assert snap["emails_sent"] == 0

    # Changed poll: pages/days counted.
    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["day"][JAN3]])
    fake.planner = new
    fake.current_etag = '"v2"'
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN3]
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    snap = state["last_run_stats"]
    assert snap["outcome"] == "changed"
    assert snap["pages_touched"] >= 1
    assert snap["days_emitted"] == 1
    assert "glyph_kinds" in snap and "weakest_token" in snap


def test_gui_status_and_page_carry_stats(tmp_path):
    (tmp_path / "state").mkdir()
    state = {
        "days": {}, "planners": {}, "history": [],
        "last_run_stats": {
            "kind": "poll", "outcome": "changed", "duration_seconds": 2.5,
            "ocr_crops": 7, "ocr_words": 20, "ocr_chars": 110,
            "ocr_avg_confidence": 0.83, "ocr_low_confidence": 1,
            "weakest_token": {"text": " 0", "probability": 0.31},
            "emails_sent": 1, "tasks_synced": 3,
            "body": "secret", "password": "hunter2",
        },
    }
    (tmp_path / "state" / "state.json").write_text(json.dumps(state))
    app = GuiApp(repo=tmp_path, environ={},
                 runner=lambda argv, cwd, timeout=900: __import__(
                     "subprocess").CompletedProcess(argv, 0, "", ""))
    status = app.status()
    blob = json.dumps(status)
    assert "secret" not in blob and "hunter2" not in blob
    assert status["last_run_stats"]["ocr_crops"] == 7
    assert status["last_run_stats"]["weakest_token"]["text"] == " 0"
    assert "Stats for nerds (last poll)" in PAGE
    assert 'id="stats"' in PAGE
    assert "renderStats(s.last_run_stats)" in PAGE

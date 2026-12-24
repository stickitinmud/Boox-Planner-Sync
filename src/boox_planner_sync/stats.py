"""Last-run "stats for nerds": lightweight poll metadata.

One in-memory collector per poll (module-global; the poller is
single-threaded). Hooks in ocr.py / webdav.py bump counters --
a few float adds and len() calls per crop, no I/O, no extra
subprocesses, nothing that would slow a small poller host. At
poll end the snapshot is persisted as ``state["last_run_stats"]``
(one JSON object, overwritten each poll) and the GUI renders it
as a card. Outside a poll (process/fixture replay/tests) every
record_* call is a no-op unless a run was started explicitly.

No secrets, no email bodies, no OCR text: counts, timings and
confidence aggregates only. The one text fragment kept is the
weakest token (a subword piece such as ``" 0"``), which is the
point of the stat; it is truncated on sanitize for the GUI.

Honest labels:
- ``ocr_engine_first_seconds`` is the first persistent-engine
  request of the poll: subprocess spawn + model load + first
  generation, inseparable from outside the engine process.
- ``ocr_engine_generation_seconds`` sums later persistent
  requests (generation + IPC). One-shot engines (tesseract)
  report ``ocr_oneshot_*`` instead; their per-crop time includes
  process spawn every time, by construction.
- ``tasks_synced`` counts checklist upserts actually pushed
  this poll (Google + CalDAV), not newly created tasks.
  ``tasks_sync_skipped`` counts unchanged Google tasks whose
  re-PATCH was skipped by signature (CalDAV still upserts:
  its GET is the manual-completion readback).
- ``ocr_crops`` counts crop requests at the OCR funnel;
  ``ocr_cache_hits`` of them were identical PNGs already read
  this poll (email checklist vs checklist sync read the same
  Top Priorities slots) and never reached the engine.
  ``ocr_unique_crops`` is what the engine actually read.
- ``emails_sent`` counts successful email jobs (one per
  date/route, cancellations included) plus queued retries that
  finally sent.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class RunStats:
    kind: str = "poll"
    started_at: str = field(default_factory=_now_iso)
    _t0: float = field(default_factory=time.monotonic, repr=False)
    outcome: str = "running"
    planners_checked: int = 0
    pages_touched: int = 0
    days_emitted: int = 0
    page_results: int = 0
    glyphs_detected: int = 0
    glyph_kinds: dict = field(default_factory=dict)
    ocr_crops: int = 0
    ocr_cache_hits: int = 0
    ocr_chars: int = 0
    ocr_words: int = 0
    ocr_seconds: float = 0.0
    _conf_sum: float = 0.0
    _conf_n: int = 0
    _raw_conf_sum: float = 0.0
    _raw_conf_n: int = 0
    ocr_low_confidence: int = 0
    weakest_token: dict | None = None
    ocr_engine_starts: int = 0
    ocr_engine_first_seconds: float | None = None
    ocr_engine_generation_seconds: float = 0.0
    ocr_engine_requests: int = 0
    ocr_oneshot_count: int = 0
    ocr_oneshot_seconds: float = 0.0
    emails_sent: int = 0
    deliveries_retried: int = 0
    tasks_synced_google: int = 0
    tasks_synced_caldav: int = 0
    tasks_sync_skipped: int = 0
    errors: int = 0
    mismatch_diagnoses: dict = field(default_factory=dict)

    def snapshot(self, outcome: str | None = None) -> dict:
        if outcome is not None:
            self.outcome = outcome
        return {
            "kind": self.kind,
            "started_at": self.started_at,
            "finished_at": _now_iso(),
            "duration_seconds": round(time.monotonic() - self._t0, 3),
            "outcome": self.outcome,
            "planners_checked": self.planners_checked,
            "pages_touched": self.pages_touched,
            "days_emitted": self.days_emitted,
            "page_results": self.page_results,
            "glyphs_detected": self.glyphs_detected,
            "glyph_kinds": dict(sorted(self.glyph_kinds.items())),
            "ocr_crops": self.ocr_crops,
            "ocr_cache_hits": self.ocr_cache_hits,
            "ocr_unique_crops": self.ocr_crops - self.ocr_cache_hits,
            "ocr_chars": self.ocr_chars,
            "ocr_words": self.ocr_words,
            "ocr_seconds": round(self.ocr_seconds, 3),
            "ocr_avg_confidence": (
                round(self._conf_sum / self._conf_n, 4) if self._conf_n else None
            ),
            "ocr_avg_raw_confidence": (
                round(self._raw_conf_sum / self._raw_conf_n, 4)
                if self._raw_conf_n else None
            ),
            "ocr_confidence_count": self._conf_n,
            "ocr_low_confidence": self.ocr_low_confidence,
            "weakest_token": self.weakest_token,
            "ocr_engine_starts": self.ocr_engine_starts,
            "ocr_engine_first_seconds": (
                round(self.ocr_engine_first_seconds, 3)
                if self.ocr_engine_first_seconds is not None else None
            ),
            "ocr_engine_generation_seconds": round(
                self.ocr_engine_generation_seconds, 3),
            "ocr_engine_requests": self.ocr_engine_requests,
            "ocr_oneshot_count": self.ocr_oneshot_count,
            "ocr_oneshot_seconds": round(self.ocr_oneshot_seconds, 3),
            "emails_sent": self.emails_sent,
            "deliveries_retried": self.deliveries_retried,
            "tasks_synced": self.tasks_synced_google + self.tasks_synced_caldav,
            "tasks_synced_google": self.tasks_synced_google,
            "tasks_synced_caldav": self.tasks_synced_caldav,
            "tasks_sync_skipped": self.tasks_sync_skipped,
            "errors": self.errors,
            "mismatch_diagnoses": dict(sorted(self.mismatch_diagnoses.items())),
        }


_current: RunStats | None = None


def start_run(kind: str = "poll") -> RunStats:
    """Begin collecting; replaces any unfinished run."""
    global _current
    with _LOCK:
        _current = RunStats(kind=kind)
        return _current


def current() -> RunStats | None:
    return _current


def finish_run(state=None, outcome: str = "ok") -> dict | None:
    """Snapshot, persist to state root if given, stop collecting.

    Persisting is best-effort: stats must never fail a poll.
    """
    global _current
    with _LOCK:
        run, _current = _current, None
    if run is None:
        return None
    snap = run.snapshot(outcome)
    if state is not None:
        try:
            root = getattr(state, "_root", None)
            if isinstance(root, dict):
                root["last_run_stats"] = snap
            state.save()
        except Exception:
            pass
    return snap


# -- record hooks (all no-op outside a run) ---------------------------


def record_ocr(text, confidence, raw_confidence, low_confidence,
               weakest_token, seconds: float) -> None:
    run = _current
    if run is None:
        return
    run.ocr_crops += 1
    run.ocr_seconds += max(0.0, seconds)
    if text:
        run.ocr_chars += len(text)
        run.ocr_words += len(text.split())
    if confidence is not None:
        run._conf_sum += confidence
        run._conf_n += 1
    if raw_confidence is not None:
        run._raw_conf_sum += raw_confidence
        run._raw_conf_n += 1
    if low_confidence:
        run.ocr_low_confidence += 1
    prob = (weakest_token or {}).get("probability")
    if prob is not None and (
        run.weakest_token is None or prob < run.weakest_token["probability"]
    ):
        run.weakest_token = {
            "text": str(weakest_token.get("text", ""))[:32],
            "probability": round(float(prob), 4),
        }


def record_ocr_cache_hit() -> None:
    """A crop request served from the per-poll crop cache.

    Counts as a requested crop (ocr_crops) but adds no chars,
    words, confidence or seconds: the engine never ran, and
    double-counting the same reading would skew the averages
    that exist to tune thresholds.
    """
    run = _current
    if run is not None:
        run.ocr_crops += 1
        run.ocr_cache_hits += 1


def record_engine(persistent: bool, started: bool, seconds: float) -> None:
    """One engine invocation. *started* = a subprocess was spawned
    for it (persistent first request, or any one-shot crop)."""
    run = _current
    if run is None:
        return
    seconds = max(0.0, seconds)
    if started:
        run.ocr_engine_starts += 1
    if persistent:
        run.ocr_engine_requests += 1
        if started and run.ocr_engine_first_seconds is None:
            # Spawn + model load + first generation, inseparable.
            run.ocr_engine_first_seconds = seconds
        else:
            run.ocr_engine_generation_seconds += seconds
    else:
        run.ocr_oneshot_count += 1
        run.ocr_oneshot_seconds += seconds


def record_glyphs(kinds) -> None:
    run = _current
    if run is None:
        return
    for kind in kinds:
        run.glyphs_detected += 1
        run.glyph_kinds[str(kind)] = run.glyph_kinds.get(str(kind), 0) + 1


def record_emails(n: int) -> None:
    if _current is not None and n:
        _current.emails_sent += int(n)


def record_retries(n: int) -> None:
    if _current is not None and n:
        _current.deliveries_retried += int(n)


def record_tasks(google: int = 0, caldav: int = 0,
                 skipped: int = 0) -> None:
    run = _current
    if run is None:
        return
    run.tasks_synced_google += int(google or 0)
    run.tasks_synced_caldav += int(caldav or 0)
    run.tasks_sync_skipped += int(skipped or 0)


def record_mismatch_diagnosis(category) -> None:
    """Aggregate mismatch-diagnosis counts for threshold tuning."""
    run = _current
    if run is not None and category:
        key = str(category)[:48]
        run.mismatch_diagnoses[key] = run.mismatch_diagnoses.get(key, 0) + 1


def record_error() -> None:
    if _current is not None:
        _current.errors += 1


# -- GUI sanitizing -----------------------------------------------------

_INT_KEYS = (
    "planners_checked", "pages_touched", "days_emitted", "page_results",
    "glyphs_detected", "ocr_crops", "ocr_cache_hits",
    "ocr_unique_crops", "ocr_chars", "ocr_words",
    "ocr_confidence_count", "ocr_low_confidence", "ocr_engine_starts",
    "ocr_engine_requests", "ocr_oneshot_count", "emails_sent",
    "deliveries_retried", "tasks_synced", "tasks_synced_google",
    "tasks_synced_caldav", "tasks_sync_skipped", "errors",
)
_FLOAT_KEYS = (
    "duration_seconds", "ocr_seconds", "ocr_avg_confidence",
    "ocr_avg_raw_confidence", "ocr_engine_first_seconds",
    "ocr_engine_generation_seconds", "ocr_oneshot_seconds",
)
_STR_KEYS = ("kind", "started_at", "finished_at", "outcome")


def sanitize(raw) -> dict | None:
    """Allowlisted, type-checked last-run stats for the GUI.

    Anything else in state (bodies, secrets, future junk) never
    reaches the page. None when no poll has recorded stats yet.
    """
    if not isinstance(raw, dict) or not raw:
        return None
    out: dict = {}
    for key in _STR_KEYS:
        if isinstance(raw.get(key), str):
            out[key] = raw[key][:64]
    for key in _INT_KEYS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            out[key] = value
    for key in _FLOAT_KEYS:
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = round(float(value), 4)
        elif value is None and key in raw:
            out[key] = None
    diags = raw.get("mismatch_diagnoses")
    if isinstance(diags, dict):
        out["mismatch_diagnoses"] = {
            str(k)[:48]: v for k, v in diags.items()
            if isinstance(v, int) and not isinstance(v, bool)
        }
    kinds = raw.get("glyph_kinds")
    if isinstance(kinds, dict):
        out["glyph_kinds"] = {
            str(k)[:32]: v for k, v in kinds.items()
            if isinstance(v, int) and not isinstance(v, bool)
        }
    weakest = raw.get("weakest_token")
    if isinstance(weakest, dict) and isinstance(
            weakest.get("probability"), (int, float)):
        out["weakest_token"] = {
            "text": str(weakest.get("text", ""))[:32],
            "probability": round(float(weakest["probability"]), 4),
        }
    return out or None

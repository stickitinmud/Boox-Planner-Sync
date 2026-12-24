"""Running checklist state, deterministic identity, and text mirrors."""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime


def normalized_task_text(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", text.casefold()).split())


def task_text_similarity(left: str, right: str) -> float:
    a = normalized_task_text(left)
    b = normalized_task_text(right)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def fuzzy_match_google(ocr_text: str, google_items: Iterable[Mapping], threshold: float = 0.75):
    """Return (item, status), where status is matched|none|ambiguous|no-text."""
    candidates = []
    for item in google_items:
        title = str(item.get("title") or "").strip()
        if title:
            score = task_text_similarity(ocr_text, title)
            if score >= threshold:
                candidates.append((score, item))
    if not candidates:
        return None, "none"
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    if len(candidates) == 1:
        return candidates[0][1], "matched"
    if candidates[0][0] > candidates[1][0]:
        return candidates[0][1], "matched"
    return None, "ambiguous"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def generic_fallback_title(task: Mapping) -> str:
    provenance = task.get("provenance") or {}
    date = provenance.get("date") or "unknown date"
    slot = provenance.get("slot")
    suffix = f" item {slot}" if slot is not None else ""
    return f"[OCR unavailable: {date}{suffix}]"


def task_record(
    task_uid: str,
    title: str | None,
    *,
    state: str = "open",
    source: str,
    provenance: Mapping,
    ocr_text: str | None = None,
    title_source: str = "generic-fallback",
) -> dict:
    record = {
        "task_uid": task_uid,
        "title": title or generic_fallback_title({"provenance": provenance}),
        "ocr_text": ocr_text,
        "title_source": title_source if title else "generic-fallback",
        "state": state,
        "source": source,
        "provenance": dict(provenance),
        "priority_ink": False,
        "done_date_ink": False,
        "first_seen": _utc_now(),
        "completed_at": None,
        "carryover_weeks": [],
        "caldav_uid": task_uid,
        "google_task_id": None,
    }
    return record


def upsert_task(tasks: dict, record: Mapping) -> dict:
    uid = str(record["task_uid"])
    existing = tasks.get(uid)
    if existing:
        merged = dict(existing)
        merged.update(record)
        # One-way completion: done never regresses to open.
        if existing.get("state") == "done":
            merged["state"] = "done"
        tasks[uid] = merged
    else:
        tasks[uid] = dict(record)
    return tasks[uid]


def render_text_mirror(tasks: Mapping, *, now: str | None = None) -> str:
    stamp = now or datetime.now(UTC).strftime("%Y-%m-%d %I:%M %p UTC")
    open_tasks = [t for t in tasks.values() if t.get("state") != "done"]
    open_tasks.sort(key=lambda t: (t.get("google_order", 2**31), t["title"].lower()))
    lines = [f"Open tasks (updated {stamp})"]
    lines.extend(f"[ ] {t['title']}" for t in open_tasks)
    lines.append("")
    lines.append("Done this week")
    done_tasks = [t for t in tasks.values() if t.get("state") == "done"]
    done_tasks.sort(key=lambda t: str(t.get("completed_at") or ""))
    lines.extend(f"[x] {t['title']}" for t in done_tasks)
    return "\n".join(lines).rstrip() + "\n"


def append_done_log(existing: str, record: Mapping, *, fallback: str) -> str:
    uid = str(record["task_uid"])
    marker = f"task_uid={uid}"
    if marker in existing:
        return existing
    title = str(record.get("title") or "Generic task")
    day = str(record.get("completed_day") or fallback)
    line = f"[x] {title} (done {day}; {marker})"
    return (existing.rstrip("\n") + "\n" + line + "\n").lstrip("\n")


def saturday_clearing(tasks: dict) -> tuple[list[dict], list[dict]]:
    """Return (done records for Google deletion, done records retained server-side)."""
    retained, deleted = [], []
    for uid, task in list(tasks.items()):
        if task.get("state") == "done":
            retained.append(task)
            deleted.append(task)
            tasks[uid] = dict(task)
    return deleted, retained


class TaskList:
    def __init__(self, state=None):
        self.state = state
        self.tasks = {}
        if state is not None:
            self.tasks = state._root.setdefault("checklist", {}).setdefault("tasks", {})

    def upsert(self, record: Mapping) -> dict:
        return upsert_task(self.tasks, record)

    def save(self) -> None:
        if self.state is not None:
            self.state.save()

    def text_mirror(self, now: str | None = None) -> str:
        return render_text_mirror(self.tasks, now=now)

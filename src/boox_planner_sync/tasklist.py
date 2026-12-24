"""Running checklist state, identity, matching and text mirrors."""

from __future__ import annotations

from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable, Mapping


def normalize_title(text: str) -> str:
    import re
    import unicodedata

    value = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[^0-9a-z]+", " ", value).strip()


def fuzzy_title_match(text: str, candidates: Iterable[str]) -> tuple[str | None, float]:
    """Return a uniquely matching candidate and score, or no match."""
    needle = normalize_title(text)
    matches = []
    for candidate in candidates:
        score = SequenceMatcher(None, needle, normalize_title(candidate)).ratio()
        matches.append((candidate, score))
    matches.sort(key=lambda item: item[1], reverse=True)
    if not matches:
        return None, 0.0
    if len(matches) > 1 and matches[0][1] == matches[1][1]:
        return None, matches[0][1]
    return matches[0]


def task_record(
    *,
    task_uid: str,
    title: str,
    state: str,
    source: str,
    provenance: Mapping,
    now: str,
) -> dict:
    return {
        "task_uid": task_uid,
        "title": title,
        "ocr_text": title,
        "title_source": "ocr",
        "state": state,
        "source": source,
        "provenance": dict(provenance),
        "priority_ink": False,
        "done_date_ink": False,
        "first_seen": now,
        "completed_at": now if state == "done" else None,
        "carryover_weeks": [],
        "caldav_uid": task_uid,
        "google_task_id": None,
    }


def render_mirror(tasks: Mapping[str, dict], updated: datetime, done: list[dict] | None = None) -> str:
    stamp = updated.strftime("%Y-%m-%d %-I:%M %p")
    lines = [f"Open tasks (updated {stamp})"]
    for task in tasks.values():
        if task.get("state") == "open":
            lines.append(f"[ ] {task.get('title', '')}")
    if done:
        lines.extend(["", "Done this week"])
        for task in done:
            lines.append(f"[x] {task.get('title', '')} (done {task.get('completed_at', '')[:10]})")
    return "\n".join(lines).rstrip() + "\n"

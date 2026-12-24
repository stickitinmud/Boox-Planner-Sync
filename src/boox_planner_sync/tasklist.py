"""Running checklist state, identity, matching and text mirrors.

Safety rule borrowed from unixmonks/rm2md (MIT License, Copyright
(c) 2026 unixmonks): only add and complete tasks; never edit/delete
a task the user removed, and a deleted task is never recreated.
Sole exception per spec FR-12: Saturday clearing deletes done items
from Google Tasks (retained server-side, done-logged).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from typing import Iterable, Mapping


def normalize_title(text: str) -> str:
    value = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[^0-9a-z]+", " ", value).strip()


def fuzzy_title_match(text, candidates, threshold: float = 0.75):
    """(candidate, score) for a unique candidate >= threshold, else
    (None, best_score). Threshold is BPS_CHECKLIST_FUZZY_THRESHOLD,
    default 0.75, tunable 0.60/0.75/0.85 on real ink (FR-26)."""
    needle = normalize_title(text or "")
    if not needle:
        return None, 0.0
    scored = sorted(
        ((c, SequenceMatcher(None, needle, normalize_title(c)).ratio())
         for c in candidates),
        key=lambda i: i[1], reverse=True)
    if not scored:
        return None, 0.0
    if scored[0][1] < threshold:
        return None, scored[0][1]
    if len(scored) > 1 and scored[1][1] >= threshold and scored[0][1] == scored[1][1]:
        return None, scored[0][1]
    return scored[0]


def task_record(*, task_uid, title, state, source, provenance, now,
                title_source="ocr", ocr_text=None):
    return {
        "task_uid": task_uid, "title": title,
        "ocr_text": ocr_text if ocr_text is not None else title,
        "title_source": title_source, "state": state, "source": source,
        "provenance": dict(provenance), "priority_ink": False,
        "done_date_ink": False, "first_seen": now,
        "completed_at": now if state == "done" else None,
        "carryover_weeks": [], "caldav_uid": task_uid,
        "google_task_id": None, "deleted": False,
    }


def render_mirror(tasks, updated: datetime, done=None, order=None) -> str:
    """Plain-text mirror; Google order wins when *order* (uid list)
    is given (OQ-3), else first-seen order."""
    stamp = updated.strftime("%Y-%m-%d %-I:%M %p")
    items = list(tasks.values()) if isinstance(tasks, Mapping) else list(tasks)
    if order:
        rank = {uid: i for i, uid in enumerate(order)}
        items.sort(key=lambda t: rank.get(t.get("task_uid"), len(rank)))
    lines = [f"Open tasks (updated {stamp})"]
    lines += [f"[ ] {t.get('title','')}" for t in items if t.get("state") == "open"]
    if done:
        lines += ["", "Done this week"]
        lines += [f"[x] {t.get('title','')} (done {str(t.get('completed_at',''))[:10]})"
                  for t in done]
    return "\n".join(lines).rstrip() + "\n"


def donelog_line(task: dict, fallback_date: str | None = None) -> str:
    done = str(task.get("completed_at") or "")[:10]
    when = done or f"this week, synced {fallback_date}"
    return f"[x] {task.get('title','')} (done {when}) uid={task.get('task_uid','')}\n"

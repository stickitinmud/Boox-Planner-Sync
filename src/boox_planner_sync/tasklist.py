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


def scored_candidates(text, candidates):
    """[(candidate, score)] best first, duplicates collapsed."""
    needle = normalize_title(text or "")
    if not needle:
        return []
    # Duplicates kept: two identical Google titles are a real
    # ambiguity (tuple), not one candidate.
    scored = []
    for cand in candidates or []:
        if not isinstance(cand, str):
            continue
        scored.append((cand, SequenceMatcher(
            None, needle, normalize_title(cand)).ratio()))
    return sorted(scored, key=lambda i: i[1], reverse=True)


def fuzzy_title_match(text, candidates, threshold: float = 0.75):
    """(candidate, score) for a unique candidate >= threshold, else
    (None, best_score). Threshold is BPS_CHECKLIST_FUZZY_THRESHOLD,
    default 0.75, tunable 0.60/0.75/0.85 on real ink (FR-26)."""
    scored = scored_candidates(text, candidates)
    if not scored:
        return None, 0.0
    if scored[0][1] < threshold:
        return None, scored[0][1]
    if len(scored) > 1 and scored[1][1] >= threshold and scored[0][1] == scored[1][1]:
        return None, scored[0][1]
    return scored[0]


# A candidate below this is not a plausible merge target at all,
# however the threshold is tuned: queueing it asks Sean to decide
# between his ink and an unrelated task (2026-12-24: "Let's ."
# best 0.364 against "this is a task" sat in the GUI queue).
def plausible_floor(threshold: float = 0.75) -> float:
    return min(threshold, max(0.45, threshold - 0.25))


def diagnose_title_match(text, candidates, threshold: float = 0.75,
                         ocr_confidence=None, duplicate=False,
                         slot_bleed=False) -> dict:
    """Why an OCR title did/did not match an existing Google task.

    Plain-language diagnosis + safe action. Actions:
    auto-adopt (unique strong match, or case/punctuation only),
    auto-create-new (no plausible candidate -- do not queue),
    queue (plausible but below threshold, ambiguous near-tie,
    possible slot bleed -- a human decides, never auto-merge),
    suppress-duplicate (tuple already exists)."""
    scored = scored_candidates(text, candidates)
    best, best_score = scored[0] if scored else (None, 0.0)
    second, second_score = scored[1] if len(scored) > 1 else (None, 0.0)
    floor = plausible_floor(threshold)
    margin = best_score - second_score
    diag = {
        "best_candidate": best, "best_score": round(best_score, 3),
        "second_candidate": second,
        "second_score": round(second_score, 3),
        "margin": round(margin, 3), "threshold": threshold,
        "plausible_floor": round(floor, 3),
        "ocr_confidence": ocr_confidence,
        "candidates": [{"title": c, "score": round(s, 3)}
                       for c, s in dict.fromkeys(
                           (c, round(s, 3)) for c, s in scored
                           if s >= floor)][:5],
    }

    def done(category, action, plain):
        return {**diag, "category": category, "action": action,
                "plain_reason": plain}

    if slot_bleed:
        return done(
            "slot-bleed-phantom", "queue",
            "Same reading in an adjacent slot on the same page -- "
            "possible slot bleed/phantom row, not a second task. "
            "Queued so it is not silently created twice.")
    if duplicate or (best is not None and best_score >= 0.999
                     and (text or "").strip() == best.strip()):
        return done(
            "duplicate-tuple-exists", "suppress-duplicate",
            f"Duplicate/tuple: {best!r} already exists open. "
            "Not submitted again (plus on the checkbox force-adds).")
    if best is not None and normalize_title(text or "") == \
            normalize_title(best) and normalize_title(text or ""):
        return done(
            "case-punctuation-only", "auto-adopt",
            f"Differs from existing {best!r} only in case, spacing "
            "or punctuation. Adopted that title; nothing to decide.")
    if best is None or best_score < floor:
        if ocr_confidence is not None and ocr_confidence < 0.70:
            return done(
                "ocr-misread-no-candidate", "auto-create-new",
                f"No plausible existing Google task (best score "
                f"{best_score:.3f}, below the {floor:.2f} plausibility "
                "floor) and OCR confidence is low, so the reading "
                "itself may be a misread -- but there is nothing to "
                "merge it into. Created as a new task, not queued.")
        return done(
            "correct-no-existing-match", "auto-create-new",
            f"OCR reading has no plausible existing Google match "
            f"(best score {best_score:.3f}, below the {floor:.2f} "
            "plausibility floor). Treated as a new task; "
            "not queued for a decision.")
    if second is not None and second_score >= floor and margin <= 0.05:
        return done(
            "ambiguous-near-tie", "queue",
            f"Ambiguous near-tie: {best!r} ({best_score:.3f}) vs "
            f"{second!r} ({second_score:.3f}). Never auto-merged; "
            "queued for a human decision.")
    if best_score >= threshold:
        return done(
            "fuzzy-match", "auto-adopt",
            f"Unique fuzzy match {best!r} at {best_score:.3f} "
            f"(threshold {threshold:.2f}). Adopted automatically.")
    if ocr_confidence is not None and ocr_confidence < 0.70:
        return done(
            "ocr-misread-likely", "queue",
            f"Likely OCR misread of existing {best!r}: score "
            f"{best_score:.3f} is plausible but below the "
            f"{threshold:.2f} threshold, and OCR confidence is "
            "low. Queued rather than auto-merged.")
    return done(
        "fuzzy-below-threshold", "queue",
        f"Possible match {best!r} at {best_score:.3f}, below the "
        f"{threshold:.2f} threshold -- could be a misread or a "
        "genuinely different similar task. Queued for a decision.")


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

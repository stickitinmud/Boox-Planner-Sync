"""Saturday-night carry-over: scheduling logic + gated rendering.

OQ-5: postpone if Sean is actively writing, retry hourly until
successful; offline -> next Wi-Fi/Nextcloud connection (next poll
with stable ETag). Annotation injection is DISABLED unless
BPS_CARRYOVER=annotation AND merge test signed off in state
(checklist.merge_test_passed); fallback PDF otherwise/off.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pymupdf

from .checklist_sync import checklist_state

UTC = timezone.utc


def carryover_due(now: datetime, last_run_week: str | None,
                  planner_stable: bool, actively_writing: bool) -> dict:
    """Decision for the Saturday job. now is local (Europe/Berlin)."""
    week = now.strftime("%G-W%V")
    # Saturday 21:00 local through Sunday noon window.
    is_sat_evening = now.weekday() == 5 and now.hour >= 21
    is_sun_morning = now.weekday() == 6 and now.hour < 12
    if last_run_week == week:
        return {"action": "skip", "reason": "already ran this week", "week": week}
    if not (is_sat_evening or is_sun_morning):
        return {"action": "skip", "reason": "outside Sat 9PM-Sun noon window",
                "week": week}
    if actively_writing or not planner_stable:
        return {"action": "retry", "reason": "actively writing or planner unstable",
                "retry_after": (now + timedelta(hours=1)).isoformat(), "week": week}
    return {"action": "run", "reason": "due", "week": week}


def open_tasks(state) -> list[dict]:
    cs = checklist_state(state)
    return [t for t in cs["tasks"].values()
            if t.get("state") == "open" and not t.get("deleted")]


def render_carryover_annotations(page, tasks, week: str, zone_rect,
                                 max_items: int = 8) -> list[dict]:
    """FreeText box+title per item; deterministic IDs; replace-not-stack
    for this week. Caller gates on merge-test sign-off."""
    prefix = f"bps-carryover-{week}-"
    for annot in list(page.annots() or []):
        info = annot.info or {}
        if str(info.get("title") or "").startswith(prefix):
            page.delete_annot(annot)
    rendered = []
    row_h = 18.0
    y = zone_rect.y0
    for task in tasks[:max_items]:
        digest = hashlib.sha256(task["task_uid"].encode()).hexdigest()[:12]
        annot_id = f"{prefix}{digest}"
        rect = pymupdf.Rect(zone_rect.x0, y, zone_rect.x1, y + row_h)
        annot = page.add_freetext_annot(
            rect, f"☐ {task.get('title','')}", fontsize=9,
            fontname="tiro", text_color=(0, 0, 0))
        annot.set_info(title=annot_id, content=annot_id)
        annot.update()
        rendered.append({"task_uid": task["task_uid"], "annot_id": annot_id,
                         "rect": [rect.x0, rect.y0, rect.x1, rect.y1]})
        y += row_h
    if len(tasks) > max_items:
        annot = page.add_freetext_annot(
            pymupdf.Rect(zone_rect.x0, y, zone_rect.x1, y + row_h),
            f"+{len(tasks) - max_items} more in running list",
            fontsize=9, fontname="tiro")
        annot.set_info(title=f"{prefix}overflow", content=f"{prefix}overflow")
        annot.update()
    return rendered


def run_carryover(state, config, page=None, zone_rect=None, now=None,
                  planner_stable=True, actively_writing=False,
                  google_client=None, dry_run=True) -> dict:
    """Saturday job: clearing first, then carry-over collection.
    dry_run or gate closed -> report only, no annotation writes."""
    from .checklist_sync import saturday_clearing
    now = now or datetime.now(UTC)
    cs = checklist_state(state)
    decision = carryover_due(now, cs.get("carryover_last_week"),
                             planner_stable, actively_writing)
    if decision["action"] != "run":
        return {"decision": decision, "rendered": []}
    clearing = saturday_clearing(state, google_client)
    tasks = open_tasks(state)
    gate_open = (config.carryover_mode == "annotation"
                 and bool(cs.get("merge_test_passed")))
    rendered = []
    if gate_open and not dry_run and page is not None and zone_rect is not None:
        rendered = render_carryover_annotations(
            page, tasks, decision["week"], zone_rect, config.carryover_max_items)
        cs["carryover"][decision["week"]] = {
            "rendered": rendered, "at": now.isoformat()}
        cs["carryover_last_week"] = decision["week"]
    return {"decision": decision, "clearing": clearing,
            "open_tasks": [t["task_uid"] for t in tasks],
            "rendered": rendered, "gate_open": gate_open,
            "dry_run": dry_run}

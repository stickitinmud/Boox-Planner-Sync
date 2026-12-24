"""Safe, idempotent weekly carry-over rendering."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import date, timedelta

import pymupdf


@dataclass(frozen=True)
class CarryoverConfig:
    enabled: bool = False
    mode: str = "off"
    max_items: int = 17
    carryover_time: str = "Sat 21:00"

    @classmethod
    def from_env(cls, env: dict | None = None) -> CarryoverConfig:
        env = os.environ if env is None else env
        master = (env.get("BPS_CHECKLIST") or "off").strip().lower()
        mode = (env.get("BPS_CARRYOVER") or "off").strip().lower()
        enabled = master in {"on", "true", "yes", "1", "enabled"} and mode in {
            "annotation",
            "fallback-pdf",
        }
        try:
            max_items = int(env.get("BPS_CARRYOVER_MAX_ITEMS") or "17")
        except ValueError:
            max_items = 17
        return cls(
            enabled=enabled,
            mode=mode if mode in {"annotation", "fallback-pdf"} else "off",
            max_items=max(1, max_items),
            carryover_time=env.get("BPS_CARRYOVER_TIME") or "Sat 21:00",
        )


def sunday_for_week(iso_date: date) -> date:
    """Return the Sunday associated with a Saturday carry-over date."""
    if iso_date.weekday() == 5:
        return iso_date + timedelta(days=1)
    days_since_monday = iso_date.weekday()
    week_monday = iso_date - timedelta(days=days_since_monday)
    return week_monday + timedelta(days=6)


def deterministic_annotation_id(week: str, task_uid: str) -> str:
    digest = hashlib.sha256(task_uid.encode()).hexdigest()[:16]
    return f"bps-carryover-{week}-{digest}"


def carryover_annotations_on_page(page: pymupdf.Page) -> list:
    found = []
    for annot in page.annots() or []:
        info = annot.info or {}
        name = str(info.get("name") or "")
        if name.startswith("bps-carryover-"):
            found.append(annot)
    return found


def remove_carryover_annotations(page: pymupdf.Page, week: str) -> int:
    prefix = f"bps-carryover-{week}-"
    removed = 0
    for annot in list(page.annots() or []):
        name = str((annot.info or {}).get("name") or "")
        if name.startswith(prefix):
            page.delete_annot(annot)
            removed += 1
    return removed


def render_carryover_annotations(
    page: pymupdf.Page,
    tasks: list[dict],
    week: str,
    area: pymupdf.Rect,
    *,
    max_items: int | None = None,
) -> tuple[list[str], dict]:
    """Render carried-over titles as FreeText annotations plus square boxes."""
    cap = len(tasks) if max_items is None else max_items
    shown = tasks[:cap]
    rect_height = 18.0
    ids = []
    rect_map = {}
    for index, task in enumerate(shown):
        y0 = area.y0 + index * rect_height
        if y0 + rect_height > area.y1:
            break
        box = pymupdf.Rect(area.x0, y0 + 4, area.x0 + 11, y0 + 15)
        text_rect = pymupdf.Rect(area.x0 + 16, y0, area.x1, y0 + rect_height)
        uid = str(task["task_uid"])
        annot_id = deterministic_annotation_id(week, uid)
        annot = page.add_freetext_annot(
            text_rect,
            f"\N{WHITE SQUARE} {task['title']}",
            fontsize=9,
            fontname="ti",
            text_color=(0, 0, 0),
            fill_color=(1, 1, 1),
            border_width=0,
        )
        annot.set_info(name=annot_id)
        annot.update()
        ids.append(annot_id)
        rect_map[uid] = [box.x0, box.y0, box.x1, box.y1]
    overflow = max(0, len(tasks) - len(rect_map))
    if overflow:
        y = min(area.y1 - rect_height, area.y0 + len(rect_map) * rect_height)
        page.add_freetext_annot(
            pymupdf.Rect(area.x0, y, area.x1, y + rect_height),
            f"+{overflow} more in task list",
            fontsize=9,
            fontname="ti",
            text_color=(0, 0, 0),
            fill_color=(1, 1, 1),
            border_width=0,
        )
    return ids, rect_map


def build_fallback_todo_pdf(path, tasks: list[dict], max_items: int = 17) -> None:
    """Create/update a separate typed to-do PDF with square boxes."""
    doc = pymupdf.open()
    page = doc.new_page(width=442.2, height=592.44)
    page.insert_text((36, 54), "Open tasks", fontsize=16, fontname="ti")
    y = 108
    shown = tasks[:max_items]
    for task in shown:
        page.draw_rect(pymupdf.Rect(36, y - 8, 47, y + 3), color=(0, 0, 0), fill=None)
        page.insert_text((54, y), str(task["title"]), fontsize=10, fontname="ti")
        y += 26
    if len(tasks) > len(shown):
        page.insert_text((36, y), f"+{len(tasks) - len(shown)} more in task list", fontsize=10)
    doc.save(path)
    doc.close()

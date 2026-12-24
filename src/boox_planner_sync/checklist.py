"""Square-checkbox task classification.

This module deliberately treats only printed squares as checklist boxes.
It never interprets corner brackets or hand-drawn squares as checklist
checkmarks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pymupdf


@dataclass(frozen=True)
class ChecklistSlot:
    source: str
    provenance: dict
    checkbox: pymupdf.Rect
    row: pymupdf.Rect
    priority: pymupdf.Rect | None = None
    done_date: pymupdf.Rect | None = None

    @property
    def task_uid(self) -> str:
        provenance = self.provenance
        if self.source == "planner-top-priorities":
            return f"planner-task-{provenance['date']}-tp{provenance['slot']}@boox-planner-sync"
        if self.source == "todo-pdf":
            return f"todo-task-{provenance['file_stem']}-p{provenance['page']}-r{provenance['row']}@boox-planner-sync"
        return f"{provenance['task_uid']}"


def _rect_contains(row: pymupdf.Rect, rect: pymupdf.Rect) -> bool:
    return not (rect & row).is_empty


def _ink_in_rect(rect: pymupdf.Rect, stroke_rects: list[pymupdf.Rect]) -> bool:
    margin_x = max(1.0, rect.width * 0.15)
    margin_y = max(1.0, rect.height * 0.15)
    interior = pymupdf.Rect(
        rect.x0 + margin_x,
        rect.y0 + margin_y,
        rect.x1 - margin_x,
        rect.y1 - margin_y,
    )
    return any(not (ink & interior).is_empty for ink in stroke_rects)


def classify_done(
    checkbox: pymupdf.Rect,
    stroke_rects: list[pymupdf.Rect],
    min_ink: float = 1.0,
) -> str:
    """Classify a square as open/done/ambiguous from ink rect intersections."""
    margin_x = max(1.0, checkbox.width * 0.15)
    margin_y = max(1.0, checkbox.height * 0.15)
    interior = pymupdf.Rect(
        checkbox.x0 + margin_x,
        checkbox.y0 + margin_y,
        checkbox.x1 - margin_x,
        checkbox.y1 - margin_y,
    )
    area = sum(
        max(0.0, (ink & interior).width * (ink & interior).height)
        for ink in stroke_rects
    )
    if area >= min_ink:
        return "done"
    if _ink_in_rect(checkbox, stroke_rects):
        return "ambiguous"
    return "open"


def planner_slots(day: date, page, page_number: int, zones) -> list[ChecklistSlot]:
    """Return printed Top Priorities checkbox slots for one planner page."""
    slots = []
    for task in zones.tasks:
        slots.append(
            ChecklistSlot(
                source="planner-top-priorities",
                provenance={
                    "date": day.isoformat(),
                    "page": page_number,
                    "kind": "day",
                    "slot": task.index,
                    "undated": False,
                },
                checkbox=task.checkbox_rect,
                row=task.row_rect,
            )
        )
    return slots


def classify_slots(
    slots: list[ChecklistSlot],
    stroke_rects: list[pymupdf.Rect],
    box_margin: float = 0.15,
    min_ink: float = 1.0,
) -> dict[str, str]:
    """Classify each slot as empty/open/done/ambiguous."""
    result = {}
    for slot in slots:
        row_ink = [rect for rect in stroke_rects if _rect_contains(slot.row, rect)]
        if not row_ink:
            result[slot.task_uid] = "empty"
            continue
        done = classify_done(slot.checkbox, row_ink, min_ink=min_ink)
        result[slot.task_uid] = done
    return result

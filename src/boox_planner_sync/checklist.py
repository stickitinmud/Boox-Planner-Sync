"""Square-checkbox extraction and classification for checklist task lists."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from datetime import date

import pymupdf


@dataclass(frozen=True)
class ChecklistSlot:
    index: int
    checkbox_rect: pymupdf.Rect
    row_rect: pymupdf.Rect


def planner_task_uid(day: date, slot: int) -> str:
    return f"planner-task-{day.isoformat()}-tp{slot}@boox-planner-sync"


def todo_task_uid(file_stem: str, page: int, row: int) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", file_stem).strip("-") or "todo"
    return f"todo-task-{stem}-p{page}-r{row}@boox-planner-sync"


def interior_rect(box: pymupdf.Rect, margin: float = 0.15) -> pymupdf.Rect:
    """Shrink a checkbox rectangle for completion-ink detection."""
    mx = box.width * margin
    my = box.height * margin
    return pymupdf.Rect(box.x0 + mx, box.y0 + my, box.x1 - mx, box.y1 - my)


def ink_measurement(
    rects: list[pymupdf.Rect],
    strokes: list[list[tuple[float, float]]] | None,
    box: pymupdf.Rect,
    margin: float = 0.15,
) -> float:
    """Return conservative interior ink length/area for a checkbox."""
    inside = interior_rect(box, margin)
    score = 0.0
    for stroke in strokes or []:
        if len(stroke) >= 2:
            for a, b in zip(stroke, stroke[1:], strict=False):
                pa = pymupdf.Point(*a)
                pb = pymupdf.Point(*b)
                mid = pymupdf.Point((pa.x + pb.x) / 2, (pa.y + pb.y) / 2)
                segment = pymupdf.Rect(
                    min(pa.x, pb.x),
                    min(pa.y, pb.y),
                    max(pa.x, pb.x),
                    max(pa.y, pb.y),
                )
                if inside.contains(mid) or inside.intersects(segment):
                    score += math.hypot(pb.x - pa.x, pb.y - pa.y)
        elif len(stroke) == 1:
            point = pymupdf.Point(*stroke[0])
            if inside.contains(point):
                score += 1.0
    for rect in rects:
        overlap = inside & rect
        if overlap.is_empty:
            continue
        if overlap.width > 0 and overlap.height > 0:
            score = max(score, overlap.width * overlap.height)
    return score


def classify_checkbox(
    box: pymupdf.Rect,
    rects: list[pymupdf.Rect],
    strokes: list[list[tuple[float, float]]] | None = None,
    *,
    margin: float = 0.15,
    done_min_ink: float = 2.0,
) -> str:
    """Classify a single square as empty/open/done/ambiguous."""
    score = ink_measurement(rects, strokes, box, margin)
    if score > done_min_ink:
        return "done"
    if score > 0:
        return "ambiguous" if score < done_min_ink else "done"
    return "empty"


def task_ink_present(
    row_rect: pymupdf.Rect,
    checkbox: pymupdf.Rect,
    rects: list[pymupdf.Rect],
    strokes: list[list[tuple[float, float]]] | None = None,
) -> bool:
    for rect in rects:
        center = pymupdf.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
        if row_rect.contains(center) and not checkbox.contains(center):
            return True
    for stroke in strokes or []:
        for x, y in stroke:
            point = pymupdf.Point(x, y)
            if row_rect.contains(point) and not checkbox.contains(point):
                return True
    return False


def classify_planner_slots(
    page: pymupdf.Page,
    tasks,
    rects: list[pymupdf.Rect],
    strokes: list[list[tuple[float, float]]] | None = None,
    *,
    margin: float | None = None,
    done_min_ink: float | None = None,
) -> list[dict]:
    margin = float(os.environ.get("BPS_CHECKLIST_BOX_MARGIN", "0.15")) if margin is None else margin
    threshold = (
        float(os.environ.get("BPS_CHECKLIST_DONE_MIN_INK", "2.0"))
        if done_min_ink is None
        else done_min_ink
    )
    result = []
    for task in tasks:
        box = task.checkbox_rect
        state = classify_checkbox(box, rects, strokes, margin=margin, done_min_ink=threshold)
        has_task_ink = task_ink_present(task.row_rect, box, rects, strokes)
        if not has_task_ink:
            classification = "empty"
        elif state == "done":
            classification = "done"
        elif state == "ambiguous":
            classification = "ambiguous"
        else:
            classification = "open"
        result.append(
            {
                "item": task.index,
                "slot": task.index,
                "checkbox_rect": [box.x0, box.y0, box.x1, box.y1],
                "row_rect": [
                    task.row_rect.x0,
                    task.row_rect.y0,
                    task.row_rect.x1,
                    task.row_rect.y1,
                ],
                "state": classification,
            }
        )
    return result


def derive_todo_slots(page: pymupdf.Page) -> list[ChecklistSlot]:
    """Derive square checkbox slots from a generated to-do PDF's drawings/text."""
    drawings = page.get_drawings()
    squares: list[pymupdf.Rect] = []
    for drawing in drawings:
        rect = pymupdf.Rect(drawing["rect"])
        if 6 <= rect.width <= 24 and 6 <= rect.height <= 24:
            if abs(rect.width - rect.height) <= 3:
                squares.append(rect)
    squares.sort(key=lambda r: (r.y0, r.x0))
    slots = []
    for i, box in enumerate(squares, start=1):
        slots.append(
            ChecklistSlot(
                index=i,
                checkbox_rect=box,
                row_rect=pymupdf.Rect(0, box.y0 - 2, page.rect.width, box.y1 + 2),
            )
        )
    return slots

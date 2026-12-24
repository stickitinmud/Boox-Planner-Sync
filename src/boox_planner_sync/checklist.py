"""Square-checkbox task classification.

Only printed/rendered squares in checklist zones count. Corner
brackets and hand-drawn margin squares are never checkboxes.

Tick test: ink *length* inside the box (padded), not mere rect
intersection, so a writing stroke merely crossing the box does not
count. Approach borrowed from morganp/rmocr (MIT License,
Copyright (c) 2026 Morgan Prior); reimplemented for BOOX Stamp ink,
where vertices may be absent and rect geometry is the fallback.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import date
from typing import Mapping

import pymupdf

OWN_ANNOT_PREFIXES = ("bps-carryover-", "bps-confirm-")


def is_own_annotation(annot) -> bool:
    info = annot.info or {}
    name = str(info.get("title") or info.get("name") or "")
    content = str(info.get("content") or "")
    return name.startswith(OWN_ANNOT_PREFIXES) or content.startswith(OWN_ANNOT_PREFIXES)


@dataclass(frozen=True)
class ChecklistConfig:
    enabled: bool = False
    box_margin: float = 0.15
    done_min_ink: float = 4.0
    fuzzy_threshold: float = 0.75
    todo_path: str | None = None
    text_path: str = "BooxCalendar/checklist.txt"
    donelog_path: str = "BooxCalendar/checklist-done.txt"
    carryover_mode: str = "off"
    carryover_max_items: int = 8
    confirm_marks: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ChecklistConfig":
        env = os.environ if env is None else env

        def num(name, default):
            try:
                return float(env[name]) if env.get(name) else default
            except ValueError:
                return default

        return cls(
            enabled=(env.get("BPS_CHECKLIST") or "off").strip().lower() == "on",
            box_margin=min(0.45, max(0.0, num("BPS_CHECKLIST_BOX_MARGIN", 0.15))),
            done_min_ink=max(0.0, num("BPS_CHECKLIST_DONE_MIN_INK", 4.0)),
            fuzzy_threshold=min(1.0, max(0.0, num("BPS_CHECKLIST_FUZZY_THRESHOLD", 0.75))),
            todo_path=(env.get("BPS_CHECKLIST_TODO_PATH") or "").strip() or None,
            text_path=(env.get("BPS_CHECKLIST_TEXT_PATH") or "BooxCalendar/checklist.txt").strip(),
            donelog_path=(env.get("BPS_CHECKLIST_DONELOG_PATH") or "BooxCalendar/checklist-done.txt").strip(),
            carryover_mode=(env.get("BPS_CARRYOVER") or "off").strip().lower(),
            carryover_max_items=int(num("BPS_CARRYOVER_MAX_ITEMS", 8)),
            confirm_marks=(env.get("BPS_CONFIRM_MARKS") or "off").strip().lower() == "on",
        )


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
        p = self.provenance
        if self.source == "planner-top-priorities":
            return f"planner-task-{p['date']}-tp{p['slot']}@boox-planner-sync"
        if self.source == "todo-pdf":
            return f"todo-task-{p['file_stem']}-p{p['page']}-r{p['row']}@boox-planner-sync"
        return str(p["task_uid"])


def ink_length_in_rect(rect, polylines, pad: float = 2.5) -> float:
    """Stroke-segment length inside rect padded by *pad* (rmocr-style)."""
    box = pymupdf.Rect(rect.x0 - pad, rect.y0 - pad, rect.x1 + pad, rect.y1 + pad)
    total = 0.0
    for line in polylines or []:
        if not line:
            continue
        # A tick starts/ends in or near the box; a writing stroke
        # crossing the whole row does neither (endpoints far away).
        near = pymupdf.Rect(box.x0 - 6, box.y0 - 6, box.x1 + 6, box.y1 + 6)
        ends = [line[0], line[-1]]
        def _xy(pt):
            return (pt.x, pt.y) if hasattr(pt, "x") else (float(pt[0]), float(pt[1]))
        if not any(near.x0 <= _xy(e)[0] <= near.x1 and near.y0 <= _xy(e)[1] <= near.y1
                   for e in ends):
            continue
        pts = [(p.x, p.y) if hasattr(p, "x") else (float(p[0]), float(p[1])) for p in line]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            seg = math.hypot(x1 - x0, y1 - y0)
            steps = max(1, int(seg // 1.0))
            for k in range(steps):
                mx = x0 + (x1 - x0) * (k + 0.5) / steps
                my = y0 + (y1 - y0) * (k + 0.5) / steps
                if box.x0 <= mx <= box.x1 and box.y0 <= my <= box.y1:
                    total += seg / steps
    return total


def classify_done(checkbox, stroke_rects, min_ink: float = 4.0,
                  polylines=None, box_margin: float = 0.15) -> str:
    if polylines and any(polylines):
        length = ink_length_in_rect(checkbox, polylines)
        if length >= min_ink:
            return "done"
        return "ambiguous" if length > 0 else "open"
    mx = max(1.0, checkbox.width * box_margin)
    my = max(1.0, checkbox.height * box_margin)
    interior = pymupdf.Rect(checkbox.x0 + mx, checkbox.y0 + my,
                            checkbox.x1 - mx, checkbox.y1 - my)
    area = sum(max(0.0, (r & interior).width * (r & interior).height)
               for r in stroke_rects)
    if area >= 1.0:
        return "done"
    if any(not (r & interior).is_empty for r in stroke_rects):
        return "ambiguous"
    return "open"


def planner_slots(day: date, page, page_number: int, zones) -> list[ChecklistSlot]:
    return [ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": day.isoformat(), "page": page_number,
                    "kind": "day", "slot": t.index, "undated": False},
        checkbox=t.checkbox_rect, row=t.row_rect) for t in zones.tasks]


def todo_slots(page, page_number: int, file_stem: str) -> list[ChecklistSlot]:
    """Slots from drawn square rects (left column) on a to-do page."""
    squares = []
    for drawing in page.get_drawings():
        r = drawing["rect"]
        if 7 <= r.width <= 17 and 7 <= r.height <= 17 and abs(r.width - r.height) <= 2:
            squares.append(pymupdf.Rect(r))
    if not squares:
        return []
    left = min(r.x0 for r in squares)
    squares = sorted((r for r in squares if abs(r.x0 - left) <= 3),
                     key=lambda r: r.y0)
    deduped = []
    for r in squares:
        if not any(abs(r.y0 - d.y0) <= 2 for d in deduped):
            deduped.append(r)
    slots = []
    for i, box in enumerate(deduped, start=1):
        slots.append(ChecklistSlot(
            source="todo-pdf",
            provenance={"file_stem": file_stem, "page": page_number, "row": i},
            checkbox=box,
            row=pymupdf.Rect(box.x0, box.y0 - 4, page.rect.x1 - 30, box.y1 + 12),
            priority=pymupdf.Rect(page.rect.x1 - 122, box.y0, page.rect.x1 - 78, box.y1 + 8),
            done_date=pymupdf.Rect(page.rect.x1 - 74, box.y0, page.rect.x1 - 30, box.y1 + 8),
        ))
    return slots


def classify_slots(slots, stroke_rects, box_margin=0.15, min_ink=4.0,
                   polylines=None) -> dict[str, str]:
    result = {}
    for slot in slots:
        idx = [i for i, r in enumerate(stroke_rects) if not (r & slot.row).is_empty]
        if not idx:
            result[slot.task_uid] = "empty"
            continue
        result[slot.task_uid] = classify_done(
            slot.checkbox, [stroke_rects[i] for i in idx],
            min_ink=min_ink, box_margin=box_margin,
            polylines=[polylines[i] for i in idx] if polylines else None)
    return result

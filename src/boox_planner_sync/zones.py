"""Page zones: where on a planner page ink means what.

Zone is meaning, like position is time. The same triangle is a
follow-up flag in the schedule margin and a task marker in Top
Priorities, so every glyph carries the zone it was drawn in:

- ``header``          printed date/navigation strip at the top
- ``margin``          strip left of the time labels (glyph strip)
- ``schedule``        time labels + hourly writing area
- ``top-priorities``  checkbox task list, upper right of a day page
- ``mini-calendar``   printed month grid, lower left of a day page
- ``notes`` / ``reflect``  body of the linked notes/reflect pages
- ``other``           anything else (cover, month, index pages)

Zones are derived from the printed page itself -- headings, time
labels, checkbox glyphs -- never hardcoded coordinates, so planner
variants keep working. Annotation zones take priority over printed
lines/checkboxes: a stroke is classified by where its ink is, and
the printed checkbox under a hand-drawn check is the task's anchor,
not a competing glyph.

Top Priorities items are tasks. Each printed checkbox is one task
slot; ink in its row, a glyph in the zone, or a check over the box
turns the slot into a task record (manifest/state, record-only --
no task backend yet, task text OCR comes later).
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field

import pymupdf

from .glyphs import HourRow, parse_time_labels

ZONE_NAMES = (
    "header",
    "margin",
    "schedule",
    "top-priorities",
    "mini-calendar",
    "notes",
    "reflect",
    "other",
)

_CHECKBOX = re.compile(r"^[□☐☑☒]$")
_PRIORITIES = re.compile(r"top\s+priorities", re.IGNORECASE)
_SCHEDULE = re.compile(r"^schedule", re.IGNORECASE)


@dataclass
class Zone:
    name: str
    rect: pymupdf.Rect


@dataclass
class TaskItem:
    """One printed Top Priorities checkbox slot (1-based *index*)."""

    index: int
    checkbox_rect: pymupdf.Rect
    row_rect: pymupdf.Rect  # checkbox + writing row, full zone width

    @property
    def center_y(self) -> float:
        return (self.checkbox_rect.y0 + self.checkbox_rect.y1) / 2


@dataclass
class PageZones:
    page_kind: str  # day | notes | reflect | other
    zones: list[Zone] = field(default_factory=list)  # priority order
    rows: list[HourRow] = field(default_factory=list)
    tasks: list[TaskItem] = field(default_factory=list)

    def zone_at(self, x: float, y: float) -> str:
        for zone in self.zones:
            if zone.rect.x0 <= x <= zone.rect.x1 and zone.rect.y0 <= y <= zone.rect.y1:
                return zone.name
        return "other"

    def zone_of_rect(self, rect: pymupdf.Rect) -> str:
        return self.zone_at((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)

    def task_at_y(self, y: float) -> TaskItem | None:
        """Nearest task slot whose row band contains/nearly contains y."""
        if not self.tasks:
            return None
        item = min(self.tasks, key=lambda t: abs(t.center_y - y))
        spacing = (
            statistics.median(
                b.center_y - a.center_y for a, b in zip(self.tasks, self.tasks[1:], strict=False)
            )
            if len(self.tasks) >= 2
            else 16.0
        )
        return item if abs(item.center_y - y) <= 0.75 * spacing else None


def _text_lines(page: pymupdf.Page) -> list[tuple[str, pymupdf.Rect]]:
    lines = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            if not spans:
                continue
            text = "".join(s["text"] for s in spans).strip()
            if text:
                rect = pymupdf.Rect(spans[0]["bbox"])
                for span in spans[1:]:
                    rect |= pymupdf.Rect(span["bbox"])
                lines.append((text, rect))
    return lines


def derive_zones(page: pymupdf.Page, page_kind: str | None = None) -> PageZones:
    """Zones of *page* from its printed headings/labels/checkboxes.

    *page_kind* comes from the page map when known; without it the
    kind is inferred (time labels -> day, Reflect/Notes heading ->
    reflect/notes, else other).
    """
    width, height = page.rect.width, page.rect.height
    lines = _text_lines(page)
    rows = parse_time_labels(page)

    heading = next((r for t, r in lines if _PRIORITIES.search(t)), None)
    schedule_heading = next((r for t, r in lines if _SCHEDULE.match(t)), None)
    if page_kind is None:
        if rows:
            page_kind = "day"
        elif any(re.search(r"\breflect", t, re.I) for t, _ in lines[:6]):
            page_kind = "reflect"
        elif any(re.search(r"\bnotes\b", t, re.I) for t, _ in lines[:6]):
            page_kind = "notes"
        else:
            page_kind = "other"

    # Header: everything above the first section heading / hour row.
    anchors = [r.y0 for r in (heading, schedule_heading) if r is not None]
    if rows:
        anchors.append(rows[0].label_rect.y0 - rows[0].spacing * 0.6)
    header_bottom = min(anchors) if anchors else height * 0.08
    zones: list[Zone] = [Zone("header", pymupdf.Rect(0, 0, width, header_bottom))]

    if page_kind in ("notes", "reflect"):
        zones.append(Zone(page_kind, pymupdf.Rect(0, header_bottom, width, height)))
        return PageZones(page_kind=page_kind, zones=zones, rows=rows)
    if page_kind != "day" or not rows:
        zones.append(Zone("other", pymupdf.Rect(0, header_bottom, width, height)))
        return PageZones(page_kind=page_kind, zones=zones, rows=rows)

    margin_x = min(r.label_rect.x0 for r in rows)
    spacing = statistics.median(r.spacing for r in rows)
    rows_bottom = rows[-1].center_y + spacing * 0.6

    # Top Priorities: heading + printed checkbox column below it.
    tasks: list[TaskItem] = []
    priorities_rect = None
    if heading is not None:
        boxes = sorted(
            (
                r
                for t, r in lines
                if _CHECKBOX.match(t) and r.y0 > heading.y1 - 2 and abs(r.x0 - heading.x0) <= 12
            ),
            key=lambda r: r.y0,
        )
        if boxes:
            gaps = [b.y0 - a.y0 for a, b in zip(boxes, boxes[1:], strict=False)]
            item_spacing = statistics.median(gaps) if gaps else 16.0
            bottom = boxes[-1].y1 + item_spacing * 0.6
            priorities_rect = pymupdf.Rect(heading.x0 - 6, heading.y0 - 4, width, bottom)
            for i, box in enumerate(boxes, start=1):
                cy = (box.y0 + box.y1) / 2
                tasks.append(
                    TaskItem(
                        index=i,
                        checkbox_rect=box,
                        row_rect=pymupdf.Rect(
                            priorities_rect.x0,
                            cy - item_spacing / 2,
                            width - 6,
                            cy + item_spacing / 2,
                        ),
                    )
                )

    # Mini-calendar: printed month grid below the hour rows, left side.
    # Detected as dense small text under rows_bottom left of priorities.
    mini = [
        r
        for _t, r in lines
        if r.y0 > rows_bottom and r.x1 < (priorities_rect.x0 if priorities_rect else width)
    ]
    # Priority order: priorities and margin claim before schedule,
    # so ink there is never read as schedule handwriting/glyphs.
    if priorities_rect is not None:
        zones.append(Zone("top-priorities", priorities_rect))
    zones.append(Zone("margin", pymupdf.Rect(0, header_bottom, margin_x, rows_bottom)))
    if mini:
        zones.append(
            Zone(
                "mini-calendar",
                pymupdf.Rect(
                    0,
                    min(r.y0 for r in mini) - 4,
                    max(r.x1 for r in mini) + 6,
                    height,
                ),
            )
        )
    zones.append(Zone("schedule", pymupdf.Rect(margin_x, header_bottom, width, height)))
    return PageZones(page_kind=page_kind, zones=zones, rows=rows, tasks=tasks)

"""Square-checkbox task classification.

Printed/rendered squares in checklist zones count, and (2026-12-24):
2026-12-24) hand-drawn square boxes inside the Top Priorities
zone count too -- he drew his own boxes beside the printed ones
and wants both evaluated. Corner brackets and margin squares are
never checkboxes. Every box reports its source (printed /
hand-drawn) and, when distinguishable, its mark type (x / tick).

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
    box_source: str = "printed"  # printed | hand-drawn

    @property
    def task_uid(self) -> str:
        p = self.provenance
        if self.source == "planner-top-priorities":
            if self.box_source == "hand-drawn":
                return f"planner-task-{p['date']}-tph{p['slot']}@boox-planner-sync"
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


def _xy(pt):
    return (pt.x, pt.y) if hasattr(pt, "x") else (float(pt[0]), float(pt[1]))


def _is_frame_stroke(rect, box) -> bool:
    """Stroke forming (part of) a hand-drawn box outline."""
    if abs(rect.x0 - box.x0) <= 0.6 and abs(rect.y0 - box.y0) <= 0.6 \
            and abs(rect.x1 - box.x1) <= 0.6 and abs(rect.y1 - box.y1) <= 0.6:
        return True  # one-stroke outline: bounds are the box
    # Frame edge: thin stroke hugging one side of the box.
    thin = min(rect.width, rect.height) <= 3.5
    if not thin:
        return False
    near_x = abs(rect.x0 - box.x0) <= 3 or abs(rect.x1 - box.x1) <= 3
    near_y = abs(rect.y0 - box.y0) <= 3 or abs(rect.y1 - box.y1) <= 3
    spans_x = rect.width >= 0.7 * box.width
    spans_y = rect.height >= 0.7 * box.height
    return (near_y and spans_x) or (near_x and spans_y)


def detect_hand_drawn_boxes(rects, polylines, zone_rect, printed=()):
    """Hand-drawn square boxes inside *zone_rect* (Top Priorities).

    One-stroke outlines (square-ish rect, vertices tracing the
    perimeter when available) and 2-4 stroke frames. Printed
    checkbox positions are excluded -- ink there is a mark, not a
    box. Returns box rects sorted by y then x.
    """
    if zone_rect is None:
        return []

    def in_zone(r):
        cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        return zone_rect.x0 <= cx <= zone_rect.x1 and zone_rect.y0 <= cy <= zone_rect.y1

    def near_printed(r):
        return any(abs(r.x0 - b.x0) <= 4 and abs(r.y0 - b.y0) <= 4 for b in printed)

    def squareish(r):
        return (7 <= r.width <= 24 and 7 <= r.height <= 24
                and 0.6 <= r.width / max(r.height, 0.5) <= 1.67)

    def perimeter(points, r):
        if not points or len(points) < 4:
            return True  # rect-only ink: square bounds are the evidence
        pts = [_xy(p) for p in points]
        corners = [(r.x0, r.y0), (r.x1, r.y0), (r.x0, r.y1), (r.x1, r.y1)]
        hit = sum(1 for cx, cy in corners
                  if any(abs(x - cx) <= 4 and abs(y - cy) <= 4 for x, y in pts))
        interior = sum(1 for x, y in pts
                       if r.x0 + 0.3 * r.width < x < r.x1 - 0.3 * r.width
                       and r.y0 + 0.3 * r.height < y < r.y1 - 0.3 * r.height)
        return hit >= 3 and interior <= max(2, 0.15 * len(pts))

    boxes: list[pymupdf.Rect] = []
    used: set[int] = set()
    for i, r in enumerate(rects):
        if not in_zone(r) or not squareish(r) or near_printed(r):
            continue
        line = polylines[i] if polylines and i < len(polylines) else None
        if perimeter(line, r):
            boxes.append(pymupdf.Rect(r))
            used.add(i)
    # Multi-stroke frames: thin edges whose union is a square.
    edges = [i for i, r in enumerate(rects)
             if i not in used and in_zone(r) and min(r.width, r.height) <= 3.5
             and 7 <= max(r.width, r.height) <= 24]
    import itertools
    for size in (4, 3, 2):
        for combo in itertools.combinations(edges, size):
            if any(i in used for i in combo):
                continue
            union = pymupdf.Rect(rects[combo[0]])
            for i in combo[1:]:
                union |= rects[i]
            if not squareish(union) or near_printed(union):
                continue
            if all(_is_frame_stroke(rects[i], union) for i in combo):
                sides = {("top" if abs(rects[i].y0 - union.y0) <= 3 else
                          "bottom" if abs(rects[i].y1 - union.y1) <= 3 else
                          "left" if abs(rects[i].x0 - union.x0) <= 3 else "right")
                         for i in combo}
                if len(sides) >= min(size, 3):
                    boxes.append(union)
                    used.update(combo)
    deduped = []
    for box in sorted(boxes, key=lambda r: (r.y0, r.x0)):
        if not any(abs(box.x0 - d.x0) <= 4 and abs(box.y0 - d.y0) <= 4
                   for d in deduped):
            deduped.append(box)
    return deduped


def classify_mark(checkbox, stroke_rects, polylines=None) -> str:
    """Mark inside a box: x | tick | plus | filled | mark | none."""
    inner = [(r, (polylines[i] if polylines and i < len(polylines) else None))
             for i, r in enumerate(stroke_rects)
             if not (r & checkbox).is_empty
             and not _is_frame_stroke(r, checkbox)]
    # A plus in the checkbox column -- on the box, or below the
    # last printed box where the next box would be (Jan 22
    # "+123") -- is a plus, never a tick: its vertical arm
    # reaching into the padded box is not a done mark. The
    # horizontal arm may sit wholly below the box, so look in a
    # padded column, not just inside the box.
    column = pymupdf.Rect(checkbox.x0 - 5, checkbox.y0 - 5,
                          checkbox.x1 + 5, checkbox.y1 + 14)
    # No frame-stroke exclusion here: plus arms hug the box
    # column and read as frame edges, while real frame edges
    # only cross at corners (crossbar frac ~0 or ~1, rejected).
    near_idx = [i for i, r in enumerate(stroke_rects)
                if not (r & column).is_empty
                and checkbox.x0 - 6 <= (r.x0 + r.x1) / 2 <= checkbox.x1 + 6]
    pair = _cross_pair(stroke_rects, near_idx)
    if pair:
        v, h = pair
        frac = ((h.y0 + h.y1) / 2 - v.y0) / max(v.height, 0.5)
        if 0.25 <= frac <= 0.75 and v.height >= 0.5 * checkbox.height \
                and h.width >= 0.5 * checkbox.width:
            return "plus"
    if polylines:
        for i in near_idx:
            cross = _single_stroke_cross(
                polylines[i] if i < len(polylines) else None)
            if cross and 0.25 <= cross[1] <= 0.75:
                return "plus"
    if not inner:
        return "none"
    diagonals = []
    for r, line in inner:
        if r.width >= 0.45 * checkbox.width and r.height >= 0.45 * checkbox.height:
            if line and len(line) >= 2:
                (x0, y0), (x1, y1) = _xy(line[0]), _xy(line[-1])
                if abs(x1 - x0) >= 3 and abs(y1 - y0) >= 3:
                    diagonals.append(1 if (x1 - x0) * (y1 - y0) > 0 else -1)
            else:
                diagonals.append(0)  # rect-only diagonal-sized stroke
    if len(diagonals) >= 2 and (0 in diagonals or len(set(diagonals)) == 2):
        return "x"
    for r, line in inner:
        if line and len(line) >= 3:
            pts = [_xy(p) for p in line]
            # Tick: down then up, ending higher than the valley.
            valley = min(range(len(pts)), key=lambda k: -pts[k][1])
            if 0 < valley < len(pts) - 1 and pts[-1][1] < pts[valley][1] - 2 \
                    and pts[valley][1] > pts[0][1] + 1:
                return "tick"
    if len(inner) == 1 and inner[0][0].width >= 0.5 * checkbox.width:
        return "tick"
    return "mark"


def _cross_pair(rects, idx):
    """(vertical, horizontal) rect pair crossing like + / t, or None.

    Tolerances widened 2026-12-24: Sean's real plus beside the
    box was missed (OCR read it as "4", task "4 123") -- hand
    strokes slant, so a "vertical" stroke's rect is wider and a
    "horizontal" one's taller than the synthetic axis-aligned
    shapes first tested."""
    verts = [rects[i] for i in idx
             if rects[i].height >= 5
             and rects[i].width <= max(5.5, 0.6 * rects[i].height)]
    hors = [rects[i] for i in idx
            if rects[i].width >= 5
            and rects[i].height <= max(5.5, 0.6 * rects[i].width)]
    for v in verts:
        for h in hors:
            if h is v:
                continue
            vcx, hcy = (v.x0 + v.x1) / 2, (h.y0 + h.y1) / 2
            if h.x0 - 2.5 <= vcx <= h.x1 + 2.5 and \
                    v.y0 - 2.5 <= hcy <= v.y1 + 2.5:
                return v, h
    return None


def _single_stroke_cross(points):
    """(union_rect, crossbar_frac) for a plus/t drawn as ONE
    stroke (down, back up, across) without lifting the pen, or
    None. Needs a near-vertical run and a near-horizontal run
    that cross, inside a plus-sized bounding box."""
    if not points or len(points) < 4:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    union = pymupdf.Rect(min(xs), min(ys), max(xs), max(ys))
    if union.width < 5 or union.height < 5 or \
            union.width > 24 or union.height > 38:
        return None
    vert = horiz = None
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        dx, dy = abs(x1 - x0), abs(y1 - y0)
        if dy >= 5 and dx <= 0.6 * dy:
            vert = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        if dx >= 5 and dy <= 0.6 * dx:
            horiz = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    if not vert or not horiz:
        return None
    vcx = (vert[0] + vert[2]) / 2
    hcy = (horiz[1] + horiz[3]) / 2
    if not (horiz[0] - 2.5 <= vcx <= horiz[2] + 2.5
            and vert[1] - 2.5 <= hcy <= vert[3] + 2.5):
        return None
    frac = (hcy - union.y0) / max(union.height, 0.5)
    return union, frac


def plus_on_checkbox(slot, stroke_rects, polylines=None, slots=None) -> bool:
    """Plus drawn ON the printed checkbox (2026-12-24).

    Placement is semantic: a plus in the checkbox column means
    force-add this task even if an identical title already exists
    (a deliberate duplicate / "tuple"). It is not a done mark and
    not part of the title. A plus beside the box is title text
    instead (see leading_plus_or_t).
    """
    box = slot.checkbox
    idx = [i for i in _row_ink(slot, stroke_rects, polylines, slots)
           if not (stroke_rects[i] & pymupdf.Rect(
               box.x0 - 3, box.y0 - 3, box.x1 + 3, box.y1 + 3)).is_empty
           and box.x0 - 4 <= (stroke_rects[i].x0 + stroke_rects[i].x1) / 2
           <= box.x1 + 4]
    pair = _cross_pair(stroke_rects, idx)
    if not pair:
        return False
    v, h = pair
    if v.height < 0.5 * box.height or h.width < 0.5 * box.width:
        return False
    # Crossbar near the middle of the vertical: a plus, not a t
    # (t crossbar sits in the upper part) and not a tick.
    frac = ((h.y0 + h.y1) / 2 - v.y0) / max(v.height, 0.5)
    return 0.25 <= frac <= 0.75


def leading_plus_or_t(slot, stroke_rects, polylines=None):
    """Plus / lowercase-t as first character beside the checkbox.

    Returns (kind, union_rect) with kind "plus" | "t", or
    (None, None). Beside the box the glyph is title text: "+123"
    stays "+123", a tall t stays "t 123" (2026-12-24).
    The t must stand alone (gap to the next ink) so the t of a
    word like "task" is never split off as "t ask".

    Real-ink widening (2026-12-24, "4 123" miss): slanted strokes
    (see _cross_pair), a plus overlapping the checkbox's right
    edge, and a plus/t drawn as one continuous stroke."""
    box = slot.checkbox
    # Plus below the (last) printed box, in the checkbox column,
    # left of the writing (Jan 22 "+123" under the list): there
    # is no box for it to be on, so it is title text "+123",
    # open -- not a tick in the box above and not force-add.
    below_idx = [i for i in range(len(stroke_rects))
                 if box.x0 - 6 <= (stroke_rects[i].x0
                                   + stroke_rects[i].x1) / 2 <= box.x1 + 6
                 and box.y0 <= stroke_rects[i].y0
                 and stroke_rects[i].y1 <= slot.row.y1 + slot.row.height]
    pair = _cross_pair(stroke_rects, below_idx)
    union = None
    if pair:
        v, h = pair
        frac = ((h.y0 + h.y1) / 2 - v.y0) / max(v.height, 0.5)
        if 0.25 <= frac <= 0.75:
            union = pymupdf.Rect(v) | h
    elif polylines:
        for i in below_idx:
            cross = _single_stroke_cross(
                polylines[i] if i < len(polylines) else None)
            if cross and 0.25 <= cross[1] <= 0.75:
                union = cross[0]
                break
    if union is not None and (union.y0 + union.y1) / 2 > box.y1 - 1 \
            and (union.y0 + union.y1) / 2 <= slot.row.y1 + 0.35 * slot.row.height:
        rest = [r for r in stroke_rects
                if r.x0 >= union.x1 - 2
                and union.y0 - 6 <= (r.y0 + r.y1) / 2 <= union.y1 + 6]
        if rest:
            return "plus", union
    idx = [i for i in range(len(stroke_rects))
           if stroke_rects[i].x0 >= box.x1 - 4
           and stroke_rects[i].x1 > box.x1
           and not (stroke_rects[i] & slot.row).is_empty
           and slot.row.y0 - 4 <= stroke_rects[i].y0 <= slot.row.y1]
    if not idx:
        return None, None
    leftmost = min(stroke_rects[i].x0 for i in idx)
    pair = _cross_pair(stroke_rects, idx)
    used: set[int] = set()
    if pair:
        v, h = pair
        union = pymupdf.Rect(v) | h
        used = {i for i in idx
                if stroke_rects[i] is v or stroke_rects[i] is h}
        frac = ((h.y0 + h.y1) / 2 - v.y0) / max(v.height, 0.5)
        tall = v.height > 1.6 * box.height
    elif polylines:
        found = None
        for i in idx:
            if stroke_rects[i].x0 > leftmost + 4:
                continue
            cross = _single_stroke_cross(
                polylines[i] if i < len(polylines) else None)
            if cross:
                found = (i, *cross)
                break
        if not found:
            return None, None
        used = {found[0]}
        union, frac = found[1], found[2]
        tall = union.height > 1.6 * box.height
    else:
        return None, None
    if union.x0 > leftmost + 4 or union.width > 24 or union.height > 38:
        return None, None
    is_t = frac < 0.40 or (tall and frac < 0.45)
    if is_t:
        rest = [stroke_rects[i].x0 for i in idx
                if i not in used
                and stroke_rects[i].x0 >= union.x1 - 1]
        if rest and min(rest) - union.x1 < 5:
            return None, None  # t of a word, not a standalone t
        return "t", union
    return "plus", union


def apply_leading_glyph(text, kind):
    """Canonical title prefix for a beside-the-box plus / t."""
    if not kind or not (text or "").strip():
        return text
    body = text.strip()
    if kind == "plus":
        body = body.lstrip("+").strip()
        return f"+{body}" if body else text
    if body[:1] in ("t", "T") and (len(body) == 1 or body[1] in " \t0123456789"):
        body = body[1:].strip()
    return f"t {body}" if body else text


def normalize_task_title(text) -> str:
    """Duplicate key: whitespace-insensitive, case-insensitive.

    "123", "1 2 3" and "1 2 3 " are the same task (2026-12-24):
    2026-12-24); trailing OCR punctuation does not distinguish.
    """
    return "".join((text or "").casefold().split()).rstrip(".,;:!?")


def planner_slots(day: date, page, page_number: int, zones,
                  rects=None, polylines=None) -> list[ChecklistSlot]:
    slots = [ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": day.isoformat(), "page": page_number,
                    "kind": "day", "slot": t.index, "undated": False,
                    "box_source": "printed"},
        checkbox=t.checkbox_rect, row=t.row_rect) for t in zones.tasks]
    if rects:
        zone = next((z.rect for z in zones.zones
                     if z.name == "top-priorities"), None)
        printed = [t.checkbox_rect for t in zones.tasks]
        # Hand-drawn boxes may sit below the printed list; widen the
        # search band a little under the zone when tasks exist.
        search = zone
        if zone is not None and zones.tasks:
            spacing = zones.tasks[-1].row_rect.height
            search = pymupdf.Rect(zone.x0, zone.y0, zone.x1,
                                  zone.y1 + 3 * spacing)
        boxes = detect_hand_drawn_boxes(rects, polylines, search, printed)
        for n, box in enumerate(boxes, start=1):
            # A hand-drawn box on a printed row is that row's task,
            # not a second one (tp3 + tph3 duplicates in Google
            # Tasks, 2026-12-24): the printed slot already covers it.
            if any(box.y0 < t.row_rect.y1 and box.y1 > t.row_rect.y0
                   for t in zones.tasks):
                continue
            cy = (box.y0 + box.y1) / 2
            band = max(box.height, 14.0)
            slots.append(ChecklistSlot(
                source="planner-top-priorities",
                provenance={"date": day.isoformat(), "page": page_number,
                            "kind": "day", "slot": n, "undated": False,
                            "box_source": "hand-drawn"},
                checkbox=box,
                row=pymupdf.Rect(box.x0, cy - band / 2,
                                 (zone.x1 if zone else page.rect.x1) - 4,
                                 cy + band / 2),
                box_source="hand-drawn"))
    return slots


def _row_ink(slot, stroke_rects, polylines=None, slots=None) -> list[int]:
    """Strokes belonging to a row, by ink-density centre.

    Rect-intersection alone let tall writing ("Jan 11") bleed
    into rows above/below, minting phantom items; rect-centre
    membership still did when a descender-heavy word's centre
    landed in the row below (Jan 22 phantom "spr" from the
    descenders of "Top priorities"). The ink-density centre
    sits in the x-height body, so the stroke belongs to the
    row its writing is in. With *slots* given, each stroke
    goes to its nearest row centre (within a pitch and a
    quarter), which also claims a plus written below the last
    printed box for that last row instead of dropping it.
    """
    from .glyphs import ink_centre_y

    def centre(i):
        pts = polylines[i] if polylines and i < len(polylines) else None
        return ink_centre_y(pts, stroke_rects[i])

    if slots:
        centres = [(sl.row.y0 + sl.row.y1) / 2 for sl in slots]
        diffs = [b - a for a, b in zip(sorted(centres), sorted(centres)[1:], strict=False)
                 if b > a]
        pitch = sorted(diffs)[len(diffs) // 2] if diffs else slot.row.height
        own = (slot.row.y0 + slot.row.y1) / 2
        out = []
        for i, r in enumerate(stroke_rects):
            if r.x1 < slot.row.x0 - 6 or r.x0 > slot.row.x1 + 6:
                continue
            cy = centre(i)
            if abs(cy - own) > 1.25 * pitch:
                continue
            if min(centres, key=lambda c: abs(c - cy)) != own:
                continue
            out.append(i)
        return out
    return [i for i, r in enumerate(stroke_rects)
            if not (r & slot.row).is_empty
            and slot.row.y0 <= centre(i) <= slot.row.y1]


# Public name for OCR callers restricting crops to assigned ink.
row_ink_indices = _row_ink


def checkbox_report(slots, states, stroke_rects, polylines=None) -> list[dict]:
    """Per-box evaluation report: source, state, mark type."""
    report = []
    for slot in slots:
        st = states.get(slot.task_uid, "empty")
        if st == "empty" and slot.box_source == "printed":
            continue  # untouched printed slot: nothing to evaluate
        idx = _row_ink(slot, stroke_rects, polylines, slots)
        mark = classify_mark(
            slot.checkbox, [stroke_rects[i] for i in idx],
            [polylines[i] for i in idx] if polylines else None)
        force = plus_on_checkbox(slot, stroke_rects, polylines, slots)
        if force and mark not in ("x", "tick"):
            mark = "plus"
        report.append({
            "slot": slot.provenance.get("slot"),
            "box_source": slot.box_source,
            "state": st,
            "mark": mark,
            "task_uid": slot.task_uid,
            "force_add": force,
            "leading": leading_plus_or_t(slot, stroke_rects, polylines)[0],
        })
    return report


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
        idx = _row_ink(slot, stroke_rects, polylines, slots)
        if slot.box_source == "hand-drawn":
            # The box outline itself is not a mark / row content.
            idx = [i for i in idx
                   if not _is_frame_stroke(stroke_rects[i], slot.checkbox)]
            # A hand-drawn box with writing beside it is an open
            # task even before any mark: never "empty".
            if not idx:
                result[slot.task_uid] = "open"
                continue
        if not idx:
            result[slot.task_uid] = "empty"
            continue
        mark = classify_mark(
            slot.checkbox, [stroke_rects[i] for i in idx],
            [polylines[i] for i in idx] if polylines else None)
        if mark == "plus" or plus_on_checkbox(
                slot, stroke_rects, polylines, slots):
            # Plus on the box = force-add, plus below the last
            # box = title text; neither is a done mark (unless a
            # real x/tick is also in the box).
            if mark not in ("x", "tick"):
                result[slot.task_uid] = "open"
                continue
        result[slot.task_uid] = classify_done(
            slot.checkbox, [stroke_rects[i] for i in idx],
            min_ink=min_ink, box_margin=box_margin,
            polylines=[polylines[i] for i in idx] if polylines else None)
    return result

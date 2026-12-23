"""Margin-glyph detection on schedule day pages.

Position is time, glyph is action, handwriting is content. The strip left
of the printed time labels is otherwise empty, so a deliberate mark there
is a signal, and telling glyphs apart is pure stroke geometry -- no OCR:

- plus   = one narrow-tall stroke crossing one wide-short stroke
- minus  = one wide-short stroke with no vertical partner
- square = one compact, roughly square stroke (checkbox-style)

Which glyph triggers OCR is configurable (``BPS_GLYPH_OCR``, default
``plus``) because the vocabulary is provisional: swapping symbols later
is a config edit, not a rewrite. Minus glyphs are detected and recorded
but have no action yet (planned: attach to the existing meeting).
"""

from __future__ import annotations

import os
import re
import statistics
import sys
from dataclasses import dataclass, field

import pymupdf

GLYPH_KINDS = ("plus", "minus", "square")
DEFAULT_GLYPH_OCR = "plus"

# "8 AM", "12 PM" (spans may split number and AM/PM; lines are rejoined
# before matching) or 24h "13:00". A bare number never matches, so mini
# calendars and week numbers on the same page are ignored.
_TIME_LABEL = re.compile(
    r"^\s*(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])?\s*$"
)


@dataclass
class HourRow:
    hour: int  # 0-23
    minute: int
    label_rect: pymupdf.Rect
    center_y: float
    spacing: float = 28.0  # distance to neighbouring rows, pt

    @property
    def hhmm(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"

    @property
    def display(self) -> str:
        """12-hour display form, e.g. ``1:00 PM``."""
        suffix = "AM" if self.hour < 12 else "PM"
        hour12 = self.hour % 12 or 12
        return f"{hour12}:{self.minute:02d} {suffix}"


@dataclass
class Glyph:
    kind: str  # "plus" | "minus" | "square"
    row: HourRow
    rects: list[pymupdf.Rect] = field(default_factory=list)

    @property
    def center(self) -> tuple[float, float]:
        cx = statistics.fmean((r.x0 + r.x1) / 2 for r in self.rects)
        cy = statistics.fmean((r.y0 + r.y1) / 2 for r in self.rects)
        return cx, cy


def configured_ocr_glyph(env: dict | None = None) -> str:
    """Glyph kind that gates OCR, from ``BPS_GLYPH_OCR`` (default plus)."""
    value = (env if env is not None else os.environ).get(
        "BPS_GLYPH_OCR", DEFAULT_GLYPH_OCR
    )
    value = value.strip().lower()
    if value not in GLYPH_KINDS:
        print(
            f"boox-planner-sync: unknown BPS_GLYPH_OCR={value!r}, "
            f"expected one of {GLYPH_KINDS}; falling back to "
            f"{DEFAULT_GLYPH_OCR!r}",
            file=sys.stderr,
        )
        return DEFAULT_GLYPH_OCR
    return value


def parse_time_labels(page: pymupdf.Page) -> list[HourRow]:
    """Hour rows derived from the printed time labels on *page*.

    Handles AM/PM labels whose number and suffix are separate text spans
    and 24h ``HH:MM`` labels. Returns [] when the page has no schedule
    labels (notes/reflect pages), which simply disables glyph handling.
    """
    candidates: list[tuple[int, int, pymupdf.Rect]] = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            if not spans:
                continue
            text = "".join(s["text"] for s in spans)
            m = _TIME_LABEL.match(text)
            if not m:
                continue
            hour, minute, ampm = int(m[1]), m[2], m[3]
            if ampm is None and minute is None:
                continue  # bare number: not a time label
            if ampm is not None:
                if not 1 <= hour <= 12:
                    continue
                if ampm.lower() == "pm" and hour != 12:
                    hour += 12
                elif ampm.lower() == "am" and hour == 12:
                    hour = 0
            elif not 0 <= hour <= 23:
                continue
            minute = int(minute) if minute is not None else 0
            if minute > 59:
                continue
            rect = pymupdf.Rect(spans[0]["bbox"])
            for span in spans[1:]:
                rect |= pymupdf.Rect(span["bbox"])
            candidates.append((hour, minute, rect))

    if not candidates:
        return []

    # Labels form one column: keep the cluster sharing a similar x0 so a
    # stray time-like string elsewhere on the page cannot become a row.
    median_x0 = statistics.median(r.x0 for _, _, r in candidates)
    candidates = [c for c in candidates if abs(c[2].x0 - median_x0) <= 12]

    # Dedupe identical times (keep the topmost), sort by vertical position.
    by_time: dict[tuple[int, int], pymupdf.Rect] = {}
    for hour, minute, rect in sorted(candidates, key=lambda c: c[2].y0):
        by_time.setdefault((hour, minute), rect)
    rows = [
        HourRow(
            hour=hour,
            minute=minute,
            label_rect=rect,
            center_y=(rect.y0 + rect.y1) / 2,
        )
        for (hour, minute), rect in by_time.items()
    ]
    rows.sort(key=lambda r: r.center_y)
    if len(rows) >= 2:
        spacing = statistics.median(
            b.center_y - a.center_y for a, b in zip(rows, rows[1:])
        )
        if spacing > 0:
            for row in rows:
                row.spacing = spacing
    return rows


def _is_vertical(rect: pymupdf.Rect) -> bool:
    w, h = rect.width, rect.height
    return h >= 8 and w <= 6 and h >= 2.5 * w


def _is_horizontal(rect: pymupdf.Rect) -> bool:
    w, h = rect.width, rect.height
    return w >= 8 and h <= 6 and w >= 2.5 * h


def _is_square(rect: pymupdf.Rect) -> bool:
    w, h = rect.width, rect.height
    return (
        6 <= w <= 26
        and 6 <= h <= 26
        and 0.6 <= w / h <= 1.67
        and not _is_vertical(rect)
        and not _is_horizontal(rect)
    )


def _nearest_row(rows: list[HourRow], y: float) -> HourRow | None:
    row = min(rows, key=lambda r: abs(r.center_y - y), default=None)
    if row is None or abs(row.center_y - y) > 0.75 * row.spacing:
        return None
    return row


def detect_glyphs(
    rects: list[pymupdf.Rect], rows: list[HourRow]
) -> list[Glyph]:
    """Classify margin strokes into glyphs assigned to hour rows.

    Pure geometry over stroke rectangles, so it is unit-testable with
    coordinates taken from a real page. Strokes outside the margin strip
    (left of the time labels) are handwriting, never glyphs.
    """
    if not rows:
        return []
    margin_x = min(r.label_rect.x0 for r in rows)
    margin = [r for r in rects if r.x1 <= margin_x + 2]

    verticals = [r for r in margin if _is_vertical(r)]
    horizontals = [r for r in margin if _is_horizontal(r)]
    squares = [
        r for r in margin
        if _is_square(r) and r not in verticals and r not in horizontals
    ]

    glyphs: list[Glyph] = []
    used_h: set[int] = set()
    for v in verticals:
        vcx, vcy = (v.x0 + v.x1) / 2, (v.y0 + v.y1) / 2
        partner = None
        partner_dist = None
        for i, h in enumerate(horizontals):
            if i in used_h:
                continue
            dx = abs((h.x0 + h.x1) / 2 - vcx)
            dy = abs((h.y0 + h.y1) / 2 - vcy)
            if dx <= 8 and dy <= 8:
                dist = dx + dy
                if partner_dist is None or dist < partner_dist:
                    partner, partner_dist = i, dist
        if partner is None:
            continue  # lone vertical: no meaning assigned (yet)
        used_h.add(partner)
        rect_pair = [v, horizontals[partner]]
        cy = statistics.fmean((r.y0 + r.y1) / 2 for r in rect_pair)
        row = _nearest_row(rows, cy)
        if row is not None:
            glyphs.append(Glyph(kind="plus", row=row, rects=rect_pair))

    for i, h in enumerate(horizontals):
        if i in used_h:
            continue
        row = _nearest_row(rows, (h.y0 + h.y1) / 2)
        if row is not None:
            glyphs.append(Glyph(kind="minus", row=row, rects=[h]))

    for s in squares:
        row = _nearest_row(rows, (s.y0 + s.y1) / 2)
        if row is not None:
            glyphs.append(Glyph(kind="square", row=row, rects=[s]))

    glyphs.sort(key=lambda g: (g.row.center_y, g.kind))
    return glyphs


def _annot_rect(annot) -> pymupdf.Rect:
    """Tight stroke bounds.

    BOOX ink is Stamp annotations with tight rects and no vertices;
    standard Ink annotations report inflated bounds, so derive those
    from their vertices instead.
    """
    vertices = annot.vertices or []
    points = [pt for stroke in vertices if stroke for pt in stroke]
    if points:
        xs = [pt[0] for pt in points]
        ys = [pt[1] for pt in points]
        return pymupdf.Rect(min(xs), min(ys), max(xs), max(ys))
    return annot.rect


def stroke_rects(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Tight bounds of every ink stroke annotation on *page*."""
    return [_annot_rect(annot) for annot in page.annots() or []]


def page_glyphs(
    page: pymupdf.Page, rows: list[HourRow] | None = None
) -> list[Glyph]:
    """Glyphs on *page* from its ink annotation rectangles."""
    if rows is None:
        rows = parse_time_labels(page)
    return detect_glyphs(stroke_rects(page), rows)

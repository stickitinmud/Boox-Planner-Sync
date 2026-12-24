"""OCR of the day-page notes section into structured Markdown.

The notes section is the area under Top Priorities, right of the
hourly schedule. Ink strokes there are clustered into text lines by
geometry, each line is OCR'd with the existing engine (ocr_rect),
and structure is recovered from stroke geometry + OCR text:

- a small compact mark separated from the text (or a leading
  bullet/dash in the OCR text) -> bullet item
- a leading ``1.`` / ``2)`` in the OCR text -> numbered item
- a long horizontal stroke under a line -> that line is a heading
- line x-offset clustering -> outline indent levels (primary);
  optional leading arrow markers (``->``, ``>``) add a level each
  when BPS_NOTES_OCR_MARKERS is on (fallback if indents misread)

Config: BPS_NOTES_OCR=work (default, work-route email only) | on
(both routes) | off. BPS_NOTES_OCR_MARKERS=on|off (default on).
Best-effort like all OCR here: failure yields "" and never raises.
"""

from __future__ import annotations

import html
import os
import re
from dataclasses import dataclass, field

import pymupdf

from .glyphs import stroke_rects
from .ocr import OcrFn, ocr_disabled, ocr_rect
from .zones import PageZones, derive_zones

INDENT_STEP = 16.0  # pt per outline level
MAX_LEVEL = 4


def notes_ocr_mode(env=None) -> str:
    """work (default) | on | off."""
    env = os.environ if env is None else env
    raw = (env.get("BPS_NOTES_OCR") or "work").strip().lower()
    if raw in ("off", "none", "false", "no", "0", "disabled"):
        return "off"
    if raw in ("on", "true", "yes", "1", "enabled", "all", "both"):
        return "on"
    return "work"


def markers_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return (env.get("BPS_NOTES_OCR_MARKERS") or "on").strip().lower() not in (
        "off", "none", "false", "no", "0", "disabled",
    )


def notes_rect(page: pymupdf.Page, zones: PageZones | None = None) -> pymupdf.Rect | None:
    """Notes section: under Top Priorities, right of the hourly grid."""
    zones = zones or derive_zones(page, "day")
    prio = next((z.rect for z in zones.zones if z.name == "top-priorities"), None)
    if prio is not None:
        rect = pymupdf.Rect(prio.x0, prio.y1, page.rect.x1 - 4, page.rect.y1 - 4)
    elif zones.rows:
        # No priorities column: right of the hourly writing block.
        x0 = max(r.label_rect.x1 for r in zones.rows) + 108
        rect = pymupdf.Rect(x0, zones.rows[0].label_rect.y0, page.rect.x1 - 4, page.rect.y1 - 4)
    else:
        return None
    return rect if not rect.is_empty and rect.width > 40 and rect.height > 20 else None


@dataclass
class NoteLine:
    text: str
    level: int = 0
    kind: str = "text"  # text | bullet | numbered | heading
    number: int | None = None


@dataclass
class _Line:
    rects: list = field(default_factory=list)
    underline: bool = False

    @property
    def rect(self) -> pymupdf.Rect:
        r = pymupdf.Rect(self.rects[0])
        for x in self.rects[1:]:
            r |= x
        return r

    @property
    def center_y(self) -> float:
        r = self.rect
        return (r.y0 + r.y1) / 2


def _is_underline(r: pymupdf.Rect) -> bool:
    return r.width >= 28 and r.height <= 3.5 and r.width >= 8 * max(r.height, 0.5)


def _is_bullet_mark(r: pymupdf.Rect, line: _Line) -> bool:
    others = [x for x in line.rects if x is not r]
    return (
        r.width <= 7 and r.height <= 7 and bool(others)
        and min(x.x0 for x in others) - r.x1 >= 3
        and r.x0 <= min(x.x0 for x in others)
    )


def cluster_lines(rects: list[pymupdf.Rect]) -> list[_Line]:
    """Group stroke rects into text lines; underlines flag headings."""
    underlines = [r for r in rects if _is_underline(r)]
    ink = [r for r in rects if not _is_underline(r)]
    lines: list[_Line] = []
    for r in sorted(ink, key=lambda r: ((r.y0 + r.y1) / 2, r.x0)):
        cy = (r.y0 + r.y1) / 2
        best = None
        for line in lines:
            tol = max(6.0, 0.6 * max(line.rect.height, r.height))
            if abs(line.center_y - cy) <= tol:
                best = line
                break
        if best is None:
            lines.append(_Line(rects=[r]))
        else:
            best.rects.append(r)
    lines.sort(key=lambda line: line.center_y)
    for u in underlines:
        # Heading underline sits just below its text line, spanning it.
        above = [line for line in lines
                 if 0 <= u.y0 - line.rect.y1 <= 8
                 and u.x0 <= line.rect.x1 and u.x1 >= line.rect.x0]
        if above:
            max(above, key=lambda line: line.rect.y1).underline = True
    return lines


_NUMBERED = re.compile(r"^(\d{1,3})[.)]\s+(.*)$")
_BULLET_TEXT = re.compile(r"^[•·▪◦*\-–—]\s+(.*)$")
_MARKER = re.compile(r"^(?:->|→|>)\s*")


def structure_lines(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    ocr_fn: OcrFn | None = None,
    use_markers: bool | None = None,
) -> list[NoteLine]:
    """OCR ink lines inside *rect* and recover outline structure."""
    if use_markers is None:
        use_markers = markers_enabled()
    ink = [r for r in stroke_rects(page)
           if rect.x0 <= (r.x0 + r.x1) / 2 <= rect.x1
           and rect.y0 <= (r.y0 + r.y1) / 2 <= rect.y1]
    raw = cluster_lines(ink)
    if not raw:
        return []
    # Indent baseline = leftmost text start (bullet marks excluded).
    starts = []
    prepared = []
    for line in raw:
        bullets = [r for r in line.rects if _is_bullet_mark(r, line)]
        text_rects = [r for r in line.rects if r not in bullets]
        if not text_rects:
            continue
        crop = pymupdf.Rect(text_rects[0])
        for r in text_rects[1:]:
            crop |= r
        crop = pymupdf.Rect(crop.x0 - 3, crop.y0 - 3, crop.x1 + 3, crop.y1 + 3)
        # Bullet items indent from the mark, not the text after it.
        starts.append(min((r.x0 for r in bullets), default=crop.x0 + 3))
        prepared.append((line, bool(bullets), crop))
    if not prepared:
        return []
    # Cluster text starts into indent columns (headings excluded:
    # they sit at the margin but are not outline level 0 evidence).
    columns: list[float] = []
    for start in sorted(starts):
        if not columns or start - columns[-1] > 10:
            columns.append(start)
    out: list[NoteLine] = []
    for (line, has_bullet, crop), start in zip(prepared, starts, strict=True):
        text = ocr_rect(page, crop, ocr_fn=ocr_fn)
        if not text:
            continue
        level = min(MAX_LEVEL, sum(1 for c in columns if start - c > 10))
        if use_markers:
            while True:
                m = _MARKER.match(text)
                if not m:
                    break
                level = min(MAX_LEVEL, level + 1)
                text = text[m.end():].strip()
        if line.underline:
            out.append(NoteLine(text=text, level=0, kind="heading"))
            continue
        m = _NUMBERED.match(text)
        if m:
            out.append(NoteLine(text=m.group(2), level=level,
                                kind="numbered", number=int(m.group(1))))
            continue
        m = _BULLET_TEXT.match(text)
        if m:
            out.append(NoteLine(text=m.group(1), level=level, kind="bullet"))
            continue
        out.append(NoteLine(text=text, level=level,
                            kind="bullet" if has_bullet else "text"))
    return out


def render_markdown(lines: list[NoteLine]) -> str:
    out = []
    for line in lines:
        pad = "  " * line.level
        if line.kind == "heading":
            out += ["", f"## {line.text}", ""]
        elif line.kind == "bullet":
            out.append(f"{pad}- {line.text}")
        elif line.kind == "numbered":
            out.append(f"{pad}{line.number}. {line.text}")
        else:
            out.append(f"{pad}{line.text}")
    return "\n".join(out).strip()


def render_html(lines: list[NoteLine]) -> str:
    """Nested-list HTML equivalent of the Markdown outline."""
    parts: list[str] = []
    stack: list[str] = []  # open list tags by level

    def close_to(level: int) -> None:
        while len(stack) > level:
            parts.append(f"</{stack.pop()}>")

    for line in lines:
        if line.kind == "heading":
            close_to(0)
            parts.append(f"<h2>{html.escape(line.text)}</h2>")
        elif line.kind in ("bullet", "numbered"):
            tag = "ul" if line.kind == "bullet" else "ol"
            close_to(line.level + 1)
            if stack and stack[-1] != tag:
                close_to(line.level)
            while len(stack) < line.level + 1:
                parts.append(f"<{tag}>")
                stack.append(tag)
            parts.append(f"<li>{html.escape(line.text)}</li>")
        else:
            close_to(0)
            parts.append(f"<p>{html.escape(line.text)}</p>")
    close_to(0)
    return "\n".join(parts)


def notes_markdown(
    page: pymupdf.Page,
    zones: PageZones | None = None,
    ocr_fn: OcrFn | None = None,
) -> tuple[str, str]:
    """(markdown, html) for the day page notes section; ("","") if none."""
    if ocr_fn is None and ocr_disabled():
        return "", ""
    rect = notes_rect(page, zones)
    if rect is None:
        return "", ""
    try:
        lines = structure_lines(page, rect, ocr_fn=ocr_fn)
    except Exception:  # OCR is best-effort, never crash the poll
        return "", ""
    if not lines:
        return "", ""
    return render_markdown(lines), render_html(lines)

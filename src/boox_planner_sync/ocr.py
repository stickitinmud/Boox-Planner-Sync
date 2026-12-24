"""Glyph-gated OCR of handwritten hour blocks.

Only blocks whose row carries the configured glyph (default: plus in
the left margin) are OCR'd; a row without the glyph is never sent to
the OCR engine. The engine is an external command (``BPS_OCR_CMD``,
default ``tesseract stdin stdout --psm 8``) receiving a 300 dpi PNG
crop on stdin and printing text on stdout, so a better handwriting
engine can be swapped in without code changes. OCR is best-effort:
a missing/failing command logs to stderr and yields None, never
crashing the pipeline -- the handwriting extract is still emitted.

OCR can be switched off entirely (``BPS_OCR=off``, or equivalently
``BPS_OCR_CMD=off``/``none``): no engine is invoked and no crop is
rendered; glyphs, extracts and ICS files are still emitted, with
generic titles where OCR would have supplied one.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

import pymupdf

from .wordrank import rerank_text
from .glyphs import (
    Glyph,
    HourRow,
    configured_ocr_glyph,
    page_glyphs,
    parse_time_labels,
    stroke_polylines,
    stroke_rects,
)

DEFAULT_OCR_CMD = "tesseract stdin stdout --psm 8"
OCR_OFF_VALUES = frozenset({"off", "none", "false", "no", "0", "disabled"})
OCR_ON_VALUES = frozenset({"on", "true", "yes", "1", "enabled"})


def ocr_disabled(cmd: str | None = None, env=None) -> bool:
    """True when OCR is switched off via BPS_OCR or BPS_OCR_CMD.

    ``BPS_OCR=off`` (also none/false/no/0/disabled) disables OCR, as
    does ``BPS_OCR_CMD=off``/``none`` (passed as *cmd* or in the
    environment). Any off value wins, so a stray ``BPS_OCR=on`` cannot
    resurrect an engine the command setting turned off.
    """
    env = os.environ if env is None else env
    switch = (env.get("BPS_OCR") or "").strip().lower()
    if switch in OCR_OFF_VALUES:
        return True
    command = cmd if cmd is not None else env.get("BPS_OCR_CMD")
    return (command or "").strip().lower() in OCR_OFF_VALUES


OCR_DPI = 300
# Writing block width right of the time label. On the owner's planner the
# label ends at x~65 and entries run to x~145; +105pt covers the block
# without reaching the neighbouring column.
BLOCK_WIDTH = 105.0
DESCENDER_ALLOWANCE = 6.0

# Injectable for tests: PNG bytes in, recognised text (or None) out.
OcrFn = Callable[[bytes], "str | None"]


@dataclass
class OcrEntry:
    row: HourRow
    glyph: Glyph
    text: str | None  # None when OCR was unavailable/failed

    @property
    def line(self) -> str | None:
        """``1:00 PM text`` (12-hour), or None if there is no text."""
        if not self.text:
            return None
        return f"{self.row.display} {self.text}"


def default_ocr(png: bytes, cmd: str | None = None, force: bool = False) -> str | None:
    """Run the configured OCR command over *png*; None on any failure.

    Returns None without invoking anything when OCR is switched off
    (BPS_OCR=off or BPS_OCR_CMD=off/none).
    """
    if ocr_disabled(cmd=cmd) and not force:
        return None
    command = cmd or os.environ.get("BPS_OCR_CMD") or DEFAULT_OCR_CMD
    if command.strip().lower() in OCR_OFF_VALUES:
        command = DEFAULT_OCR_CMD
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        print(f"boox-planner-sync: bad BPS_OCR_CMD {command!r}: {exc}", file=sys.stderr)
        return None
    if not argv:
        print("boox-planner-sync: empty BPS_OCR_CMD", file=sys.stderr)
        return None
    try:
        proc = subprocess.run(argv, input=png, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(
            f"boox-planner-sync: OCR command {argv[0]!r} unavailable: {exc}",
            file=sys.stderr,
        )
        return None
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()
        print(
            f"boox-planner-sync: OCR command {argv[0]!r} failed "
            f"(exit {proc.returncode}){': ' + detail if detail else ''}",
            file=sys.stderr,
        )
        return None
    text = " ".join(proc.stdout.decode(errors="replace").split())
    return text or None


def block_rect(row: HourRow, page_rect: pymupdf.Rect) -> pymupdf.Rect:
    """Crop rectangle for the handwritten block beside *row*."""
    x0 = row.label_rect.x1 + 2
    x1 = min(page_rect.x1, row.label_rect.x1 + BLOCK_WIDTH)
    y0 = max(page_rect.y0, row.center_y - row.spacing / 2)
    y1 = min(page_rect.y1, row.center_y + row.spacing / 2 + DESCENDER_ALLOWANCE)
    return pymupdf.Rect(x0, y0, x1, y1)


def tight_block_rect(page: pymupdf.Page, row: HourRow) -> pymupdf.Rect:
    """Block crop tightened to the ink actually in the row.

    Handwriting models resize the whole crop; a wide, mostly-empty
    block squashes the writing. Union the stroke bounds whose centers
    fall in the block, pad a little, fall back to the full block.
    """
    block = block_rect(row, page.rect)
    ink = [
        r
        for r in stroke_rects(page)
        if block.x0 <= (r.x0 + r.x1) / 2 <= block.x1 and block.y0 <= (r.y0 + r.y1) / 2 <= block.y1
    ]
    if not ink:
        return block
    pad = 5.0
    tight = pymupdf.Rect(
        min(r.x0 for r in ink) - pad,
        min(r.y0 for r in ink) - pad,
        max(r.x1 for r in ink) + pad,
        max(r.y1 for r in ink) + pad,
    )
    return tight & page.rect


INK_PAD = 6.0  # pt of white border around ink-only crops


def render_ink_png(page: pymupdf.Page, clip: pymupdf.Rect, dpi: int = OCR_DPI) -> bytes:
    """PNG of annotation ink inside *clip* only -- no printed page.

    Printed planner furniture (hour labels, ruled lines, checkbox
    outlines, headings) inside a crop reads as garbage characters to
    a handwriting engine, so crops are re-drawn from stroke
    polylines on white instead of rasterising the page. Strokes
    without recovered vertices fall back to their tight rect outline.
    """
    clip = clip & page.rect
    doc = pymupdf.open()
    try:
        out = doc.new_page(width=clip.width + 2 * INK_PAD,
                           height=clip.height + 2 * INK_PAD)
        shape = out.new_shape()
        rects = stroke_rects(page)
        lines = stroke_polylines(page)
        for rect, points in zip(rects, lines, strict=True):
            if (rect & clip).is_empty:
                continue
            if points and len(points) >= 2:
                pts = [(x - clip.x0 + INK_PAD, y - clip.y0 + INK_PAD)
                       for x, y in points]
            else:
                r = rect & clip
                pts = [(r.x0 - clip.x0 + INK_PAD, r.y0 - clip.y0 + INK_PAD),
                       (r.x1 - clip.x0 + INK_PAD, r.y0 - clip.y0 + INK_PAD),
                       (r.x1 - clip.x0 + INK_PAD, r.y1 - clip.y0 + INK_PAD),
                       (r.x0 - clip.x0 + INK_PAD, r.y1 - clip.y0 + INK_PAD),
                       (r.x0 - clip.x0 + INK_PAD, r.y0 - clip.y0 + INK_PAD)]
            shape.draw_polyline(pts)
            shape.finish(color=(0, 0, 0), width=1.5, closePath=False,
                         lineCap=1, lineJoin=1)
        shape.commit()
        return out.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY).tobytes("png")
    finally:
        doc.close()


def tight_ink_rect(page: pymupdf.Page, rect: pymupdf.Rect,
                   exclude: pymupdf.Rect | None = None) -> pymupdf.Rect | None:
    """*rect* tightened to ink inside it; None when there is no ink.

    Ink whose centre falls in *exclude* (e.g. a checkbox and its
    tick, left of the writing) does not count and does not widen
    the crop. Per-row crops: one checklist row / notes line at a
    time, tight to that row's writing, never the whole block.
    """
    ink = []
    for r in stroke_rects(page):
        cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        if not (rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1):
            continue
        if exclude is not None and exclude.x0 <= cx <= exclude.x1 \
                and exclude.y0 <= cy <= exclude.y1:
            continue
        ink.append(r)
    if not ink:
        return None
    pad = 3.0
    tight = pymupdf.Rect(min(r.x0 for r in ink) - pad,
                         min(r.y0 for r in ink) - pad,
                         max(r.x1 for r in ink) + pad,
                         max(r.y1 for r in ink) + pad)
    return tight & page.rect


def ocr_row(page: pymupdf.Page, row: HourRow, ocr_fn: OcrFn | None = None) -> str | None:
    """Render *row*'s block at 300 dpi and OCR it; None if unavailable.

    With no injected *ocr_fn* and OCR switched off, returns None
    before rendering anything.
    """
    if ocr_fn is None and ocr_disabled():
        return None
    clip = tight_block_rect(page, row)
    if clip.is_empty:
        return None
    png = render_ink_png(page, clip)
    if ocr_fn is not None:
        try:
            text = ocr_fn(png)
        except Exception as exc:  # injected engines must not crash us
            print(f"boox-planner-sync: OCR function failed: {exc}", file=sys.stderr)
            return None
    else:
        text = default_ocr(png)
    if text is None:
        return None
    return rerank_text(" ".join(str(text).split())) or None


def ocr_rect(page: pymupdf.Page, rect: pymupdf.Rect, ocr_fn: OcrFn | None = None) -> str | None:
    """OCR one arbitrary crop (index title line, note heading).

    Same contract as ocr_row: None when OCR is off/unavailable,
    never raises for an injected engine failure.
    """
    if ocr_fn is None and ocr_disabled():
        return None
    clip = rect & page.rect
    if clip.is_empty:
        return None
    png = render_ink_png(page, clip)
    if ocr_fn is not None:
        try:
            text = ocr_fn(png)
        except Exception as exc:
            print(f"boox-planner-sync: OCR function failed: {exc}", file=sys.stderr)
            return None
    else:
        text = default_ocr(png)
    if text is None:
        return None
    return rerank_text(" ".join(str(text).split())) or None


def ocr_ink_rect(page: pymupdf.Page, rect: pymupdf.Rect,
                 ocr_fn: OcrFn | None = None,
                 exclude: pymupdf.Rect | None = None) -> str | None:
    """OCR one row: crop tight to its ink, ink-only render.

    No ink in the row (outside *exclude*) -> None without invoking
    the engine, so empty checklist rows cost no OCR call and cannot
    hallucinate text from printed furniture.
    """
    tight = tight_ink_rect(page, rect, exclude=exclude)
    if tight is None or tight.is_empty:
        return None
    return ocr_rect(page, tight, ocr_fn=ocr_fn)


def ocr_page(
    page: pymupdf.Page,
    glyph_kind: str | None = None,
    ocr_fn: OcrFn | None = None,
    rows: list[HourRow] | None = None,
    glyphs: list[Glyph] | None = None,
) -> list[OcrEntry]:
    """OCR every block on *page* gated by the configured glyph.

    Rows without the glyph are not OCR'd at all. Entries keep
    ``text=None`` when OCR was unavailable so callers can report why.
    """
    if glyph_kind is None:
        glyph_kind = configured_ocr_glyph()
    if rows is None:
        rows = parse_time_labels(page)
    if glyphs is None:
        glyphs = page_glyphs(page, rows)
    entries = []
    seen_rows: set[tuple[int, int]] = set()
    for glyph in glyphs:
        if glyph.kind != glyph_kind or glyph.row is None:
            continue  # task-zone glyphs have no hour row to OCR
        key = (glyph.row.hour, glyph.row.minute)
        if key in seen_rows:
            continue
        seen_rows.add(key)
        entries.append(OcrEntry(row=glyph.row, glyph=glyph, text=ocr_row(page, glyph.row, ocr_fn)))
    entries.sort(key=lambda e: e.row.center_y)
    return entries


def ocr_bracket_rows(
    page: pymupdf.Page,
    rows: list[HourRow],
    start: HourRow,
    end: HourRow,
    ocr_fn: OcrFn | None = None,
) -> list[str]:
    """OCR writing in bracketed rows (start inclusive, end exclusive).

    Reuses the tight per-row crop. Rows with no ink in the writing
    block are skipped without calling the engine. Best-effort: any
    OCR failure yields fewer/no lines, never an exception, so the
    caller falls back to a generic event summary.
    """
    lines: list[str] = []
    ink_rects = stroke_rects(page)
    for row in rows:
        if not (start.center_y - 1 <= row.center_y < end.center_y - 1):
            continue
        block = block_rect(row, page.rect)
        has_ink = any(
            block.x0 <= (r.x0 + r.x1) / 2 <= block.x1 and block.y0 <= (r.y0 + r.y1) / 2 <= block.y1
            for r in ink_rects
        )
        if not has_ink:
            continue
        try:
            text = ocr_row(page, row, ocr_fn)
        except Exception as exc:  # belt and braces: never crash pipeline
            print(f"boox-planner-sync: bracket OCR failed: {exc}", file=sys.stderr)
            continue
        if text:
            lines.append(text)
    return lines

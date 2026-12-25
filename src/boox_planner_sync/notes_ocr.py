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

Opt-out glyph: writing ``OCR`` at the top-left of the notes section
and drawing a big X over the letters excludes that notes block
from OCR (see ocr_excluded). Geometry only -- the crossed-out
letters are not themselves OCR'd to decide.
"""

from __future__ import annotations

import html
import os
import re
import statistics
from dataclasses import dataclass, field

import pymupdf

from .glyphs import ink_centre_y, stroke_polylines, stroke_rects
from .ocr import OcrFn, ocr_disabled, ocr_rect_result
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


# OCR-exclude marker zone: top-left corner of the notes section.
EXCLUDE_ZONE_W = 96.0
EXCLUDE_ZONE_H = 48.0


def _diagonal_sign(points) -> int:
    """+1 for a \\ stroke, -1 for /, 0 when not a long diagonal."""
    if not points or len(points) < 2:
        return 0
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    if max(xs) - min(xs) < 18 or max(ys) - min(ys) < 12:
        return 0
    # End-to-end direction; a letter stroke ends near where it began.
    dx = points[-1][0] - points[0][0]
    dy = points[-1][1] - points[0][1]
    if abs(dx) < 14 or abs(dy) < 9:
        return 0
    return 1 if dx * dy > 0 else -1


def ocr_excluded(page: pymupdf.Page, rect: pymupdf.Rect) -> bool:
    """True for ``OCR`` + big X at the top-left of the notes block.

    Two long crossing diagonals (or one self-crossing stroke) in
    the corner zone, over other ink -- the letters underneath.
    A plain X with nothing under it, letters without the X, or an
    X elsewhere in the notes do not exclude: position is part of
    the glyph, same as everywhere else in this project.
    """
    zone = pymupdf.Rect(rect.x0, rect.y0,
                        min(rect.x1, rect.x0 + EXCLUDE_ZONE_W),
                        min(rect.y1, rect.y0 + EXCLUDE_ZONE_H))
    rects = stroke_rects(page)
    lines = stroke_polylines(page)
    corner = [(r, pts) for r, pts in zip(rects, lines, strict=True)
              if zone.x0 <= (r.x0 + r.x1) / 2 <= zone.x1
              and zone.y0 <= (r.y0 + r.y1) / 2 <= zone.y1]
    diagonals = [(r, _diagonal_sign(pts)) for r, pts in corner]
    diagonals = [(r, s) for r, s in diagonals if s]
    x_rects: list[pymupdf.Rect] = []
    for r1, s1 in diagonals:
        for r2, s2 in diagonals:
            if s1 != -s2 or r1 is r2:
                continue
            overlap = r1 & r2
            if not overlap.is_empty and overlap.width >= 10 \
                    and overlap.height >= 7:
                x_rects = [r1, r2]
                break
        if x_rects:
            break
    if not x_rects:
        # One-stroke X: long segments of both diagonal signs.
        for r, pts in corner:
            if r.width < 24 or r.height < 16 or not pts:
                continue
            signs = {_diagonal_sign([pts[i], pts[j]])
                     for i in range(len(pts)) for j in range(i + 1, len(pts))
                     if abs(pts[j][0] - pts[i][0]) >= 18}
            if signs >= {1, -1}:
                x_rects = [r]
                break
    if not x_rects:
        return False
    union = pymupdf.Rect(x_rects[0])
    for r in x_rects[1:]:
        union |= r
    if union.width < 24 or union.height < 16:
        return False
    # Letters under the X: other ink inside its bounds.
    under = [r for r, _pts in corner
             if r not in x_rects
             and union.x0 - 4 <= (r.x0 + r.x1) / 2 <= union.x1 + 4
             and union.y0 - 4 <= (r.y0 + r.y1) / 2 <= union.y1 + 4]
    return len(under) >= 2


@dataclass
class NoteLine:
    text: str
    level: int = 0
    kind: str = "text"  # text | bullet | numbered | heading
    number: int | None = None
    confidence: float | None = None
    alternatives: list = field(default_factory=list)
    tokens: list = field(default_factory=list)
    weakest_token: dict | None = None


@dataclass
class _Line:
    rects: list = field(default_factory=list)
    # Ink-density centre per rect (parallel to rects) when stroke
    # polylines are available; rect centre otherwise. A word
    # stroke's rect spans ascender to descender, but most of its
    # ink length sits in the x-height band -- the rect centre
    # jitters with whichever tall letter the word happens to
    # contain, the ink centre does not (Jan 22 line 3 fragmented
    # into ascender / x-height / descender clusters).
    centres: list = field(default_factory=list)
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

    @property
    def typical_height(self) -> float:
        """Median stroke height -- robust against one tall stroke."""
        return statistics.median(r.height for r in self.rects)

    @property
    def core_band(self) -> tuple[float, float]:
        """Median core interval of the line's substantial strokes.

        A stroke's core is its middle 40% vertically: ascenders and
        descenders are trimmed, so tall cursive spanning two ruled
        lines still has a core near its x-height band. Medians, not
        the union rect, so one descender-heavy word cannot drag the
        band (and the whole line) down into the next line -- the
        cascade that merged/missing lines in large handwriting.
        Small marks (i-dots, bullets) do not move the band.
        """
        typical = self.typical_height
        centres = self.centres or [None] * len(self.rects)
        cores = [_core(r, c) for r, c in zip(self.rects, centres, strict=True)
                 if r.height >= 0.5 * typical]
        return (statistics.median(c[0] for c in cores),
                statistics.median(c[1] for c in cores))

    @property
    def core_center_y(self) -> float:
        top, bottom = self.core_band
        return (top + bottom) / 2


def _is_underline(r: pymupdf.Rect) -> bool:
    return r.width >= 28 and r.height <= 3.5 and r.width >= 8 * max(r.height, 0.5)


def _is_bullet_mark(r: pymupdf.Rect, line: _Line) -> bool:
    others = [x for x in line.rects if x is not r]
    return (
        r.width <= 7 and r.height <= 7 and bool(others)
        and min(x.x0 for x in others) - r.x1 >= 3
        and r.x0 <= min(x.x0 for x in others)
    )


def _core(r: pymupdf.Rect, centre: float | None = None) -> tuple[float, float]:
    """Middle 40% vertically, centred on the ink-density centre
    when known (asc/desc trimmed either way)."""
    cy = centre if centre is not None else (r.y0 + r.y1) / 2
    half = 0.2 * r.height
    return (cy - half, cy + half)




def _overlap_ratio(a: tuple[float, float], b: tuple[float, float]) -> float:
    overlap = min(a[1], b[1]) - max(a[0], b[0])
    if overlap <= 0:
        return 0.0
    return overlap / max(min(a[1] - a[0], b[1] - b[0]), 0.5)


def _assign(r: pymupdf.Rect, lines: list[_Line],
            centre: float | None = None) -> _Line | None:
    """Best line for a stroke, by core-band overlap.

    Ruled lines are not consulted: tall handwriting spans two of
    them, descenders cross into the next line's ascender zone, and
    centre-distance against the growing union rect cascades --
    one low word pulls the line centre down, the next line then
    falls inside tolerance and merges, and TrOCR (single-line)
    silently drops the merged-away text. Core bands stay put.
    """
    core = _core(r, centre)
    cy = centre if centre is not None else (r.y0 + r.y1) / 2
    scored = []
    for line in lines:
        ratio = _overlap_ratio(core, line.core_band)
        dist = abs(line.core_center_y - cy)
        scored.append((ratio, -dist, line))
    if scored:
        ratio, _neg_dist, line = max(scored, key=lambda s: (s[0], s[1]))
        if ratio >= 0.2:
            return line
        # Near-identical centres with tiny cores (small writing,
        # punctuation): still the same line.
        if -_neg_dist <= max(4.0, 0.22 * max(r.height,
                                             line.typical_height)):
            return line
    # Small detached mark (i-dot, apostrophe, bullet): its core
    # sits outside every band. Attach to the line whose ink it
    # horizontally aligns with and whose vertical span it falls
    # in/near -- an i-dot is midway between two line centres, so
    # centre distance alone would give it to the line above.
    if r.height <= 8:
        candidates = []
        for line in lines:
            if not (line.rect.y0 - 6 <= cy <= line.rect.y1 + 6):
                continue
            x_gap = min(
                max(x.x0 - r.x1, r.x0 - x.x1, 0.0) for x in line.rects)
            # A detached mark above a line's core band (i-dot,
            # apostrophe in the ascender zone) belongs to that
            # line, not to the line above whose descender zone it
            # also falls in.
            below_core = cy > line.core_band[1]
            candidates.append((below_core, x_gap,
                               abs(line.core_center_y - cy), line))
        if candidates:
            return min(candidates, key=lambda c: (c[0], c[1], c[2]))[3]
    return None


def cluster_lines(rects: list[pymupdf.Rect],
                  polylines: list | None = None) -> list[_Line]:
    """Group stroke rects into text lines; underlines flag headings.

    *polylines*, when given, parallels *rects* and supplies
    ink-density centres (see ink_centre_y); rect-only clustering
    is the fallback for flattened ink.
    """
    pairs = [(r, ink_centre_y(polylines[i], r)
              if polylines and i < len(polylines) else None)
             for i, r in enumerate(rects)]
    underlines = [r for r, _c in pairs if _is_underline(r)]
    ink = [(r, c) for r, c in pairs if not _is_underline(r)]
    lines: list[_Line] = []
    # Substantial strokes first, small detached marks (i-dots,
    # bullets) after: a dot's centre sorts before its own line's
    # words, and attaching it to the only line that exists yet
    # would give it to the line above.
    for r, c in sorted(ink, key=lambda rc: (
            rc[0].height <= 8,
            rc[1] if rc[1] is not None else (rc[0].y0 + rc[0].y1) / 2,
            rc[0].x0)):
        best = _assign(r, lines, c)
        if best is None:
            lines.append(_Line(rects=[r], centres=[c]))
        else:
            best.rects.append(r)
            best.centres.append(c)
    # Merge fragments of one text line split by ascender/x-height
    # centre jitter (Jan 18: 4 written lines became 10 OCR
    # fragments; Jan 22 line 3, "It's just one of hundreds",
    # split into ascender / x-height / descender fragments).
    # Best pair first, iteratively: fragments of one line sit
    # closer than the line pitch, and merging the closest pair
    # first stops a fragment being swallowed by the neighbouring
    # line before its own line claims it. Genuinely distinct
    # tall lines sit ~24-28 pt apart, so the absolute cap keeps
    # them distinct however tall the strokes are; small writing
    # (15 pt pitch, ~11 pt strokes) is protected by the ratio.
    while len(lines) > 1:
        lines.sort(key=lambda line: line.core_center_y)
        best = None
        for a, b in zip(lines, lines[1:], strict=False):
            gap = b.core_center_y - a.core_center_y
            scale = max(a.typical_height, b.typical_height)
            x_overlap = min(a.rect.x1, b.rect.x1) \
                - max(a.rect.x0, b.rect.x0)
            if gap < min(19.0, 0.65 * scale) and x_overlap > -20:
                if best is None or gap < best[0]:
                    best = (gap, a, b)
        if best is None:
            break
        _gap, a, b = best
        a.rects.extend(b.rects)
        a.centres.extend(b.centres or [None] * len(b.rects))
        a.underline = a.underline or b.underline
        lines.remove(b)
    lines.sort(key=lambda line: line.core_center_y)
    for u in underlines:
        # Heading underline sits just below its text line, spanning
        # it. Descenders may cross it, so a small negative gap
        # (underline inside the union rect, below the core band)
        # still counts.
        above = [line for line in lines
                 if -8 <= u.y0 - line.rect.y1 <= 8
                 and u.y0 >= line.core_band[1] - 2
                 and u.x0 <= line.rect.x1 and u.x1 >= line.rect.x0]
        if above:
            max(above, key=lambda line: line.core_band[1]).underline = True
    return lines


# Long-line chunking: TrOCR resizes every crop to 384x384, so a
# full-width notes line (~265 pt wide, ~30 pt tall, aspect ~9:1)
# is squashed ~9x horizontally -- Jan 18 notes came back as dash
# garbage and fragments. Split such lines at word gaps into
# sub-crops of aspect <= ~5:1 and stitch the readings in order.
# Breaks land in whitespace between word clusters, never through
# a word, so no overlap/dedupe stitching is needed.
LONG_LINE_MIN_WIDTH = 190.0   # pt; shorter lines OCR whole
LONG_LINE_MAX_ASPECT = 6.0    # width/height above this chunks
CHUNK_MAX_ASPECT = 5.0        # target aspect per sub-crop


def _word_clusters(rects: list[pymupdf.Rect]) -> list[list[pymupdf.Rect]]:
    """Group stroke rects into words by horizontal gaps.

    Letters inside a word touch/overlap in x (cursive) or sit a
    few pt apart (print); word gaps are wider. Threshold scales
    a little with stroke height but stays well under a word gap.
    """
    ordered = sorted(rects, key=lambda r: (r.x0, r.y0))
    clusters: list[list[pymupdf.Rect]] = []
    max_x1 = None
    for r in ordered:
        gap = r.x0 - max_x1 if max_x1 is not None else 0.0
        if clusters and gap > max(5.0, 0.22 * r.height):
            clusters.append([r])
            max_x1 = r.x1
        elif clusters:
            clusters[-1].append(r)
            max_x1 = max(max_x1, r.x1)
        else:
            clusters.append([r])
            max_x1 = r.x1
    return clusters


def chunk_long_line(
    rects: list[pymupdf.Rect], crop: pymupdf.Rect,
) -> list[tuple[pymupdf.Rect, list[pymupdf.Rect]]]:
    """(crop, rects) chunks for one line; [(crop, rects)] if short.

    Words are packed left to right into chunks no wider than
    CHUNK_MAX_ASPECT * line height (and at least ~90 pt, so a
    single long word is never split). Chunk crop y-bounds are
    the whole line's, so ascenders/descenders stay intact.
    """
    if crop.width <= LONG_LINE_MIN_WIDTH \
            or crop.width <= LONG_LINE_MAX_ASPECT * crop.height:
        return [(crop, rects)]
    target = max(90.0, CHUNK_MAX_ASPECT * crop.height)
    chunks: list[list[pymupdf.Rect]] = []
    current: list[pymupdf.Rect] = []
    current_x0 = None
    for word in _word_clusters(rects):
        wx0 = min(r.x0 for r in word)
        wx1 = max(r.x1 for r in word)
        if current and wx1 - current_x0 > target:
            chunks.append(current)
            current, current_x0 = [], None
        if not current:
            current_x0 = wx0
        current.extend(word)
    if current:
        chunks.append(current)
    if len(chunks) <= 1:
        return [(crop, rects)]
    out = []
    for chunk in chunks:
        x0 = min(r.x0 for r in chunk) - 3
        x1 = max(r.x1 for r in chunk) + 3
        out.append((pymupdf.Rect(x0, crop.y0, x1, crop.y1), chunk))
    return out


def _ocr_line(page, crop, text_rects, ocr_fn):
    """OCR one line, chunking long lines; stitched OcrResult-like.

    Returns (text, confidence, alternatives, tokens, weakest).
    Confidence is the minimum chunk confidence (the line is only
    as trustworthy as its worst chunk); alternatives/tokens come
    from the weakest chunk, labelled by that chunk's reading.
    """
    chunks = chunk_long_line(text_rects, crop)
    if len(chunks) == 1:
        res = ocr_rect_result(page, crop, ocr_fn=ocr_fn, only=text_rects)
        if res is None:
            return None, None, [], [], None
        return res.text, res.confidence, res.alternatives, \
            res.tokens, res.weakest_token
    texts, confs, weakest_res = [], [], None
    for chunk_crop, chunk_rects in chunks:
        res = ocr_rect_result(page, chunk_crop, ocr_fn=ocr_fn,
                              only=chunk_rects)
        if res is None or not res.text:
            continue
        texts.append(res.text.strip())
        if res.confidence is not None:
            confs.append(res.confidence)
            if weakest_res is None \
                    or res.confidence < weakest_res.confidence:
                weakest_res = res
    if not texts:
        return None, None, [], [], None
    return (" ".join(texts), min(confs) if confs else None,
            weakest_res.alternatives if weakest_res else [],
            weakest_res.tokens if weakest_res else [],
            weakest_res.weakest_token if weakest_res else None)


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
    if ocr_excluded(page, rect):
        return []
    if use_markers is None:
        use_markers = markers_enabled()
    ink_pairs = [(r, pts) for r, pts in zip(
        stroke_rects(page), stroke_polylines(page))
        if rect.x0 <= (r.x0 + r.x1) / 2 <= rect.x1
        and rect.y0 <= (r.y0 + r.y1) / 2 <= rect.y1]
    raw = cluster_lines([r for r, _p in ink_pairs],
                        [p for _r, p in ink_pairs])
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
        prepared.append((line, bool(bullets), crop, text_rects))
    if not prepared:
        return []
    # Cluster text starts into indent columns (headings excluded:
    # they sit at the margin but are not outline level 0 evidence).
    columns: list[float] = []
    for start in sorted(starts):
        if not columns or start - columns[-1] > 10:
            columns.append(start)
    out: list[NoteLine] = []
    for (line, has_bullet, crop, text_rects), start in zip(
            prepared, starts, strict=True):
        # only=this line's strokes: tall lines overlap vertically,
        # intersecting-stroke rendering would include fragments of
        # neighbouring lines (and the bullet/underline) in the crop.
        # Long lines chunk at word gaps (384x384 squash, see
        # chunk_long_line) and stitch back in reading order.
        text, conf, alts, toks, weak = _ocr_line(
            page, crop, text_rects, ocr_fn)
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
            out.append(NoteLine(text=text, level=0, kind="heading", confidence=conf, alternatives=alts, tokens=toks, weakest_token=weak))
            continue
        m = _NUMBERED.match(text)
        if m:
            out.append(NoteLine(text=m.group(2), level=level,
                                kind="numbered", number=int(m.group(1)),
                                confidence=conf, alternatives=alts, tokens=toks, weakest_token=weak))
            continue
        m = _BULLET_TEXT.match(text)
        if m:
            out.append(NoteLine(text=m.group(1), level=level, kind="bullet", confidence=conf, alternatives=alts, tokens=toks, weakest_token=weak))
            continue
        out.append(NoteLine(text=text, level=level,
                            kind="bullet" if has_bullet else "text",
                            confidence=conf, alternatives=alts, tokens=toks, weakest_token=weak))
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
    reports: list | None = None,
) -> tuple[str, str]:
    """(markdown, html) for the day page notes section; ("","") if none."""
    if ocr_fn is None and ocr_disabled():
        return "", ""
    rect = notes_rect(page, zones)
    if rect is None:
        return "", ""
    if ocr_excluded(page, rect):
        return "", ""  # OCR+X marker: this block stays un-OCR'd
    try:
        lines = structure_lines(page, rect, ocr_fn=ocr_fn)
    except Exception:  # OCR is best-effort, never crash the poll
        return "", ""
    if not lines:
        return "", ""
    if reports is not None:
        from .ocr import is_low_confidence
        for line in lines:
            if line.confidence is not None or line.weakest_token:
                reports.append({
                    "context": "notes", "text": line.text,
                    "confidence": line.confidence,
                    "alternatives": line.alternatives,
                    "tokens": line.tokens,
                    "weakest_token": line.weakest_token,
                    "low_confidence": is_low_confidence(
                        line.confidence, line.weakest_token)})
    return render_markdown(lines), render_html(lines)


def reflect_markdown(
    page: pymupdf.Page,
    ocr_fn: OcrFn | None = None,
    reports: list | None = None,
) -> tuple[str, str]:
    """(markdown, html) OCR of a reflect page; ("","") if none.

    Reflect ink was previously not OCR'd at all (Jan 18 reflect
    lines simply absent from the email). It is OCR'd as its own
    section, never merged into notes: routing differs (reflect
    never goes to work unless circled-X is on the reflect page
    itself), so the caller/email layer gates it separately.
    Printed section headings are not ink and do not appear; lines
    come back in reading order. OCR+X exclusion applies here too.
    """
    if ocr_fn is None and ocr_disabled():
        return "", ""
    # Whole page below the date header, right of the month tabs.
    rect = pymupdf.Rect(30, 45, page.rect.x1 - 4, page.rect.y1 - 4)
    if ocr_excluded(page, rect):
        return "", ""
    try:
        lines = structure_lines(page, rect, ocr_fn=ocr_fn)
    except Exception:  # OCR is best-effort, never crash the poll
        return "", ""
    if not lines:
        return "", ""
    if reports is not None:
        from .ocr import is_low_confidence
        for line in lines:
            if line.confidence is not None or line.weakest_token:
                reports.append({
                    "context": "reflect", "text": line.text,
                    "confidence": line.confidence,
                    "alternatives": line.alternatives,
                    "tokens": line.tokens,
                    "weakest_token": line.weakest_token,
                    "low_confidence": is_low_confidence(
                        line.confidence, line.weakest_token)})
    return render_markdown(lines), render_html(lines)


def full_page_markdown(
    page: pymupdf.Page,
    ocr_fn: OcrFn | None = None,
    reports: list | None = None,
    context: str = "note",
) -> tuple[str, str]:
    """(markdown, html) OCR of a full indexed/general notes page.

    Same line segmentation + long-line word-gap chunking as the
    day notes section (structure_lines), over the whole page below
    the printed header. OCR+X at the top-left excludes the page.
    Best-effort: ("", "") when OCR is off/unavailable/no ink lines.
    """
    if ocr_fn is None and ocr_disabled():
        return "", ""
    rect = pymupdf.Rect(8, 40, page.rect.x1 - 4, page.rect.y1 - 4)
    if ocr_excluded(page, rect):
        return "", ""
    try:
        lines = structure_lines(page, rect, ocr_fn=ocr_fn)
    except Exception:  # OCR is best-effort, never crash the poll
        return "", ""
    if not lines:
        return "", ""
    if reports is not None:
        from .ocr import is_low_confidence
        for line in lines:
            if line.confidence is not None or line.weakest_token:
                reports.append({
                    "context": context, "text": line.text,
                    "confidence": line.confidence,
                    "alternatives": line.alternatives,
                    "tokens": line.tokens,
                    "weakest_token": line.weakest_token,
                    "low_confidence": is_low_confidence(
                        line.confidence, line.weakest_token)})
    return render_markdown(lines), render_html(lines)

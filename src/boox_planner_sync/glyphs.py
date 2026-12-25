"""Margin-glyph detection on schedule day pages.

Position is time, glyph is action, handwriting is content. The strip left
of the printed time labels is otherwise empty, so a deliberate mark there
is a signal, and telling glyphs apart is pure stroke geometry -- no OCR:

- plus     = one narrow-tall stroke crossing one wide-short stroke
- minus    = one wide-short stroke with no vertical partner
- triangle = point-up triangle: three strokes (two diagonals + base),
  a chevron stroke over a base, or -- when stroke vertices are
  available -- one/two strokes tracing the three corners
- square   = one compact, roughly square stroke (checkbox-style)
- bracket  = tall vertical stroke spanning hours, optional caps:
  block that time as an appointment (start/end snapped to rows);
  several per day are fine, identical spans dedupe to one
- box-around = big rectangle drawn around a whole row (label +
  writing); action unassigned (record-only) until configured
- circle = empty circle, routing glyph (personal only);
  circle-x = circle with X through it, X may exceed the circle
  (work only); no circle = personal. See routing.py / BPS_GLYPH_ROUTES.

Smart Scribe "Shape Perfection" may replace a hand-drawn shape with
one clean closed stroke (or a Stamp with only a rect). Detectors
therefore accept single closed strokes: with vertices, corner/hull
geometry decides square vs triangle vs box; rect-only, a perfected
triangle is indistinguishable from a square and reads as square.

Glyph-to-action mapping is configurable (``BPS_GLYPH_ACTIONS``, e.g.
``plus=ocr-create,minus=attach-existing,triangle=flag-followup``)
because the vocabulary is provisional: swapping symbols later is a
config edit, not a rewrite. Which glyph triggers OCR is separately
configurable (``BPS_GLYPH_OCR``, default ``plus``) and, when set,
overrides the ``ocr-create`` entry of the action mapping. Only the
OCR action is wired up today; minus/triangle actions are recorded
in the manifest/state for a later calendar step.
"""

from __future__ import annotations

import itertools
import math
import os
import re
import statistics
import sys
from dataclasses import dataclass, field, replace

import pymupdf

from .diff import annot_points

GLYPH_KINDS = (
    "plus",
    "minus",
    "triangle",
    "square",
    "bracket",
    "envelope",
    "box-around",
    "checked-task",
    "circle",
    "circle-x",
)

# Unicode transcription icons: every registered glyph except the
# bracket is transcribed into email/ICS/OCR output as a tag carrying
# its icon and zone position (see glyph_tag), so a sighting is
# visible in the delivered text without opening the extract. The
# bracket is deliberately absent: its time slot is already baked
# into the timed ICS it creates, so a tag would only duplicate it.
# "resend" (resend.py, circled asterisk / return arrow) is not a
# GLYPH_KINDS member but transcribes the same way.
GLYPH_ICONS = {
    "plus": "+",
    "minus": "−",
    "triangle": "△",
    "square": "□",
    "envelope": "✉",
    "box-around": "▭",
    "checked-task": "☑",
    "circle": "○",
    "circle-x": "⊗",
    "resend": "↩",
}


@dataclass(frozen=True)
class GlyphDetector:
    """One registered glyph kind: identity, default action, claim order.

    The framework is generic: a glyph is just an identifier drawn in
    the margin. Detectors claim strokes in priority order (lower
    first) so composite glyphs (bracket, envelope, triangle) win over
    the simple strokes they contain (minus, square, plus parts).
    Pipeline logic keys off the mapped *action*, never the kind, so
    any glyph can be remapped or a new kind added without touching
    session/block handling. See GLYPHS.md.
    """

    kind: str
    default_action: str
    priority: int
    description: str = ""


DETECTORS: dict[str, GlyphDetector] = {}


def register_detector(detector: GlyphDetector) -> GlyphDetector:
    DETECTORS[detector.kind] = detector
    return detector


for _d in [
    GlyphDetector("bracket", "block-time", 10, "vertical spanning hours, optional caps"),
    GlyphDetector("box-around", "none", 15, "rectangle around a whole row"),
    GlyphDetector("envelope", "email-draft", 20, "rectangle with descending flap"),
    GlyphDetector("triangle", "flag-followup", 30, "three-stroke triangle"),
    GlyphDetector("plus", "ocr-create", 40, "vertical crossing horizontal"),
    GlyphDetector("minus", "attach-existing", 50, "single horizontal"),
    GlyphDetector("square", "none", 60, "compact square stroke"),
    GlyphDetector("checked-task", "task-done", 5, "hand check over printed checkbox"),
    GlyphDetector("circle-x", "none", 24, "routing: circle with X, work only"),
    GlyphDetector("circle", "none", 25, "routing: empty circle, personal only"),
]:
    register_detector(_d)
DEFAULT_GLYPH_OCR = "plus"

# Bracket endpoints may extrapolate past the printed hour labels at
# quarter-hour precision, but only inside this window: on the
# months-on-side dailycal layout (printed 8:00 AM-8:00 PM, gutter
# left of the labels on the right-hand variant) that is 7:30 AM to
# 10:00 PM. Printed rows outside the window still count; the window
# only bounds the extrapolation, it never shrinks the printed range.
BRACKET_EARLIEST_MINUTES = 7 * 60 + 30
BRACKET_LATEST_MINUTES = 22 * 60

GLYPH_ACTIONS = (
    "ocr-create",
    "attach-existing",
    "flag-followup",
    "task-done",
    "block-time",
    "email-draft",
    "none",
)
DEFAULT_GLYPH_ACTIONS = {k: d.default_action for k, d in DETECTORS.items()}

# "8 AM", "12 PM" (spans may split number and AM/PM; lines are rejoined
# before matching) or 24h "13:00". A bare number never matches, so mini
# calendars and week numbers on the same page are ignored.
_TIME_LABEL = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])?\s*$")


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
    kind: str  # one of GLYPH_KINDS
    row: HourRow | None  # schedule hour row; None for task-zone glyphs
    rects: list[pymupdf.Rect] = field(default_factory=list)
    end_row: HourRow | None = None  # bracket only: snapped end hour
    zone: str = "margin"  # margin | schedule | top-priorities | ...
    item_index: int | None = None  # Top Priorities task slot (1-based)
    # Bullet-journal multi-line item: a glyph drawn tall beside a
    # two-line note spans both lines; its height defines the item
    # extent, so the item covers item_index..item_end_index.
    item_end_index: int | None = None

    @property
    def line_span(self) -> int:
        if self.item_index is None:
            return 1
        return (self.item_end_index or self.item_index) - self.item_index + 1

    @property
    def extent(self) -> pymupdf.Rect | None:
        return _union(self.rects) if self.rects else None

    @property
    def center_y(self) -> float:
        if self.row is not None:
            return self.row.center_y
        return statistics.fmean((r.y0 + r.y1) / 2 for r in self.rects)

    @property
    def center(self) -> tuple[float, float]:
        cx = statistics.fmean((r.x0 + r.x1) / 2 for r in self.rects)
        cy = statistics.fmean((r.y0 + r.y1) / 2 for r in self.rects)
        return cx, cy


def configured_ocr_glyph(env: dict | None = None) -> str:
    """Glyph kind that gates OCR, from ``BPS_GLYPH_OCR`` (default plus)."""
    value = (env if env is not None else os.environ).get("BPS_GLYPH_OCR", DEFAULT_GLYPH_OCR)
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


def parse_glyph_actions(spec: str | dict | None) -> dict[str, str]:
    """Glyph->action mapping from *spec* over the defaults.

    *spec* is ``"plus=ocr-create,minus=attach-existing,..."`` (the
    ``BPS_GLYPH_ACTIONS`` format) or an equivalent dict. Unknown glyph
    or action names warn to stderr and keep that glyph's default, so a
    typo never silently reassigns a symbol.
    """
    actions = dict(DEFAULT_GLYPH_ACTIONS)
    if not spec:
        return actions
    pairs: list[tuple[str, str]] = []
    if isinstance(spec, dict):
        pairs = [(str(k), str(v)) for k, v in spec.items()]
    else:
        for chunk in str(spec).split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            glyph, sep, action = chunk.partition("=")
            if not sep:
                print(
                    f"boox-planner-sync: ignoring BPS_GLYPH_ACTIONS entry "
                    f"{chunk!r}, expected glyph=action",
                    file=sys.stderr,
                )
                continue
            pairs.append((glyph, action))
    for glyph, action in pairs:
        glyph, action = glyph.strip().lower(), action.strip().lower()
        if glyph not in GLYPH_KINDS or action not in GLYPH_ACTIONS:
            print(
                f"boox-planner-sync: ignoring BPS_GLYPH_ACTIONS entry "
                f"{glyph}={action}, expected glyph in {GLYPH_KINDS} and "
                f"action in {GLYPH_ACTIONS}",
                file=sys.stderr,
            )
            continue
        actions[glyph] = action
    return actions


def configured_glyph_actions(env: dict | None = None) -> dict[str, str]:
    """Glyph->action mapping from ``BPS_GLYPH_ACTIONS`` (see defaults)."""
    return parse_glyph_actions((env if env is not None else os.environ).get("BPS_GLYPH_ACTIONS"))


def resolve_glyph_actions(
    actions: dict[str, str] | None = None,
    ocr_glyph: str | None = None,
) -> tuple[dict[str, str], str | None]:
    """Effective (actions, OCR-gating glyph) after precedence rules.

    An explicit *ocr_glyph* (``BPS_GLYPH_OCR`` / caller argument) wins:
    that glyph's action becomes ``ocr-create`` and any other glyph
    mapped to ``ocr-create`` is downgraded to ``none``, so the
    recorded actions always match what OCR actually does. Without an
    explicit OCR glyph, the (first, in GLYPH_KINDS order) glyph mapped
    to ``ocr-create`` gates OCR; if none is mapped, OCR is off and
    the gating glyph is None.
    """
    effective = parse_glyph_actions(actions)
    if ocr_glyph is not None:
        ocr_glyph = ocr_glyph.strip().lower()
        if ocr_glyph not in GLYPH_KINDS:
            print(
                f"boox-planner-sync: unknown OCR glyph {ocr_glyph!r}, "
                f"expected one of {GLYPH_KINDS}; falling back to "
                f"{DEFAULT_GLYPH_OCR!r}",
                file=sys.stderr,
            )
            ocr_glyph = DEFAULT_GLYPH_OCR
        for glyph in effective:
            if glyph == ocr_glyph:
                effective[glyph] = "ocr-create"
            elif effective[glyph] == "ocr-create":
                effective[glyph] = "none"
        return effective, ocr_glyph
    gating = next((g for g in GLYPH_KINDS if effective[g] == "ocr-create"), None)
    for glyph in effective:
        if effective[glyph] == "ocr-create" and glyph != gating:
            effective[glyph] = "none"
    return effective, gating


def glyph_tag(record: dict) -> str | None:
    """Transcription tag for one glyph record, or None for a bracket.

    ``✉ envelope [zone=margin, 1:00 PM]`` -- icon, kind, and zone
    position (zone plus hour row or Top Priorities item, never raw
    coordinates). The bracket gets no tag: the timed ICS already
    carries its slot. Unknown kinds still tag, iconless, so a newly
    registered glyph transcribes before it gets an icon.
    """
    kind = record.get("glyph")
    if not kind or kind == "bracket":
        return None
    icon = GLYPH_ICONS.get(kind)
    where = [f"zone={record.get('zone') or 'margin'}"]
    if record.get("hour"):
        where.append(str(record["hour"]))
    if record.get("item") is not None:
        item = f"item {record['item']}"
        if record.get("item_end") is not None:
            item += f"-{record['item_end']}"
        where.append(item)
    head = f"{icon} {kind}" if icon else str(kind)
    return f"{head} [{', '.join(where)}]"


def glyph_tag_lines(records: list[dict]) -> list[str]:
    """Tag lines for *records*, brackets excluded, order kept, deduped."""
    seen: set[str] = set()
    out = []
    for rec in records:
        tag = glyph_tag(rec)
        if tag is not None and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def glyph_action_records(glyphs: list[Glyph], actions: dict[str, str]) -> list[dict]:
    """Manifest/state records: glyph, 12-hour display hour, action.

    Non-bracket records also carry their transcription ``tag``
    (icon + zone position) for email/ICS/OCR output.
    """
    records = []
    for g in glyphs:
        record = {"glyph": g.kind, "action": actions.get(g.kind, "none"), "zone": g.zone}
        if g.row is not None:
            record["hour"] = g.row.display
        if g.item_index is not None:
            record["item"] = g.item_index
        if g.line_span > 1:
            record["item_end"] = g.item_end_index
            record["line_span"] = g.line_span
        if g.end_row is not None:
            record["end_hour"] = g.end_row.display
        tag = glyph_tag(record)
        if tag is not None:
            record["tag"] = tag
        records.append(record)
    return records


def parse_time_labels(page: pymupdf.Page, fallback: list[HourRow] | None = None) -> list[HourRow]:
    """Hour rows derived from the printed time labels on *page*.

    Handles AM/PM labels whose number and suffix are separate text spans
    and 24h ``HH:MM`` labels. Returns [] when the page has no schedule
    labels (notes/reflect pages), which simply disables glyph handling.

    *fallback* is the planner-wide median row map (see
    :func:`derive_hour_row_map`): rows missing on this page -- a label
    obscured, a variant page without printed numbers -- are filled in
    from it, so ink over the "4" in 4 PM still belongs to the 4 PM
    row. Page rows always win; fallback only fills gaps, and only
    when the page itself carries at least one label or the caller
    explicitly passes a map for a known day page.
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
        return list(fallback) if fallback else []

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
    if fallback:
        have = {(r.hour, r.minute) for r in rows}
        # Align fallback rows to THIS page before filling gaps: some
        # months print the whole schedule shifted (May/August on the
        # months-on-side dailycal sit 2.36 pt higher), and an
        # unshifted median-map row mixed into a shifted page is
        # ~5 minutes off -- enough to break quarter-hour snapping.
        # The page's own labels are the truth; fallback inherits
        # their median offset.
        fallback_by_time = {(r.hour, r.minute): r for r in fallback}
        common = [
            (r, fallback_by_time[(r.hour, r.minute)])
            for r in rows
            if (r.hour, r.minute) in fallback_by_time
        ]
        dx = (
            statistics.median(a.label_rect.x0 - b.label_rect.x0 for a, b in common)
            if common
            else 0.0
        )
        dy = statistics.median(a.center_y - b.center_y for a, b in common) if common else 0.0
        for r in fallback:
            if (r.hour, r.minute) in have:
                continue
            rect = pymupdf.Rect(
                r.label_rect.x0 + dx,
                r.label_rect.y0 + dy,
                r.label_rect.x1 + dx,
                r.label_rect.y1 + dy,
            )
            rows.append(replace(r, label_rect=rect, center_y=r.center_y + dy))
        rows.sort(key=lambda r: r.center_y)
    if len(rows) >= 2:
        spacing = statistics.median(
            b.center_y - a.center_y for a, b in zip(rows, rows[1:], strict=False)
        )
        if spacing > 0:
            for row in rows:
                row.spacing = spacing
    return rows


def derive_hour_row_map(doc: pymupdf.Document, day_pages: list[int]) -> list[dict]:
    """Exact hour-row geometry sampled over ALL day pages.

    Per printed time, the median label rect / centre across every day
    page carrying it (365 samples in a year planner), so one page's
    ink, a misprint, or a missing label cannot shift the map. The
    result is JSON-ready and cached in the planner profile; feed it
    back through :func:`hour_rows_from_map` as the parse fallback.
    """
    samples: dict[tuple[int, int], list[HourRow]] = {}
    for page_no in day_pages:
        if 0 <= page_no < doc.page_count:
            for row in parse_time_labels(doc[page_no]):
                samples.setdefault((row.hour, row.minute), []).append(row)
    out = []
    for (hour, minute), rows in sorted(samples.items()):
        out.append(
            {
                "hour": hour,
                "minute": minute,
                "center_y": round(statistics.median(r.center_y for r in rows), 2),
                "label_rect": [
                    round(statistics.median(getattr(r.label_rect, a) for r in rows), 2)
                    for a in ("x0", "y0", "x1", "y1")
                ],
                "samples": len(rows),
            }
        )
    out.sort(key=lambda r: r["center_y"])
    if len(out) >= 2:
        spacing = round(
            statistics.median(
                b["center_y"] - a["center_y"] for a, b in zip(out, out[1:], strict=False)
            ),
            2,
        )
        for row in out:
            row["spacing"] = spacing
    return out


def hour_rows_from_map(row_map: list[dict] | None) -> list[HourRow]:
    """Rebuild HourRows from a cached :func:`derive_hour_row_map`."""
    rows = []
    for entry in row_map or []:
        try:
            rect = pymupdf.Rect(*entry["label_rect"])
            rows.append(
                HourRow(
                    hour=int(entry["hour"]),
                    minute=int(entry["minute"]),
                    label_rect=rect,
                    center_y=float(entry["center_y"]),
                    spacing=float(entry.get("spacing") or 28.0),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(rows, key=lambda r: r.center_y)


def bracket_increment_minutes(env=None) -> int:
    """Configured bracket rounding increment (default 30 minutes).

    Sean, 2026-12-24: bracket appointments stay on half-hour
    increments -- a quarter hour is too easy to create by accident.
    This rounds the *measured* endpoint time to a clean increment;
    it is NOT snapping the bracket to printed grid lines (endpoint
    measurement accuracy stays geometric, per his earlier ruling).
    """
    env = os.environ if env is None else env
    try:
        value = int(env.get("BPS_BRACKET_INCREMENT_MINUTES") or 30)
    except (TypeError, ValueError):
        return 30
    return value if value in (5, 10, 15, 30, 60) else 30


def round_to_increment(total_minutes: float, increment: int = 30) -> int:
    """Nearest *increment* minutes; exact ties round up.

    Caps enclose a row rather than marking an exact minute, so an
    endpoint within 14 minutes of an hour still means that hour
    when the increment is 30 (the historical deadband); the result
    is then rounded to the increment, so no :15/:45 survives at
    the default setting.
    """
    if increment == 30:
        hour = round(total_minutes / 60) * 60
        if abs(total_minutes - hour) <= 14:
            total_minutes = hour
    return int(math.floor(total_minutes / increment + 0.5) * increment)


def snap_to_quarter_hour(total_minutes: float) -> int:
    """Legacy quarter-hour rounding (routing-glyph centres only).

    Bracket endpoints use :func:`round_to_increment` instead.
    """
    hour = round(total_minutes / 60) * 60
    if abs(total_minutes - hour) <= 14:
        return int(hour)
    return int(round(total_minutes / 15) * 15)


def _bracket_window(rows: list[HourRow]) -> tuple[int, int]:
    """Earliest/latest bracket endpoint, minutes since midnight.

    Extrapolation past the printed labels is bounded by
    BRACKET_EARLIEST/LATEST_MINUTES (7:30 AM-10:00 PM on the
    8 AM-8 PM dailycal); printed rows beyond that still count.
    """
    printed = [r.hour * 60 + r.minute for r in rows]
    return min(min(printed), BRACKET_EARLIEST_MINUTES), max(max(printed), BRACKET_LATEST_MINUTES)


def _row_at_minutes(anchor: HourRow, minutes: int, spacing: float) -> HourRow:
    """Synthetic row for *minutes*, extrapolated from *anchor*."""
    center_y = anchor.center_y + (minutes - (anchor.hour * 60 + anchor.minute)) * spacing / 60.0
    return replace(
        anchor,
        hour=minutes // 60,
        minute=minutes % 60,
        center_y=center_y,
        label_rect=pymupdf.Rect(
            anchor.label_rect.x0,
            center_y - anchor.label_rect.height / 2,
            anchor.label_rect.x1,
            center_y + anchor.label_rect.height / 2,
        ),
    )


def _snap_bracket_endpoint(y: float, rows: list[HourRow]) -> HourRow | None:
    """Increment-rounded row for a bracket's endpoint at height *y*.

    Time is interpolated linearly between row centres (extrapolated
    past the ends at the row spacing, inside the bracket window),
    then rounded to the configured increment (default 30 min).
    The returned row's centre is the rounded
    time's height, so masking and OCR row selection stay consistent
    with the event times. Per-page rows carry any month shift
    (May/August print 2.36 pt higher), so extrapolation from them
    inherits the shift; a median-map fallback is aligned to the
    page in parse_time_labels before it reaches here.
    """
    if not rows:
        return None
    spacing = statistics.median(r.spacing for r in rows)
    if not spacing:
        return None
    minutes_per_pt = 60.0 / spacing
    anchor = min(rows, key=lambda r: abs(r.center_y - y))
    if abs(y - anchor.center_y) <= 4:
        return anchor  # cap drawn at the row centre: that hour, exact
    # Caps sit above the row centre they enclose (~0.35 spacing on
    # the real device), so correct for that before reading a minute.
    raw = anchor.hour * 60 + anchor.minute + (y + 0.35 * spacing - anchor.center_y) * minutes_per_pt
    increment = bracket_increment_minutes()
    snapped = round_to_increment(raw, increment)
    # Clear signal only: measured endpoint near a quarter hour
    # (deliberate placement, then rounded to the increment) or
    # near the increment itself. Ambiguous endpoints reject, and
    # the caller falls back to nearest-row snapping.
    quarter = round(raw / 15) * 15
    if abs(raw - quarter) > 5 and abs(raw - snapped) > 5:
        return None
    earliest, latest = _bracket_window(rows)
    # Raw endpoint must be inside the window: rounding must not
    # pull an out-of-window endpoint (7:15 AM) into it.
    if not earliest - 5 <= raw <= latest + 5:
        return None
    if not earliest <= snapped <= latest:
        return None  # outside the extrapolation window: not a bracket
    return _row_at_minutes(anchor, snapped, spacing)


def _extrapolated_row(y: float, rows: list[HourRow]) -> HourRow | None:
    """Quarter-hour row for a glyph CENTRE at height *y*.

    For routing glyphs beside an extrapolated bracket (a circled-X
    at 9:30 PM next to an 8-10 PM bracket): no cap offset, the
    centre is the time. Inside the bracket window only.
    """
    if not rows:
        return None
    spacing = statistics.median(r.spacing for r in rows)
    if not spacing:
        return None
    anchor = min(rows, key=lambda r: abs(r.center_y - y))
    raw = anchor.hour * 60 + anchor.minute + (y - anchor.center_y) * 60.0 / spacing
    snapped = snap_to_quarter_hour(raw)
    earliest, latest = _bracket_window(rows)
    if not earliest <= snapped <= latest:
        return None
    return _row_at_minutes(anchor, snapped, spacing)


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


# -- triangle -------------------------------------------------------------
# Point-up only: an apex at top-center over a base. That one fixed
# orientation is what keeps the test strict enough to never fire on a
# plus (no ink at the bottom corners), a minus (no apex) or a square
# (ink at the top corners, hull fills its bounding box).

Point = tuple[float, float]


def _union(rects: list[pymupdf.Rect]) -> pymupdf.Rect:
    union = pymupdf.Rect(rects[0])
    for rect in rects[1:]:
        union |= rect
    return union


def _triangle_bounds(union: pymupdf.Rect, max_height: float = 28) -> bool:
    return (
        10 <= union.width <= 32
        and 9 <= union.height <= max_height
        and 0.4 <= union.width / union.height <= 2.0
    )


def _is_diagonal(rect: pymupdf.Rect) -> bool:
    w, h = rect.width, rect.height
    return 4 <= w <= 22 and 7 <= h <= 26 and 0.3 <= w / h <= 2.2 and not _is_horizontal(rect)


def _triangle_rect_score(rects: list[pymupdf.Rect], max_height: float = 28) -> float | None:
    """Score a 2-3 stroke cluster as a triangle from rects alone.

    This is the BOOX path: ink there is Stamp annotations with tight
    rects and no vertices, so a triangle arrives as separate strokes.
    Three strokes: a wide-short base in the lower part plus two
    diagonal strokes whose top-inner corners meet at the apex and
    whose bottoms reach the base ends. Two strokes: a wide chevron
    (``^``, wider than tall -- a square over a minus does not qualify)
    over a base of similar width. One rect alone is indistinguishable
    from a square, so it never qualifies here. Higher is better.
    """
    union = _union(rects)
    if not _triangle_bounds(union, max_height):
        return None
    cx = (union.x0 + union.x1) / 2
    bases = [
        r
        for r in rects
        if _is_horizontal(r)
        and r.width >= 0.55 * union.width
        and (r.y0 + r.y1) / 2 >= union.y0 + 0.65 * union.height
    ]
    if len(bases) != 1:
        return None
    base = bases[0]
    others = [r for r in rects if r is not base]
    if len(rects) == 3:
        if not all(_is_diagonal(r) for r in others):
            return None
        left, right = sorted(others, key=lambda r: (r.x0 + r.x1) / 2)
        if (left.x0 + left.x1) / 2 >= cx - 2 or (right.x0 + right.x1) / 2 <= cx + 2:
            return None
        if left.y0 > union.y0 + 6 or right.y0 > union.y0 + 6:
            return None  # diagonals must reach the apex height
        if left.y1 < base.y0 - 6 or right.y1 < base.y0 - 6:
            return None  # ... and down to the base (closed-ish)
        if abs(left.x1 - cx) > 8 or abs(right.x0 - cx) > 8:
            return None  # top-inner corners meet near the apex
        if left.x0 > union.x0 + 6 or right.x1 < union.x1 - 6:
            return None  # bottoms reach the base ends
        apex_gap = abs(left.x1 - right.x0)
        return 10.0 - apex_gap
    if len(rects) == 2:
        (upper,) = others
        if not (upper.width >= 11 and 7 <= upper.height <= 18):
            return None
        if not 1.2 <= upper.width / upper.height <= 2.4:
            return None  # chevron is wider than tall; a square is not
        if upper.y0 > union.y0 + 3 or upper.y1 < base.y0 - 4 or upper.y1 > base.y1 + 3:
            return None
        if abs((upper.x0 + upper.x1) / 2 - (base.x0 + base.x1) / 2) > 4:
            return None
        if abs(upper.width - base.width) > 6:
            return None
        return 5.0 - abs(upper.width - base.width)
    return None


def _hull_area(points: list[Point]) -> float:
    """Convex-hull area (monotone chain); 0 for <3 distinct points."""
    pts = sorted(set(points))
    if len(pts) < 3:
        return 0.0

    def cross(o: Point, a: Point, b: Point) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[Point] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[Point] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    return (
        abs(
            sum(
                hull[i][0] * hull[(i + 1) % len(hull)][1]
                - hull[(i + 1) % len(hull)][0] * hull[i][1]
                for i in range(len(hull))
            )
        )
        / 2
    )


def _triangle_points_score(
    points: list[Point], union: pymupdf.Rect, max_height: float = 28
) -> float | None:
    """Score a 1-3 stroke cluster as a triangle from stroke vertices.

    Ink must reach all three triangle corners (apex top-center, both
    bottom corners), must stay away from both top corners (a square
    outline fails here), and the convex hull must fill roughly half
    the bounding box (a triangle), not nearly all of it (a square).
    """
    if len(points) < 3 or not _triangle_bounds(union, max_height):
        return None
    cx = (union.x0 + union.x1) / 2
    tol = max(4.0, 0.28 * min(union.width, union.height))
    for corner in [(cx, union.y0), (union.x0, union.y1), (union.x1, union.y1)]:
        if min(math.dist(p, corner) for p in points) > tol:
            return None
    for corner in [(union.x0, union.y0), (union.x1, union.y0)]:
        if min(math.dist(p, corner) for p in points) <= 4.5:
            return None
    ratio = _hull_area(points) / (union.width * union.height)
    if not 0.32 <= ratio <= 0.68:
        return None
    return 10.0 - 10.0 * abs(ratio - 0.5)


def _find_triangles(
    margin: list[int],
    rects: list[pymupdf.Rect],
    strokes: list[list[Point] | None] | None,
    max_height: float = 28,
) -> list[tuple[int, ...]]:
    """Non-overlapping margin-stroke clusters forming a triangle.

    Clusters of 1-3 strokes are tried largest-first so a 3-stroke
    triangle is not split into a 2-stroke subset plus a stray minus.
    When every stroke in a cluster carries vertices, the vertex test
    decides alone (no rect fallback: a square drawn in 3 strokes has
    vertices and must not pass on rects); rects decide only when
    vertex data is absent, as with BOOX Stamp ink.
    """
    # Degenerate rects count: a straight ink stroke has zero width or
    # height in its vertex bounds (a triangle base drawn dead level).
    eligible = [
        i
        for i in margin
        if rects[i].width <= 32
        and rects[i].height <= max_height
        and max(rects[i].width, rects[i].height) >= 7
    ]
    candidates: list[tuple[int, float, tuple[int, ...]]] = []
    for size in (3, 2, 1):
        for combo in itertools.combinations(eligible, size):
            centers = [
                ((rects[i].x0 + rects[i].x1) / 2, (rects[i].y0 + rects[i].y1) / 2) for i in combo
            ]
            if max(c[0] for c in centers) - min(c[0] for c in centers) > 32:
                continue
            if max(c[1] for c in centers) - min(c[1] for c in centers) > max_height + 2:
                continue
            cluster = [rects[i] for i in combo]
            points: list[Point] | None = None
            if strokes is not None and all(strokes[i] for i in combo):
                points = [p for i in combo for p in strokes[i] or []]
            if points is not None:
                score = _triangle_points_score(points, _union(cluster), max_height)
            elif size >= 2:
                score = _triangle_rect_score(cluster, max_height)
            else:
                score = None
            if score is not None:
                candidates.append((size, score, combo))
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    used: set[int] = set()
    triangles: list[tuple[int, ...]] = []
    for _size, _score, combo in candidates:
        if used.isdisjoint(combo):
            used.update(combo)
            triangles.append(combo)
    return triangles


@dataclass
class _BracketCandidate:
    index: int  # first position in the rects list
    rect: pymupdf.Rect  # union of the bracket stroke(s)
    start: HourRow
    end: HourRow
    indices: tuple[int, ...] = ()  # all strokes forming it (merged segments)

    def __post_init__(self) -> None:
        if not self.indices:
            self.indices = (self.index,)

    @property
    def span(self) -> tuple[int, int, int, int]:
        return (self.start.hour, self.start.minute, self.end.hour, self.end.minute)

    @property
    def sort_key(self) -> tuple:
        # Span first, then leftmost vertical: keeper choice and glyph
        # order never depend on annotation order in the file.
        return (
            self.start.center_y,
            self.end.center_y,
            (self.rect.x0 + self.rect.x1) / 2,
            self.rect.y0,
            self.rect.x0,
            self.index,
        )


def _bracket_shape_points(points: list[Point], r: pymupdf.Rect) -> bool:
    """Vertices trace a ``[``: full-height left edge, caps top/bottom
    reaching right, and no right edge through the middle (that would
    be a box/square). This is how a bracket is actually drawn on the
    device -- one stroke, so its rect is wide, not a thin vertical."""
    if len(points) < 4 or r.width < 8:
        return False
    left = [p for p in points if p[0] <= r.x0 + max(5.0, 0.3 * r.width)]
    if not left or max(p[1] for p in left) - min(p[1] for p in left) < 0.7 * r.height:
        return False
    cap_reach = r.x0 + 0.55 * r.width
    top = any(p[1] <= r.y0 + 7 and p[0] >= cap_reach for p in points)
    bottom = any(p[1] >= r.y1 - 7 and p[0] >= cap_reach for p in points)
    if not (top and bottom):
        return False
    left_mid = any(
        p[0] <= r.x0 + max(5.0, 0.3 * r.width)
        and r.y0 + 0.3 * r.height <= p[1] <= r.y1 - 0.3 * r.height
        for p in points
    )
    if not left_mid:
        return False
    mid_right = [
        p
        for p in points
        if p[0] >= r.x1 - 6 and r.y0 + 0.3 * r.height <= p[1] <= r.y1 - 0.3 * r.height
    ]
    return len(mid_right) <= max(2, 0.05 * len(points))


def _find_brackets(
    margin: list[int],
    rects: list[pymupdf.Rect],
    rows: list[HourRow],
    spacing: float,
    cap_pool: list[int] | None = None,
    strokes: list[list[Point] | None] | None = None,
    margin_x: float | None = None,
) -> tuple[list[Glyph], set[int]]:
    """Bracket glyphs from tall margin verticals, plus consumed strokes.

    Multiple brackets per day are independent glyphs. Overlapping or
    nested brackets with distinct spans are all recorded, never
    merged: each is a deliberate block, and merging would silently
    drop one. Brackets snapping to the identical start/end rows are
    deduped to one (a double-drawn or retraced vertical is one
    appointment, and downstream it would collide on the same event
    identity anyway); the leftmost vertical is kept. Deduped
    verticals and their caps are still consumed, so a retrace never
    leaks stray minus glyphs.

    A horizontal stroke is a cap when it sits at a bracket's top or
    bottom height and horizontally touches (or nearly touches) that
    bracket's vertical; a minus further away in x stays a minus.
    Each cap is assigned to exactly one bracket -- the nearest end,
    then the vertical nearest a cap endpoint, which is how a cap is
    drawn -- considering deduped candidates too, with the cap
    landing on the kept bracket of that span. Caps are optional and
    unlimited per end, so shared or double-drawn caps cannot split
    or duplicate a bracket.
    """

    # Tall verticals (>= 1.5 row spacings, i.e. 2+ hours) are brackets
    # on their own. A single-hour bracket spans only ~1 spacing, the
    # size of a tall plus vertical, so it additionally requires
    # horizontal caps at BOTH ends touching the vertical -- that is
    # what the eye uses to tell a bracket from a stray mark.
    if cap_pool is None:
        cap_pool = margin

    def _cap_indices(v: pymupdf.Rect, y: float) -> set[int]:
        # Caps often extend right over the time label, outside the
        # margin strip, so search the wider pool, not just margin.
        found = set()
        for j in cap_pool:
            cap = rects[j]
            if not _is_horizontal(cap):
                continue
            gap = max(v.x0 - cap.x1, cap.x0 - v.x1, 0.0)
            if gap <= 8 and abs((cap.y0 + cap.y1) / 2 - y) <= 8:
                found.add(j)
        return found

    def _has_both_caps(v: pymupdf.Rect) -> bool:
        # Distinct strokes: a plus's single horizontal bar sits near
        # both ends of its short vertical and must not count as two
        # bracket caps.
        top = _cap_indices(v, v.y0)
        bottom = _cap_indices(v, v.y1)
        return any(t != b for t in top for b in bottom)

    candidates: list[_BracketCandidate] = []
    rejected: set[int] = set()  # bracket-shaped, endpoint invalid: consume, emit nothing

    def _add(indices: tuple[int, ...], r: pymupdf.Rect, caps_built_in: bool = False) -> None:
        # Small single-hour bracket drawn tight (real device: ~0.6
        # spacing tall, caps close together) still counts when the
        # caps are proven -- built into the one-stroke "[" shape, or
        # separate cap strokes at BOTH ends. Without caps proof the
        # old 0.8-spacing floor stands (stray verticals / plus arms).
        has_caps = caps_built_in or _has_both_caps(r)
        # Sub-0.8 only for the shape-proven one-stroke "[": a square
        # frame's left vertical + top/bottom bars would otherwise
        # read as a small bracket.
        if r.height < (0.45 if caps_built_in else 0.8) * spacing:
            return
        if r.height < 1.5 * spacing and not has_caps:
            return
        start = _nearest_row(rows, r.y0)
        end = _nearest_row(rows, r.y1)
        # Increment-rounded endpoints decide whenever row snapping
        # cannot: a long bracket (endpoints are deliberate; measured
        # 4:30-5:45 rounds to 4:30-6:00 at the default 30 minutes),
        # an endpoint extrapolated past the printed labels (7:30 AM
        # start / 9:15-10:00 PM end on the 8 AM-8 PM dailycal, where
        # _nearest_row's 0.75-spacing gate used to drop the whole
        # bracket), or a tight span row-snapping collapses. Tight
        # in-range brackets keep row snapping -- their caps enclose
        # the row and carry no minute information.
        # Tight in-range brackets keep row snapping (caps enclose
        # the row); increment rounding is for long/extrapolated.
        if r.height >= 1.2 * spacing or start is None or end is None:
            q_start = _snap_bracket_endpoint(r.y0, rows)
            q_end = _snap_bracket_endpoint(r.y1, rows)
            if (
                q_start is not None
                and q_end is not None
                and (q_end.hour, q_end.minute) > (q_start.hour, q_start.minute)
            ):
                start, end = q_start, q_end

        def _reject() -> None:
            # Bracket-shaped but unusable (endpoint outside the
            # window): consume spine + caps so a cap never leaks
            # out as a spurious minus glyph.
            if has_caps or r.height >= 1.5 * spacing:
                rejected.update(indices)
                rejected.update(_cap_indices(r, r.y0))
                rejected.update(_cap_indices(r, r.y1))

        if start is None or end is None:
            _reject()
            return  # endpoint outside the bracket window
        if end.center_y <= start.center_y:
            # Tight bracket: bottom cap still above the next row's
            # centre, so nearest-row snapping collapses the span.
            # A proven bracket spans at least to the next hour row.
            following = [row for row in rows if row.center_y > start.center_y]
            if not following:
                _reject()
                return
            end = following[0]
        candidates.append(
            _BracketCandidate(index=indices[0], rect=r, start=start, end=end, indices=indices)
        )

    for i in margin:
        r = rects[i]
        if _is_vertical(r):
            _add((i,), r)
        elif 8 <= r.width <= 48 and r.height >= 0.45 * spacing:
            # One-stroke ``[``: wide rect, caps are part of the stroke.
            # With vertices the shape test decides; rect-only it must
            # start in the margin and reach over the label (a margin
            # square does neither at this height).
            points = strokes[i] if strokes else None
            if points:
                if _bracket_shape_points(points, r):
                    _add((i,), r, caps_built_in=True)
            elif (
                margin_x is not None
                and r.x0 <= margin_x
                and r.x1 >= margin_x + 6
                and r.height >= 0.95 * spacing
            ):
                _add((i,), r, caps_built_in=True)

    # Vertical drawn in segments (pen lifts): collinear thin verticals
    # at the same x with small gaps merge into one bracket spine.
    segments = [i for i in margin if _is_vertical(rects[i]) and rects[i].height >= 6]
    for size in (3, 2):
        for combo in itertools.combinations(segments, size):
            cluster = sorted((rects[i] for i in combo), key=lambda r: r.y0)
            centers = [(r.x0 + r.x1) / 2 for r in cluster]
            if max(centers) - min(centers) > 6:
                continue
            if any(not -4 <= b.y0 - a.y1 <= 12 for a, b in zip(cluster, cluster[1:], strict=False)):
                continue
            union = _union(cluster)
            if union.height < 0.8 * spacing:
                continue
            _add(tuple(combo), union)
    if not candidates:
        return [], rejected
    candidates.sort(key=lambda c: c.sort_key)

    keeper_by_span: dict[tuple[int, int, int, int], _BracketCandidate] = {}
    for candidate in candidates:
        keeper_by_span.setdefault(candidate.span, candidate)
    keepers = sorted(keeper_by_span.values(), key=lambda c: c.sort_key)
    caps_by_keeper: dict[int, list[pymupdf.Rect]] = {c.index: [] for c in keepers}
    used = {i for c in candidates for i in c.indices} | rejected

    for j in cap_pool:
        if j in used or not _is_horizontal(rects[j]):
            continue
        cap = rects[j]
        cap_cy = (cap.y0 + cap.y1) / 2
        best: tuple[tuple, _BracketCandidate] | None = None
        for candidate in candidates:
            v = candidate.rect
            gap = max(v.x0 - cap.x1, cap.x0 - v.x1, 0.0)
            if gap > 8:
                continue  # not touching this vertical: not its cap
            dy = min(abs(cap_cy - v.y0), abs(cap_cy - v.y1))
            if dy > 8:
                continue
            vx = (v.x0 + v.x1) / 2
            endpoint = min(abs(cap.x0 - vx), abs(cap.x1 - vx))
            score = (dy, endpoint, gap, candidate.sort_key)
            if best is None or score < best[0]:
                best = (score, candidate)
        if best is not None:
            used.add(j)
            keeper = keeper_by_span[best[1].span]
            caps_by_keeper[keeper.index].append(cap)

    glyphs = []
    for keeper in keepers:
        caps = sorted(
            caps_by_keeper[keeper.index],
            key=lambda c: ((c.y0 + c.y1) / 2, c.x0, c.x1, c.y0),
        )
        glyphs.append(
            Glyph(
                kind="bracket",
                row=keeper.start,
                rects=[rects[i] for i in keeper.indices] + caps,
                end_row=keeper.end,
            )
        )
    return glyphs, used


def _perimeter_points(points: list[Point], union: pymupdf.Rect) -> bool:
    """Vertices trace a rectangle: ink near all four corners, hull fills box."""
    if len(points) < 4:
        return False
    tol = max(6.0, 0.18 * min(union.width, union.height))
    for corner in [
        (union.x0, union.y0),
        (union.x1, union.y0),
        (union.x0, union.y1),
        (union.x1, union.y1),
    ]:
        if min(math.dist(p, corner) for p in points) > tol:
            return False
    return _hull_area(points) / (union.width * union.height) >= 0.72


def _find_boxes(rects, rows, strokes):
    """Box-around glyphs: rectangle enclosing label + writing of a row.

    Single closed stroke (hand-drawn or Shape-Perfected) or a frame
    of top/bottom horizontals plus side verticals. Must start at or
    left of the label column and extend well into the writing area,
    so margin squares/envelopes and long underlines never qualify.
    """
    margin_x = min(r.label_rect.x0 for r in rows)
    label_x1 = max(r.label_rect.x1 for r in rows)
    spacing = statistics.median(r.spacing for r in rows)

    def bounds_ok(u):
        return (
            u.width >= 70
            and 0.55 * spacing <= u.height <= 1.8 * spacing
            and u.x0 <= margin_x + 10
            and u.x1 >= label_x1 + 40
        )

    def row_for(u):
        cy = (u.y0 + u.y1) / 2
        row = _nearest_row(rows, cy)
        return row if row is not None and u.y0 - 4 <= row.center_y <= u.y1 + 4 else None

    candidates = []  # (size, union area, combo)
    for i, r in enumerate(rects):
        if bounds_ok(r):
            pts = strokes[i] if strokes else None
            if pts and not _perimeter_points(pts, r):
                continue
            candidates.append((1, r.width * r.height, (i,)))
    # Frame clusters: long top/bottom + at least left vertical.
    parts = [
        i
        for i, r in enumerate(rects)
        if (_is_horizontal(r) and r.width >= 60) or (_is_vertical(r) and r.height >= 0.5 * spacing)
    ]
    for size in (4, 3, 2):
        for combo in itertools.combinations(parts, size):
            cluster = [rects[i] for i in combo]
            u = _union(cluster)
            if not bounds_ok(u):
                continue
            tops = [r for r in cluster if _is_horizontal(r) and abs((r.y0 + r.y1) / 2 - u.y0) <= 8]
            bots = [r for r in cluster if _is_horizontal(r) and abs((r.y0 + r.y1) / 2 - u.y1) <= 8]
            lefts = [r for r in cluster if _is_vertical(r) and abs((r.x0 + r.x1) / 2 - u.x0) <= 8]
            if tops and bots and lefts:
                candidates.append((size, u.width * u.height, combo))
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    glyphs, used = [], set()
    for _size, _area, combo in candidates:
        if not used.isdisjoint(combo):
            continue
        cluster = [rects[i] for i in combo]
        row = row_for(_union(cluster))
        if row is None:
            continue
        used.update(combo)
        glyphs.append(Glyph(kind="box-around", row=row, rects=cluster))
    return glyphs, used


def _find_squares(margin, rects, strokes):
    """Margin squares: single stroke, perfected closed stroke, or frame.

    Multi-stroke frames (top/bottom/left/right) claim before their
    parts can read as minus/plus. Vertex clusters must trace the
    perimeter, so a triangle's vertices never become a square.
    """
    candidates = []
    for size in (4, 3, 2, 1):
        for combo in itertools.combinations(margin, size):
            cluster = [rects[i] for i in combo]
            u = _union(cluster)
            if not _is_square(u):
                continue
            if size == 1:
                pts = strokes[combo[0]] if strokes else None
                if pts and not _perimeter_points(pts, u):
                    continue
            else:
                pts = [p for i in combo for p in (strokes[i] or [])] if strokes else []
                if pts and all(strokes[i] for i in combo):
                    if not _perimeter_points(pts, u):
                        continue
                else:
                    tops = [
                        r
                        for r in cluster
                        if _is_horizontal(r) and abs((r.y0 + r.y1) / 2 - u.y0) <= 6
                    ]
                    bots = [
                        r
                        for r in cluster
                        if _is_horizontal(r) and abs((r.y0 + r.y1) / 2 - u.y1) <= 6
                    ]
                    sides = [r for r in cluster if _is_vertical(r)]
                    lefts = [r for r in sides if abs((r.x0 + r.x1) / 2 - u.x0) <= 6]
                    rights = [r for r in sides if abs((r.x0 + r.x1) / 2 - u.x1) <= 6]
                    if not (tops and bots and lefts and rights):
                        continue
            candidates.append((size, combo))
    candidates.sort(key=lambda c: c[0], reverse=True)
    squares, used = [], set()
    for _size, combo in candidates:
        if used.isdisjoint(combo):
            used.update(combo)
            squares.append(combo)
    return squares, used


def _is_circle_points(points, u) -> bool:
    """Round loop stroke, tolerant of how it is actually drawn.

    Real circled-X loops are slanted ellipses with a tail crossing
    near the top, sometimes clipped by the left page edge, sometimes
    taller than wide. So instead of demanding a neat closed circle
    with no corner ink, test the radial profile: most vertices sit
    on an ellipse band around the centre and cover all directions.
    A square outline puts its corners well outside the band, a
    triangle's edges cut inside it, a bracket covers only the left /
    top / bottom directions, and handwriting rarely covers every
    direction at a consistent radius. A tail or an attached X
    diagonal is allowed: it is a minority of the vertices.
    """
    if len(points) < 8 or not (7 <= u.width <= 42 and 9 <= u.height <= 46):
        return False
    if not 0.42 <= u.width / u.height <= 2.2:
        return False
    cx, cy = (u.x0 + u.x1) / 2, (u.y0 + u.y1) / 2
    rx, ry = max(u.width / 2, 1.0), max(u.height / 2, 1.0)
    clipped = u.x0 <= 2.0  # loop running off the left page edge
    in_band = 0
    bins: set[int] = set()
    for x, y in points:
        r = math.hypot((x - cx) / rx, (y - cy) / ry)
        if 0.62 <= r <= 1.14:
            in_band += 1
        if r >= 0.45:
            bins.add(int((math.atan2(y - cy, x - cx) + math.pi) / (math.pi / 6)) % 12)
    # Clipped loops lose their left arc (and the centre shifts right),
    # so both the band share and the angular coverage drop.
    if in_band / len(points) < (0.52 if clipped else 0.60):
        return False
    # An open loop (pen lifted before closing, ~60 degree gap)
    # still covers 8 of 12 direction bins; a bracket covers fewer.
    if len(bins) < 8:
        return False
    # Ink must reach near the top and bottom (a wide flat squiggle
    # with good angular coverage is still not a loop).
    tol = 0.28 * u.height
    return min(p[1] for p in points) <= u.y0 + tol and max(p[1] for p in points) >= u.y1 - tol


def _diagonal_segments(points) -> list[tuple[Point, Point]]:
    """Straight diagonal runs inside one stroke polyline.

    Splits at sharp direction changes, so an X drawn in one stroke
    (down, turn, up) or a diagonal attached to the circle loop
    yields its diagonal runs; a plain diagonal yields itself.
    """
    if not points or len(points) < 2:
        return []
    # Resample-ish simplification: drop points closer than 2pt to the
    # last kept point so vertex noise does not fake direction changes.
    kept = [points[0]]
    for pt in points[1:]:
        if math.dist(pt, kept[-1]) >= 2.0:
            kept.append(pt)
    if kept[-1] != points[-1]:
        kept.append(points[-1])
    runs: list[tuple[Point, Point]] = []
    start = 0
    for i in range(1, len(kept) - 1):
        ax, ay = kept[i][0] - kept[start][0], kept[i][1] - kept[start][1]
        bx, by = kept[i + 1][0] - kept[i][0], kept[i + 1][1] - kept[i][1]
        la, lb = math.hypot(ax, ay), math.hypot(bx, by)
        if la < 4 or lb < 4:
            continue
        cosang = (ax * bx + ay * by) / (la * lb)
        if cosang < 0.55:  # >~57 degrees: a real turn
            runs.append((kept[start], kept[i]))
            start = i
    runs.append((kept[start], kept[-1]))
    return [(a, b) for a, b in runs if abs(b[0] - a[0]) >= 7 and abs(b[1] - a[1]) >= 7]


def _segment_crossing(a, b):
    """Intersection point of segments a and b, or None."""
    (x1, y1), (x2, y2) = a
    (x3, y3), (x4, y4) = b
    den = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
    if abs(den) < 1e-9:
        return None
    t = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / den
    s = ((x3 - x1) * (y2 - y1) - (y3 - y1) * (x2 - x1)) / den
    if -0.15 <= t <= 1.15 and -0.15 <= s <= 1.15:
        return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))
    return None


def _find_routing_glyphs(margin, rects, strokes, margin_x=None):
    """Circle / circle-x. Vertex shapes only: rect-only ink cannot
    tell a circle from a square, so it never guesses.

    The X is two diagonal runs crossing near the circle centre; it
    may exceed the circle (overshoot, clipped by the page edge) and
    may share a stroke with the loop or with the other diagonal.
    Diagonal runs must be long, pass near the centre, and cross
    each other there -- a plus (axis-aligned), a square/triangle
    edge, a bracket cap, or a handwriting stroke does not.

    *margin_x*: when given, a loop centred right of the margin strip
    (overlapping the label/writing edge) only counts as circle-x --
    an empty loop there is a handwritten letter, never routing.
    """
    found, used = [], set()
    if not strokes:
        return found, used
    # Loop candidates: single strokes, plus two-stroke loops (pen
    # lifted mid-loop: two arcs whose union is the circle).
    candidates: list[tuple[tuple[int, ...], object]] = []
    for i in margin:
        if strokes[i] and _is_circle_points(strokes[i], rects[i]):
            candidates.append(((i,), rects[i]))
    for x, i in enumerate(margin):
        for j in margin[x + 1 :]:
            if not strokes[i] or not strokes[j]:
                continue
            if len(strokes[i]) < 4 or len(strokes[j]) < 4:
                continue
            if _is_circle_points(strokes[i], rects[i]) or _is_circle_points(strokes[j], rects[j]):
                continue
            union = _union([rects[i], rects[j]])
            if union.width > 42 or union.height > 46:
                continue
            if not rects[i].intersects(rects[j]):
                continue
            if _is_circle_points(list(strokes[i]) + list(strokes[j]), union):
                candidates.append(((i, j), union))
    for loop_combo, u in candidates:
        i = loop_combo[0]
        if any(k in used for k in loop_combo):
            continue
        cx, cy = (u.x0 + u.x1) / 2, (u.y0 + u.y1) / 2
        scale = min(u.width, u.height)
        # Diagonal runs from every pool stroke near the loop,
        # including the loop stroke itself (attached diagonal).
        runs: list[tuple[tuple[int, ...], Point, Point]] = []
        for j in margin:
            if j in used:
                continue
            r = rects[j]
            if r.x1 < u.x0 - 14 or r.x0 > u.x1 + 14 or r.y1 < u.y0 - 14 or r.y0 > u.y1 + 14:
                continue
            for a, b in _diagonal_segments(strokes[j] or []):
                if math.dist(a, b) < 0.55 * scale:
                    continue
                # Run's line must pass near the centre, with the
                # centre projecting onto the run or its near
                # extension (a segmented X arm stops short of the
                # centre; a tangent does not pass near it at all).
                length = math.dist(a, b)
                dist = abs((b[0] - a[0]) * (a[1] - cy) - (a[0] - cx) * (b[1] - a[1])) / length
                proj = ((cx - a[0]) * (b[0] - a[0]) + (cy - a[1]) * (b[1] - a[1])) / (
                    length * length
                )
                if dist <= 0.38 * scale and -0.7 <= proj <= 1.7:
                    runs.append(((j,), a, b))
        # Merge collinear segmented arms into one run.
        merged = True
        while merged:
            merged = False
            for x in range(len(runs)):
                for y in range(x + 1, len(runs)):
                    ja, a1, a2 = runs[x]
                    jb, b1, b2 = runs[y]
                    da = (a2[0] - a1[0], a2[1] - a1[1])
                    db = (b2[0] - b1[0], b2[1] - b1[1])
                    la, lb = math.hypot(*da), math.hypot(*db)
                    if la == 0 or lb == 0:
                        continue
                    cosang = abs((da[0] * db[0] + da[1] * db[1]) / (la * lb))
                    line_dist = abs(da[0] * (a1[1] - b1[1]) - (a1[0] - b1[0]) * da[1]) / la
                    if cosang > 0.92 and line_dist <= 3.0:
                        points = [a1, a2, b1, b2]
                        extremes = max(
                            ((p, q) for p in points for q in points),
                            key=lambda pq: math.dist(pq[0], pq[1]),
                        )
                        runs[x] = (tuple(dict.fromkeys(ja + jb)), extremes[0], extremes[1])
                        del runs[y]
                        merged = True
                        break
                if merged:
                    break
        x_pair = None
        for x in range(len(runs)):
            for y in range(x + 1, len(runs)):
                ja, a1, a2 = runs[x]
                jb, b1, b2 = runs[y]
                slope_a = (a2[0] - a1[0]) * (a2[1] - a1[1])
                slope_b = (b2[0] - b1[0]) * (b2[1] - b1[1])
                if slope_a * slope_b >= 0:
                    continue
                cross = _segment_crossing((a1, a2), (b1, b2))
                if cross is None:
                    continue
                if abs(cross[0] - cx) <= 0.6 * u.width and abs(cross[1] - cy) <= 0.6 * u.height:
                    x_pair = (ja, jb)
                    break
            if x_pair:
                break
        if x_pair:
            combo = tuple(dict.fromkeys((*loop_combo, *x_pair[0], *x_pair[1])))
            found.append(("circle-x", combo))
            used.update(combo)
        elif margin_x is None or cx <= margin_x + 2:
            found.append(("circle", loop_combo))
            used.update(loop_combo)
    return found, used


def routing_glyph_kinds(rects, strokes) -> list[str]:
    """Circle/circle-x kinds anywhere in *rects* (untied pages)."""
    found, _used = _find_routing_glyphs(list(range(len(rects))), rects, strokes)
    return [kind for kind, _combo in found]


def detect_glyphs(
    rects: list[pymupdf.Rect],
    rows: list[HourRow],
    strokes: list[list[Point] | None] | None = None,
) -> list[Glyph]:
    """Classify margin strokes into glyphs assigned to hour rows.

    Pure geometry, so it is unit-testable with coordinates taken from
    a real page. *strokes*, when given, is parallel to *rects*: the
    stroke vertices for that rect, or None when the ink carries none
    (BOOX Stamp annotations) -- vertices only affect triangle
    detection. Strokes outside the margin strip (left of the time
    labels) are handwriting, never glyphs. Triangles are claimed
    first, since their diagonal strokes would otherwise read as
    squares and their base as a minus.
    """
    if not rows:
        return []
    margin_x = min(r.label_rect.x0 for r in rows)
    margin = [i for i, r in enumerate(rects) if r.x1 <= margin_x + 2]

    glyphs: list[Glyph] = []
    box_glyphs, used = _find_boxes(rects, rows, strokes)
    glyphs.extend(box_glyphs)
    spacing = statistics.median(r.spacing for r in rows)
    # Brackets start in the margin but caps reach over the time label,
    # so their pool is wider than the margin strip: anything starting
    # left of the labels and ending before the writing area.
    label_x1 = max(r.label_rect.x1 for r in rows)
    # Routing glyphs before brackets: an open circled-X loop's arc
    # otherwise reads as a bracket spine/caps and is claimed first.
    # Routing glyphs are usually in the margin, but a circled-X drawn
    # overlapping the label/writing edge still counts (circle-x only
    # there -- see _find_routing_glyphs), so the pool reaches into
    # the writing area's left edge.
    # Routing glyphs may sit beside an extrapolated bracket endpoint
    # (circled-X at 9:30 PM), so the pool spans the bracket window,
    # not just the printed rows.
    earliest, latest = _bracket_window(rows)
    pool_top = _row_at_minutes(rows[0], earliest, spacing).center_y - spacing
    pool_bottom = _row_at_minutes(rows[-1], latest, spacing).center_y + spacing
    routing_pool = [
        i
        for i, r in enumerate(rects)
        if i not in used
        and r.x0 <= label_x1 + 12
        and r.x1 <= label_x1 + 48
        and pool_top <= (r.y0 + r.y1) / 2 <= pool_bottom
    ]
    routing, routing_used = _find_routing_glyphs(routing_pool, rects, strokes, margin_x=margin_x)
    used.update(routing_used)
    for kind, combo in routing:
        cluster = [rects[i] for i in combo]
        u = _union(cluster)
        cy = (u.y0 + u.y1) / 2
        row = _nearest_row(rows, cy) or _extrapolated_row(cy, rows)
        if row is not None:
            glyphs.append(Glyph(kind=kind, row=row, rects=cluster))
    bracket_pool = [
        i
        for i, r in enumerate(rects)
        if i not in used and r.x0 <= margin_x + 2 and r.x1 <= label_x1 + 14
    ]
    bracket_glyphs, bracket_used = _find_brackets(
        bracket_pool,
        rects,
        rows,
        spacing,
        cap_pool=[i for i in range(len(rects)) if i not in used],
        strokes=strokes,
        margin_x=margin_x,
    )
    glyphs.extend(bracket_glyphs)
    used.update(bracket_used)
    for combo in _find_triangles([i for i in margin if i not in used], rects, strokes):
        used.update(combo)
        cluster = [rects[i] for i in combo]
        union = _union(cluster)
        row = _nearest_row(rows, (union.y0 + union.y1) / 2)
        if row is not None:
            glyphs.append(Glyph(kind="triangle", row=row, rects=cluster))

    for combo in _find_squares([i for i in margin if i not in used], rects, strokes)[0]:
        used.update(combo)
        cluster = [rects[i] for i in combo]
        u = _union(cluster)
        row = _nearest_row(rows, (u.y0 + u.y1) / 2)
        if row is not None:
            glyphs.append(Glyph(kind="square", row=row, rects=cluster))
    free = [i for i in margin if i not in used]
    verticals = [rects[i] for i in free if _is_vertical(rects[i])]
    horizontals = [rects[i] for i in free if _is_horizontal(rects[i])]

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

    # End-row tiebreak: same-start nested brackets order shortest
    # first, deterministically, regardless of annotation order.
    glyphs.sort(
        key=lambda g: (
            g.center_y,
            g.kind,
            g.end_row.center_y if g.end_row is not None else g.center_y,
        )
    )
    return glyphs


def _annot_points(annot) -> list[Point]:
    """Stroke vertices of *annot*, flattened; [] when it carries none.

    Vertex shape varies by annotation type (Ink nested, polygon /
    square flat, markup quadpoints); annot_points normalises all.
    """
    return annot_points(annot.vertices)


_AP_POINT = re.compile(rb"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+[ml]\b")


def _appearance_points(page: pymupdf.Page, annot) -> list[Point]:
    """Stroke vertices from a Stamp annotation's appearance stream.

    BOOX ink has no /Vertices, but its /AP /N form stream draws the
    stroke as absolute-coordinate ``m``/``l`` segments in PDF space
    (origin bottom-left), so flipping y against the page height
    recovers the real polyline. That is what tells a one-stroke
    triangle from a square and a one-stroke ``[`` from a box.
    Returns [] on any mismatch -- rect-only detection still applies.
    """
    try:
        doc = page.parent
        obj = doc.xref_object(annot.xref)
        match = re.search(r"/AP\s*<<[^>]*?/N\s+(\d+)\s+0\s+R", obj, re.S)
        if not match:
            return []
        stream = doc.xref_stream(int(match.group(1)))
        if not stream:
            return []
        height = page.mediabox.height
        points = [(float(x), height - float(y)) for x, y in _AP_POINT.findall(stream)]
        if len(points) < 2:
            return []
        # Sanity: recovered points must land near the annotation rect.
        rect = annot.rect
        near = sum(
            1
            for x, y in points
            if rect.x0 - 6 <= x <= rect.x1 + 6 and rect.y0 - 6 <= y <= rect.y1 + 6
        )
        return points if near >= 0.9 * len(points) else []
    except Exception:  # noqa: BLE001 - best-effort vertex recovery
        return []


def _annot_rect(annot) -> pymupdf.Rect:
    """Tight stroke bounds.

    BOOX ink is Stamp annotations with tight rects and no vertices;
    standard Ink annotations report inflated bounds, so derive those
    from their vertices instead.
    """
    points = _annot_points(annot)
    if points:
        xs = [pt[0] for pt in points]
        ys = [pt[1] for pt in points]
        return pymupdf.Rect(min(xs), min(ys), max(xs), max(ys))
    return annot.rect


def ink_centre_y(points, rect: pymupdf.Rect) -> float:
    """Length-weighted mean y of a stroke polyline.

    Most ink length in a word sits in the x-height band;
    ascender/descender stems are a minority of the length, so
    this tracks the writing's body where the rect centre tracks
    its tallest letter (Jan 22: descenders minted a phantom
    Top Priorities row, notes line 3 fragmented by letter
    height). Falls back to the rect centre without vertices.
    """
    if not points or len(points) < 2:
        return (rect.y0 + rect.y1) / 2
    total = weighted = 0.0
    for a, b in zip(points, points[1:], strict=False):
        ax, ay = (a.x, a.y) if hasattr(a, "x") else (a[0], a[1])
        bx, by = (b.x, b.y) if hasattr(b, "x") else (b[0], b[1])
        seg = math.hypot(bx - ax, by - ay)
        total += seg
        weighted += seg * (ay + by) / 2
    if total <= 0:
        return (rect.y0 + rect.y1) / 2
    return weighted / total


def stroke_rects(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Tight bounds of every ink stroke annotation on *page*."""
    return [_annot_rect(annot) for annot in page.annots() or []]


def stroke_polylines(page: pymupdf.Page) -> list[list[Point] | None]:
    """Stroke vertices per annotation on *page*, parallel to stroke_rects.

    Ink /Vertices when present, else recovered from the Stamp
    appearance stream (BOOX ink); None when neither yields points.
    """
    return [
        _annot_points(annot) or _appearance_points(page, annot) or None
        for annot in page.annots() or []
    ]


def glyph_dump(page: pymupdf.Page, rows: list[HourRow] | None = None) -> list[str]:
    """Debug lines: every stroke rect, margin flag, claiming detector."""
    if rows is None:
        rows = parse_time_labels(page)
    rects = stroke_rects(page)
    strokes = stroke_polylines(page)
    from .zones import derive_zones

    page_zones = derive_zones(page)
    glyphs = page_glyphs(page, rows) if rows else []
    claimed: dict[int, str] = {}
    for glyph in glyphs:
        where = (
            f"item{glyph.item_index}"
            if glyph.item_index is not None
            else glyph.row.display
            if glyph.row is not None
            else glyph.zone
        )
        label = f"{glyph.kind}@{where}"
        if glyph.end_row is not None:
            label += f"-{glyph.end_row.display}"
        for rect in glyph.rects:
            for i, candidate in enumerate(rects):
                if i not in claimed and candidate == rect:
                    claimed[i] = label
                    break
    margin_x = min((r.label_rect.x0 for r in rows), default=0.0)
    label_x1 = max((r.label_rect.x1 for r in rows), default=0.0)
    lines = [
        f"rows={len(rows)} margin_x={margin_x:.1f} label_x1={label_x1:.1f} "
        f"spacing={rows[0].spacing:.1f}"
        if rows
        else "rows=0 (no time labels)"
    ]
    for i, rect in sorted(enumerate(rects), key=lambda t: (t[1].y0, t[1].x0)):
        lines.append(
            f"#{i} x0={rect.x0:.1f} y0={rect.y0:.1f} x1={rect.x1:.1f} y1={rect.y1:.1f} "
            f"w={rect.width:.1f} h={rect.height:.1f} "
            f"margin={'yes' if rect.x1 <= margin_x + 2 else 'no'} "
            f"points={len(strokes[i] or [])} claimed={claimed.get(i, '-')} "
            f"zone={page_zones.zone_of_rect(rect)}"
        )
    return lines


# -- Top Priorities tasks --------------------------------------------------
# Glyphs in the Top Priorities zone map to tasks, not hours. A hand
# check over a printed checkbox is the checked-task glyph; triangle /
# square drawn in the zone mark that item too. Plus/minus are NOT
# read in the writing area (letters contain both); they only count
# in the checkbox gutter, left of the writing. Task text OCR is a
# later step -- records carry text=None until then.


def _is_check_stroke(rect, points, box) -> bool:
    """Stroke is a check mark over printed checkbox *box*.

    Annotation zone beats printed box: ink overlapping the box (or
    centred just over it) with check geometry -- vertices dipping
    then rising to the right, or rect-only a diagonal-ish stroke --
    is a check. Horizontal/vertical/square strokes are not.
    """
    if rect.width < 5 or rect.height < 4 or rect.width > 34 or rect.height > 30:
        return False
    if _is_horizontal(rect) or _is_vertical(rect):
        return False
    expanded = pymupdf.Rect(box.x0 - 6, box.y0 - 6, box.x1 + 10, box.y1 + 6)
    cx, cy = (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2
    overlap = rect & box
    if not (expanded.x0 <= cx <= expanded.x1 and expanded.y0 <= cy <= expanded.y1):
        return False
    if overlap.is_empty or overlap.width * overlap.height < 0.15 * box.width * box.height:
        # A big check may mostly sit above/right of the tiny box;
        # its low point must still land in/near the box.
        if points:
            low = max(points, key=lambda pt: pt[1])
            if not (expanded.x0 <= low[0] <= expanded.x1 and box.y0 - 4 <= low[1] <= box.y1 + 8):
                return False
        else:
            return False
    if points and len(points) >= 3:
        low_i = max(range(len(points)), key=lambda i: points[i][1])
        if low_i == 0 or low_i == len(points) - 1:
            return False  # monotone stroke: a slash, not a check
        left, low, right = points[0], points[low_i], points[-1]
        return (
            low[1] > left[1] + 2
            and right[1] < low[1] - 3
            and right[0] > low[0] + 3
            and low[0] >= left[0] - 2
        )
    return 0.5 <= rect.width / rect.height <= 3.0 and not _is_square(rect)


def line_span(rect: pymupdf.Rect, line_centers: list[float]) -> tuple[int, int] | None:
    """(first, last) 0-based line indices a glyph's height spans.

    Digital bullet journal: a glyph drawn tall beside a multi-line
    note defines the item extent -- every line whose centre falls
    inside the glyph's vertical extent belongs to that one item.
    A normal-height glyph spans only its nearest line.
    """
    if not line_centers:
        return None
    spacing = (
        statistics.median(b - a for a, b in zip(line_centers, line_centers[1:], strict=False))
        if len(line_centers) >= 2
        else rect.height
    )
    inside = [i for i, cy in enumerate(line_centers) if rect.y0 - 2 <= cy <= rect.y1 + 2]
    if rect.height >= 1.4 * spacing and len(inside) >= 2:
        return inside[0], inside[-1]
    nearest = min(
        range(len(line_centers)), key=lambda i: abs(line_centers[i] - (rect.y0 + rect.y1) / 2)
    )
    return nearest, nearest


def _task_span(page_zones, union: pymupdf.Rect) -> tuple[int, int] | None:
    span = line_span(union, [t.center_y for t in page_zones.tasks])
    if span is None:
        return None
    return page_zones.tasks[span[0]].index, page_zones.tasks[span[1]].index


def detect_task_glyphs(rects, strokes, page_zones) -> tuple[list[Glyph], set[int]]:
    """Checked-task + routing/triangle/square glyphs in Top Priorities.

    A circle / circled-X beside a task routes THAT task personal/work
    (Google Tasks vs Microsoft To Do), independent of the day route.

    A glyph drawn tall spanning two (or more) task lines is one
    multi-line bullet-journal item: item_index..item_end_index.
    """
    glyphs: list[Glyph] = []
    used: set[int] = set()
    if not page_zones.tasks:
        return glyphs, used
    zone_rect = next(z.rect for z in page_zones.zones if z.name == "top-priorities")
    pool = [
        i
        for i, r in enumerate(rects)
        if zone_rect.x0 <= (r.x0 + r.x1) / 2 <= zone_rect.x1
        and zone_rect.y0 <= (r.y0 + r.y1) / 2 <= zone_rect.y1
    ]
    centers = [t.center_y for t in page_zones.tasks]
    spacing = (
        statistics.median(b - a for a, b in zip(centers, centers[1:], strict=False))
        if len(centers) >= 2
        else 14.0
    )

    def add(kind, cluster):
        span = _task_span(page_zones, _union(cluster))
        if span is not None:
            glyphs.append(
                Glyph(
                    kind,
                    None,
                    cluster,
                    zone="top-priorities",
                    item_index=span[0],
                    item_end_index=span[1],
                )
            )

    # Checks first: they claim their stroke over the printed box.
    for item in page_zones.tasks:
        for i in pool:
            if i in used:
                continue
            pts = strokes[i] if strokes else None
            if _is_check_stroke(rects[i], pts, item.checkbox_rect):
                used.add(i)
                add("checked-task", [rects[i]])
                break
    # Writing is not glyphs. Top Priorities rows hold handwriting, so
    # a letter "o"/"a"/"D" must never read as circle/triangle/square:
    # printed text is never scanned (annotation strokes only), the
    # false positives were handwritten letters. A task glyph must be
    # glyph-sized (>=11pt both ways; letters are smaller) AND isolated
    # from neighbouring ink on its row (letters sit a few pt apart; a
    # glyph beside/after the text has a clear gap). Circle-x is
    # stronger evidence (loop + crossing diagonals) so it needs size
    # only. Checked-task above is unaffected (anchored to the box).
    def _isolated(combo, min_size=11.0):
        u = _union([rects[i] for i in combo])
        if u.width < min_size or u.height < min_size:
            return False
        for j in pool:
            if j in combo or j in used:
                continue
            r = rects[j]
            if r.y1 < u.y0 + 2 or r.y0 > u.y1 - 2:
                continue  # different row band
            gap = max(r.x0 - u.x1, u.x0 - r.x1)
            if gap < 8:
                return False
        return True

    # Routing glyphs claim before triangle/square: a circle's strokes
    # must not be read as a square bullet.
    routing, routing_used = _find_routing_glyphs([i for i in pool if i not in used], rects, strokes)
    for kind, combo in routing:
        if kind == "circle-x":
            if not _isolated(combo, min_size=12.0) and _union(
                [rects[i] for i in combo]
            ).width < 12:
                continue
        elif not _isolated(combo):
            continue
        used.update(combo)
        add(kind, [rects[i] for i in combo])
    free = [i for i in pool if i not in used]
    for combo in _find_triangles(free, rects, strokes, max_height=3.2 * spacing):
        if not _isolated(combo):
            continue
        used.update(combo)
        add("triangle", [rects[i] for i in combo])
    free = [i for i in pool if i not in used]
    for combo in _find_squares(free, rects, strokes)[0]:
        if not _isolated(combo):
            continue
        used.update(combo)
        add("square", [rects[i] for i in combo])
    # Tall square/rectangle bullet spanning multiple lines: closed
    # stroke, bullet width, height up to ~3 lines. Normal squares
    # above already claimed theirs.
    for i in [i for i in pool if i not in used]:
        r = rects[i]
        if not (10 <= r.width <= 32 and 1.4 * spacing <= r.height <= 3.2 * spacing):
            continue
        pts = strokes[i] if strokes else None
        if pts and not _perimeter_points(pts, r):
            continue
        used.add(i)
        add("square", [r])
    glyphs.sort(key=lambda g: (g.item_index or 0, g.kind))
    deduped, seen = [], set()
    for g in glyphs:
        u = g.extent
        key = (g.kind, g.item_index, g.item_end_index,
               None if u is None else (round(u.x0), round(u.y0), round(u.x1), round(u.y1)))
        if key not in seen:
            seen.add(key)
            deduped.append(g)
    return deduped, used


def task_records(rects, glyphs, page_zones, actions) -> list[dict]:
    """Record-only task list: one record per touched Top Priorities item.

    A multi-line item (glyph spanning several lines) is ONE record
    covering all its lines: ``items`` lists every slot, ``line_span``
    the count, ``extent`` the glyph's vertical extent. Covered slots
    never emit a second record. Empty slots are not tasks. ``text``
    stays None until task OCR lands (deliberately off for now).
    """
    records = []
    covered: set[int] = set()
    for item in page_zones.tasks:
        if item.index in covered:
            continue
        item_glyphs = [
            g
            for g in glyphs
            if g.item_index is not None
            and g.item_index <= item.index <= (g.item_end_index or g.item_index)
        ]
        span_end = max([item.index] + [(g.item_end_index or g.item_index) for g in item_glyphs])
        slots = [t for t in page_zones.tasks if item.index <= t.index <= span_end]
        has_ink = any(
            t.row_rect.x0 <= (r.x0 + r.x1) / 2 <= t.row_rect.x1
            and t.row_rect.y0 <= (r.y0 + r.y1) / 2 <= t.row_rect.y1
            for t in slots
            for r in rects
        )
        if not has_ink and not item_glyphs:
            continue
        covered.update(t.index for t in slots)
        record = {
            "item": item.index,
            "items": [t.index for t in slots],
            "line_span": len(slots),
            "zone": "top-priorities",
            "checked": any(g.kind == "checked-task" for g in item_glyphs),
            "glyphs": [g.kind for g in item_glyphs],
            "actions": [actions.get(g.kind, "none") for g in item_glyphs],
            "has_ink": has_ink,
            "text": None,
            "tag": "[boox-planner-sync]",
            "source": "boox-planner-sync",
        }
        extents = [g.extent for g in item_glyphs if g.extent is not None]
        if extents:
            u = _union(extents)
            record["extent"] = [round(u.y0, 1), round(u.y1, 1)]
        records.append(record)
    return records


def page_glyphs(page: pymupdf.Page, rows: list[HourRow] | None = None) -> list[Glyph]:
    """Glyphs on *page*: margin/schedule glyphs + Top Priorities tasks.

    Each glyph's zone is where its ink actually sits (margin strip,
    schedule writing area, Top Priorities), derived from the printed
    page -- the transcription tag reports that zone, so a circled-X
    overlapping the writing area reads ``zone=schedule``, not the
    margin default.
    """
    from .zones import derive_zones

    if rows is None:
        rows = parse_time_labels(page)
    rects = stroke_rects(page)
    strokes = stroke_polylines(page)
    page_zones = derive_zones(page)
    glyphs = detect_glyphs(rects, rows, strokes=strokes)
    for glyph in glyphs:
        if glyph.extent is not None:
            glyph.zone = page_zones.zone_of_rect(glyph.extent)
    task_glyphs, _used = detect_task_glyphs(rects, strokes, page_zones)
    return glyphs + task_glyphs

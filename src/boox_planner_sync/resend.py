"""Resend glyph: REPORT-ONLY until Sean enables triggering.

Sean, 2026-12-24: sent ICS objects must not resend on later polls
(sent_log.py), but there needs to be a deliberate way to ask for an
appointment again -- draw a glyph beside the schedule block and
that appointment resends once despite the log. A plain asterisk
conflicts with his work usage, so he picked a circled asterisk.

Candidates (``BPS_RESEND_GLYPH``):

- ``circled-asterisk`` (default, Sean's choice): a circle with a
  three-line asterisk inside it -- a six-spoked wagon wheel. The
  asterisk lines may protrude through the circle; that overshoot
  is tolerated. Three spokes distinguish it from circled-X
  routing (two diagonals) and the circle from a plain asterisk.
- ``return-arrow``: a horizontal shaft with a
  left-pointing chevron head, like the reply/return arrow. Reads
  as "send again", does not collide with asterisk/plus/minus/X/
  circle vocabulary, and is two or three strokes in the margin.
- ``double-asterisk``: two asterisk clusters side by side. Close
  to his first instinct, but a single work asterisk plus a stray
  mark could false-positive; spacing rules mitigate, not eliminate.
- ``circled-r``: a circle with an R inside. Semantically clearest
  ("R = resend") but the hardest to draw small and to distinguish
  from circled-X routing glyphs at margin size.
- ``any``: accept all candidates (evaluation mode).

``BPS_RESEND_MODE=report`` (default): sightings are reported in
manifest/state/email recognition report and nothing resends.
Hierarchy (Sean): a glyph inside a smaller appointment that is
inside a bigger appointment is also in the bigger appointment.
Attribution therefore lists *all* containing appointments,
innermost first, and triggering resends each of them once.

``BPS_RESEND_MODE=on``: a *fresh* sighting (position not seen
before, tracked in state) beside a schedule block resends that
appointment once despite the sent log; the same ink on later
polls does not resend again. ``off`` disables detection.
"""

from __future__ import annotations

import itertools
import os

import pymupdf

from .glyphs import Glyph, HourRow, glyph_tag, stroke_rects

RESEND_KIND = "resend"
GLYPHS = ("circled-asterisk", "return-arrow", "double-asterisk", "circled-r")
DEFAULT_GLYPH = "circled-asterisk"


def resend_mode(env=None) -> str:
    """report (default) | on | off."""
    env = os.environ if env is None else env
    raw = (env.get("BPS_RESEND_MODE") or "report").strip().lower()
    return raw if raw in ("report", "on", "off") else "report"


def resend_glyph_choice(env=None) -> str:
    env = os.environ if env is None else env
    raw = (env.get("BPS_RESEND_GLYPH") or DEFAULT_GLYPH).strip().lower()
    return raw if raw in (*GLYPHS, "any") else DEFAULT_GLYPH


def _union(rects):
    u = pymupdf.Rect(rects[0])
    for r in rects[1:]:
        u |= r
    return u


def _horiz(r) -> bool:
    return r.width >= 8 and r.height <= 6 and r.width >= 2.5 * max(r.height, 0.5)


def _diag(r) -> bool:
    return r.width >= 3.5 and r.height >= 3 and 0.3 <= r.width / max(r.height, 0.5) <= 3.0 \
        and not _horiz(r)


def _is_return_arrow(rects) -> bool:
    """Horizontal shaft + left chevron head (two diagonals meeting
    at the shaft's left end, opening right)."""
    if not 2 <= len(rects) <= 4:
        return False
    u = _union(rects)
    if not (12 <= u.width <= 34 and 7 <= u.height <= 24):
        return False
    shafts = [r for r in rects if _horiz(r) and r.width >= 0.65 * u.width]
    if not shafts:
        return False
    shaft = shafts[0]
    cy = (shaft.y0 + shaft.y1) / 2
    if abs(cy - (u.y0 + u.y1) / 2) > 0.3 * u.height:
        return False
    # Chevron: one stroke spanning the head height at the left, or
    # two diagonals from left-centre to upper/lower right.
    others = [r for r in rects if r is not shaft]
    for r in others:
        if (r.x0 <= u.x0 + 0.2 * u.width and r.width <= 0.55 * u.width
                and r.height >= 0.7 * u.height):
            return True
    upper = lower = False
    for r in others:
        if not _diag(r) or r.x0 > u.x0 + 0.3 * u.width:
            continue
        if r.y1 <= cy + 2 and r.y0 <= u.y0 + 0.3 * u.height:
            upper = True
        if r.y0 >= cy - 2 and r.y1 >= u.y1 - 0.3 * u.height:
            lower = True
    return upper and lower


def _asterisk_cluster(rects) -> bool:
    """3+ strokes crossing near a common centre, roughly square."""
    if len(rects) < 3:
        return False
    u = _union(rects)
    if not (7 <= u.width <= 20 and 7 <= u.height <= 20):
        return False
    cx, cy = (u.x0 + u.x1) / 2, (u.y0 + u.y1) / 2
    crossing = sum(
        1 for r in rects
        if r.x0 - 2 <= cx <= r.x1 + 2 and r.y0 - 2 <= cy <= r.y1 + 2)
    diags = sum(1 for r in rects if _diag(r))
    return crossing >= 3 and diags >= 2


def _is_double_asterisk(rects) -> bool:
    if len(rects) < 6:
        return False
    u = _union(rects)
    if not (16 <= u.width <= 44 and 7 <= u.height <= 22):
        return False
    mid = (u.x0 + u.x1) / 2
    left = [r for r in rects if (r.x0 + r.x1) / 2 < mid]
    right = [r for r in rects if (r.x0 + r.x1) / 2 >= mid]
    return _asterisk_cluster(left) and _asterisk_cluster(right)


def _is_circled_r(rects) -> bool:
    """Large near-square outline stroke + inner vertical/bowl ink."""
    if len(rects) < 2:
        return False
    u = _union(rects)
    if not (12 <= u.width <= 30 and 12 <= u.height <= 30):
        return False
    if not 0.75 <= u.width / u.height <= 1.35:
        return False
    outline = [r for r in rects
               if r.width >= 0.8 * u.width and r.height >= 0.8 * u.height]
    if not outline:
        return False
    inner = [r for r in rects if r not in outline
             and r.x0 > u.x0 + 2 and r.x1 < u.x1 - 1
             and r.y0 > u.y0 + 2 and r.y1 < u.y1 - 1]
    # R stem: a vertical-ish stroke in the left half of the circle.
    stem = any(r.height >= 0.45 * u.height and r.width <= 0.45 * u.width
               and (r.x0 + r.x1) / 2 <= (u.x0 + u.x1) / 2 for r in inner)
    return stem and len(inner) >= 1


def _spoke_orientation(r) -> str | None:
    """horiz | vert | diag for a line-like stroke rect, else None."""
    if _horiz(r):
        return "horiz"
    if r.height >= 8 and r.width <= 6 and r.height >= 2.5 * max(r.width, 0.5):
        return "vert"
    if _diag(r):
        return "diag"
    return None


def _is_circled_asterisk(rects) -> bool:
    """Circle outline + 3 asterisk lines through its centre.

    Rect-only geometry (stroke_rects): the circle is a large
    near-square outline rect; the asterisk is three line rects
    (typically vertical/horizontal + two diagonals, six spokes)
    each crossing the circle centre. Spokes may protrude through
    the circle -- their rects may extend well past the outline --
    so spoke length is judged against the circle diameter, not
    containment. Circled-X has only two diagonals and fails the
    three-spoke count; a plain asterisk has no outline; an
    envelope is wide, not near-square, and has no three spokes.
    """
    if len(rects) < 4:
        return False
    outlines = [r for r in rects
                if 12 <= r.width <= 32 and 12 <= r.height <= 32
                and 0.72 <= r.width / max(r.height, 0.5) <= 1.4]
    for outline in outlines:
        cx = (outline.x0 + outline.x1) / 2
        cy = (outline.y0 + outline.y1) / 2
        diameter = max(outline.width, outline.height)
        spokes = []
        for r in rects:
            if r is outline:
                continue
            # Must cross (near) the centre and span most of the
            # diameter; protrusion past the circle is fine.
            if not (r.x0 - 2 <= cx <= r.x1 + 2
                    and r.y0 - 2 <= cy <= r.y1 + 2):
                continue
            if max(r.width, r.height) < 0.65 * diameter:
                continue
            if max(r.width, r.height) > 2.2 * diameter:
                continue
            orient = _spoke_orientation(r)
            if orient is not None:
                spokes.append(orient)
        if len(spokes) >= 3 and spokes.count("diag") >= 2:
            return True
    return False


_SCORERS = {
    "circled-asterisk": _is_circled_asterisk,
    "return-arrow": _is_return_arrow,
    "double-asterisk": _is_double_asterisk,
    "circled-r": _is_circled_r,
}


def detect_resend_glyphs(rects, rows: list[HourRow], choice: str = DEFAULT_GLYPH,
                         exclude_rects=()) -> list[Glyph]:
    """Resend glyphs in the margin strip, assigned to hour rows."""
    if not rows:
        return []
    wanted = GLYPHS if choice == "any" else (choice,)
    margin_x = min(r.label_rect.x0 for r in rows)
    eligible = [
        i for i, r in enumerate(rects)
        if r.x1 <= margin_x + 2 and r.width <= 46 and r.height <= 32
        and max(r.width, r.height) >= 4
        and not any(r.intersects(x) for x in exclude_rects)
    ]
    centers = {i: ((rects[i].x0 + rects[i].x1) / 2,
                   (rects[i].y0 + rects[i].y1) / 2) for i in eligible}
    combos: set[tuple[int, ...]] = set()
    for seed in eligible:
        sx, sy = centers[seed]
        neighbours = [i for i in eligible
                      if abs(centers[i][0] - sx) <= 46
                      and abs(centers[i][1] - sy) <= 30]
        neighbours.sort(key=lambda i: abs(centers[i][0] - sx)
                        + abs(centers[i][1] - sy))
        neighbours = neighbours[:12]
        for size in range(2, min(9, len(neighbours)) + 1):
            for combo in itertools.combinations(sorted(neighbours), size):
                if seed in combo:
                    combos.add(combo)
    candidates = []
    for combo in combos:
        cluster = [rects[i] for i in combo]
        for name in wanted:
            if _SCORERS[name](cluster):
                candidates.append((len(combo), name, combo))
                break
    candidates.sort(key=lambda c: c[0], reverse=True)
    used: set[int] = set()
    glyphs: list[Glyph] = []
    for _size, name, combo in candidates:
        if not used.isdisjoint(combo):
            continue
        cluster = [rects[i] for i in combo]
        u = _union(cluster)
        cy = (u.y0 + u.y1) / 2
        row = min(rows, key=lambda r: abs(r.center_y - cy), default=None)
        if row is None or abs(row.center_y - cy) > 0.75 * row.spacing:
            continue
        used.update(combo)
        g = Glyph(kind=RESEND_KIND, row=row, rects=cluster)
        g.resend_glyph = name  # type: ignore[attr-defined]
        glyphs.append(g)
    glyphs.sort(key=lambda g: g.row.center_y)
    return glyphs


def page_resend_glyphs(page, rows=None, choice=DEFAULT_GLYPH, exclude_rects=()):
    from .glyphs import parse_time_labels

    if rows is None:
        rows = parse_time_labels(page)
    return detect_resend_glyphs(stroke_rects(page), rows, choice,
                                exclude_rects=exclude_rects)


def sighting_key(date_iso: str, glyph_name: str, position) -> str:
    """Stable identity of one drawn glyph (rounded position)."""
    pos = ",".join(str(round(float(v) / 4) * 4) for v in (position or []))
    return f"{date_iso}|{glyph_name}|{pos}"


def _minutes(value) -> int | None:
    """(hour, minute) tuple or minutes int -> minutes since midnight."""
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return int(value[0]) * 60 + int(value[1])
    return int(value)


def containing_appointments(glyph_minutes, blocks) -> list[dict]:
    """All appointments containing the glyph time, innermost first.

    ``blocks`` items are dicts with start/end as (hour, minute) or
    minutes, plus optional uid/summary. Sean's hierarchy rule: a
    circled asterisk inside a smaller appointment nested in a
    bigger one counts for the bigger appointment too, so every
    containing block is attributed, smallest span first.
    """
    t = _minutes(glyph_minutes)
    if t is None:
        return []
    found = []
    for b in blocks or []:
        start, end = _minutes(b.get("start")), _minutes(b.get("end"))
        if start is None or end is None or end <= start:
            continue
        if start <= t < end:
            found.append({
                "uid": b.get("uid"),
                "summary": b.get("summary"),
                "start": [start // 60, start % 60],
                "end": [end // 60, end % 60],
                "span_minutes": end - start,
            })
    found.sort(key=lambda a: (a["span_minutes"],
                              -(a["start"][0] * 60 + a["start"][1])))
    return found


def resend_report(glyphs, mode: str = "report", date_iso: str = "",
                  blocks=None) -> list[dict]:
    records = []
    for g in glyphs:
        extent = g.extent
        position = ([round(extent.x0, 1), round(extent.y0, 1),
                     round(extent.x1, 1), round(extent.y1, 1)]
                    if extent is not None else None)
        name = getattr(g, "resend_glyph", DEFAULT_GLYPH)
        glyph_t = ((g.row.hour * 60 + getattr(g.row, "minute", 0))
                   if g.row is not None else None)
        appointments = containing_appointments(glyph_t, blocks)
        if appointments:
            names = ", ".join(
                f"{a['summary'] or a['uid'] or 'appointment'} "
                f"({a['start'][0]}:{a['start'][1]:02d}-"
                f"{a['end'][0]}:{a['end'][1]:02d})"
                for a in appointments)
            would = (f"resend all containing appointments once, "
                     f"innermost first: {names}")
        else:
            would = ("resend the appointment at this hour once, "
                     "despite the sent-object log")
        record = {
            "glyph": "resend",
            "resend_glyph": name,
            "zone": getattr(g, "zone", "margin"),
            "hour": g.row.display if g.row is not None else None,
            "hour_value": g.row.hour if g.row is not None else None,
            "minute_value": getattr(g.row, "minute", 0) if g.row else 0,
            "position": position,
            "sighting": sighting_key(date_iso, name, position),
            "appointments": appointments,
            "would_trigger": would,
            "mode": mode,
            "triggered": mode == "on",
            "report_only": mode != "on",
        }
        record["tag"] = glyph_tag(record)
        records.append(record)
    return records

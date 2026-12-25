"""Weekly/monthly planning reminders (Sean, 2026-12-25).

Ink on a weekly view is planning for that week: OCR per day cell,
then ONE reminder email Monday 8:30 AM of that week showing the
week ahead with each item slotted to its day, extract attached.
Ink on a monthly view subdivides into week-sized packages (one
per calendar-week row touched), each scheduling the same Monday
8:30 AM email -- a month in one email would not be remembered.
Current week (Monday 8:30 already passed, week still ongoing):
send on the next poll instead of holding for a past Monday --
documented choice, Sean undecided on past weeks. A week already
finished gets NO reminder email at all (jury still out; the
planner extract/calendar record is probably enough) -- past-week
ink is extract/record only, never scheduled, never immediate.
Future week: hold in
state; the ordinary 2-minute poll checks due reminders and sends
when due. No extra daemon.

Cell geometry is measured from the page itself, never hardcoded:
day-cell dates come from hyperlink targets into the page map,
header words give column/row starts, printed grid lines give
monthly boundaries. Measured on the blank dailycal 2027
(examples/planners): weekly = 3 columns x 3 rows, Mon-Wed /
Thu-Sat / Sun + Notes spanning columns 2-3, cells ~125x185 pt;
monthly = 7 columns x 4-6 week rows, cells ~54x57 pt, Notes
columns below the grid. Monthly cells are much smaller writing
space, so handwriting there is smaller and TrOCR (384x384 squash,
line model) will read it worse than weekly cells; per-cell crops
keep each day separate, which is the mitigation available
without swapping engines. That is a documented limit, not a
claim of equal quality.

Re-touching a page before its Monday updates the scheduled
reminder (revision bump, latest OCR/extract wins per source
page) instead of duplicating it. Weekly + monthly ink for the
same week merge into one reminder. Baseline/flood guard are
upstream: first registration and template swap suppress
historical ink, so no reminders are scheduled from it.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pymupdf

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday",
            "Friday", "Saturday", "Sunday")
REMINDER_TIME = time(8, 30)


def reminder_timezone(env=None) -> ZoneInfo:
    env = os.environ if env is None else env
    name = (env.get("BPS_TIMEZONE") or "Europe/Berlin").strip()
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Europe/Berlin")


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def due_at(monday: date, tz: ZoneInfo | None = None) -> datetime:
    return datetime.combine(monday, REMINDER_TIME, tz or reminder_timezone())


@dataclass
class Cell:
    date: date | None  # None = the page's Notes cell/area
    rect: pymupdf.Rect
    label: str = ""
    text: str = ""
    lines: list = field(default_factory=list)

    @property
    def monday(self) -> date | None:
        return monday_of(self.date) if self.date else None


def _clusters(values: list[float], tol: float = 6.0) -> list[float]:
    out: list[float] = []
    for v in sorted(values):
        if not out or v - out[-1] > tol:
            out.append(v)
        else:
            out[-1] = (out[-1] + v) / 2
    return out


def _link_dates(page, page_map) -> list[tuple[pymupdf.Rect, date]]:
    """(link rect, target day date) for links into dated day pages."""
    out = []
    if page_map is None:
        return out
    for link in page.get_links():
        target = link.get("page")
        if target is None:
            continue
        info = page_map.pages.get(target)
        if info is not None and info.kind == "day" and info.date:
            out.append((pymupdf.Rect(link["from"]), info.date))
    return out


def weekly_cells(page, page_map=None) -> list[Cell]:
    """Day cells + Notes cell of a weekly page, geometry measured.

    Headers print as "4, Monday" at each cell's top-left; the
    header link targets that day's page (date authority). Days
    outside the planner year have no link target; their date is
    derived from a dated neighbour by weekday offset, never
    guessed from the printed day number alone.
    """
    words = page.get_text("words")
    headers = []  # (weekday, x0, y0)
    for i, w in enumerate(words):
        if w[4].rstrip(",").isdigit() and i + 1 < len(words):
            nxt = words[i + 1]
            if nxt[4] in WEEKDAYS and abs(nxt[1] - w[1]) < 4:
                headers.append((WEEKDAYS.index(nxt[4]), w[0], w[1]))
    if len(headers) < 4:
        return []
    links = _link_dates(page, page_map)
    col_starts = _clusters([h[1] for h in headers])
    row_starts = _clusters([h[2] for h in headers], tol=10)
    if len(col_starts) < 2 or len(row_starts) < 2:
        return []
    col_pitch = min(b - a for a, b in zip(col_starts, col_starts[1:]))
    row_pitch = min(b - a for a, b in zip(row_starts, row_starts[1:]))
    col_w = col_pitch - 8
    # Date anchor: any header whose link rect sits on the header.
    anchor = None  # (weekday, date)
    for weekday, x0, y0 in headers:
        for rect, d in links:
            if abs(rect.x0 - x0) < 6 and abs(rect.y0 - (y0 - 3)) < 8:
                anchor = (weekday, d)
                break
        if anchor:
            break
    cells = []
    for weekday, x0, y0 in sorted(headers, key=lambda h: h[0]):
        col = min(range(len(col_starts)),
                  key=lambda i: abs(col_starts[i] - x0))
        row = min(range(len(row_starts)),
                  key=lambda i: abs(row_starts[i] - y0))
        cx, cy = col_starts[col], row_starts[row] - 3
        rect = pymupdf.Rect(cx - 2, cy, cx + col_w,
                            cy + row_pitch - 4)
        d = None
        if anchor:
            d = anchor[1] + timedelta(days=weekday - anchor[0])
        cells.append(Cell(date=d, rect=rect, label=WEEKDAYS[weekday]))
    # Notes cell: printed "Notes" in the bottom row band, right
    # of the Sunday column. Spans to the last column's right edge.
    for w in words:
        if w[4].startswith("Notes") and w[1] > row_starts[-1] - 10 \
                and w[0] > col_starts[0] + col_pitch / 2:
            rect = pymupdf.Rect(w[0] - 2, w[1] - 3,
                                col_starts[-1] + col_w,
                                w[1] - 3 + row_pitch)
            cells.append(Cell(date=None, rect=rect, label="Notes"))
            break
    return cells


def monthly_cells(page, page_map=None) -> list[Cell]:
    """Day cells of a monthly page + Notes area below the grid.

    Weekday column headers + printed grid lines give boundaries;
    day-number link targets give each cell's date. Cells with no
    printed number (adjacent-month blanks) get their date from a
    dated cell in the same row by column offset.
    """
    words = page.get_text("words")
    headers = [(WEEKDAYS.index(w[4]), (w[0] + w[2]) / 2, w[1])
               for w in words if w[4] in WEEKDAYS]
    # Header row = the y band holding the most weekday headers.
    if len(headers) < 7:
        return []
    header_y = min((h[2] for h in headers),
                   key=lambda y: -sum(1 for h in headers
                                      if abs(h[2] - y) < 4))
    headers = [h for h in headers if abs(h[2] - header_y) < 4]
    if len(headers) < 7:
        return []
    headers.sort(key=lambda h: h[0])
    # Grid boundaries from printed vertical lines repeated down
    # the page; fall back to header-centre pitch.
    from collections import Counter
    vx = Counter()
    hy = Counter()
    for drawing in page.get_drawings():
        r = drawing["rect"]
        if r.height > 20 and r.width < 2:
            vx[round(r.x0, 1)] += 1
        if r.width > 100 and r.height < 2:
            hy[round(r.y0, 1)] += 1
    grid_x = sorted(x for x, n in vx.items() if n >= 3)
    # Keep the run of boundaries bracketing the weekday headers.
    grid_x = [x for x in grid_x
              if headers[0][1] - 60 < x < headers[-1][1] + 60]
    if len(grid_x) >= 8:
        # Drop the week-label column boundary if present (first
        # gap much narrower than the day pitch).
        gaps = [b - a for a, b in zip(grid_x, grid_x[1:])]
        pitch = sorted(gaps)[len(gaps) // 2]
        while len(grid_x) > 8 and gaps and gaps[0] < pitch * 0.7:
            grid_x.pop(0)
            gaps = [b - a for a, b in zip(grid_x, grid_x[1:])]
        col_bounds = grid_x[:8]
    else:
        pitch = (headers[-1][1] - headers[0][1]) / 6
        col_bounds = [headers[0][1] - pitch / 2 + i * pitch
                      for i in range(8)]
    if len(col_bounds) < 8:
        return []
    # Row boundaries: horizontal grid lines below the header,
    # spaced like week rows; the Notes heading ends the grid.
    notes_y = min((w[1] for w in words
                   if w[4].startswith("Notes") and w[1] > header_y + 40),
                  default=page.rect.y1)
    row_bounds = sorted(y for y in hy
                        if header_y + 5 < y < notes_y)
    # Collapse near-duplicates (double rules) keeping spacing.
    collapsed: list[float] = []
    for y in row_bounds:
        if not collapsed or y - collapsed[-1] > 20:
            collapsed.append(y)
    if len(collapsed) < 3:
        return []
    links = _link_dates(page, page_map)
    # Date per (row, col) from day-number links inside the cell.
    dated: dict[tuple[int, int], date] = {}
    for rect, d in links:
        cx, cy = (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2
        col = next((i for i in range(7)
                    if col_bounds[i] <= cx < col_bounds[i + 1]), None)
        row = next((i for i in range(len(collapsed) - 1)
                    if collapsed[i] <= cy < collapsed[i + 1]), None)
        if col is not None and row is not None:
            dated[(row, col)] = d
    cells = []
    for row in range(len(collapsed) - 1):
        row_dates = {c: d for (r, c), d in dated.items() if r == row}
        if not row_dates:
            continue
        anchor_col, anchor_date = sorted(row_dates.items())[0]
        for col in range(7):
            d = row_dates.get(col) or anchor_date + timedelta(
                days=col - anchor_col)
            rect = pymupdf.Rect(col_bounds[col], collapsed[row],
                                col_bounds[col + 1], collapsed[row + 1])
            cells.append(Cell(date=d, rect=rect,
                              label=WEEKDAYS[col]))
    if notes_y < page.rect.y1 - 20:
        # Printed Notes area is two columns; OCR each separately,
        # never one full-width crop (hard boundary rule).
        heads = sorted({round(w[0], 1) for w in words
                        if w[4].startswith("Notes")
                        and abs(w[1] - notes_y) < 4})
        bounds = heads + [col_bounds[-1]] if heads else \
            [col_bounds[0], col_bounds[-1]]
        for x0, x1 in zip(bounds, bounds[1:]):
            rect = pymupdf.Rect(x0 - 2, notes_y - 3, x1,
                                page.rect.y1 - 4)
            cells.append(Cell(date=None, rect=rect, label="Notes"))
    return cells


def _cell_ink(page, rect) -> bool:
    from .glyphs import stroke_rects
    return any(rect.x0 <= (r.x0 + r.x1) / 2 <= rect.x1
               and rect.y0 <= (r.y0 + r.y1) / 2 <= rect.y1
               for r in stroke_rects(page))


def read_planning_page(page, kind: str, page_map=None,
                       ocr_fn=None) -> list[dict]:
    """Week packages with ink from one weekly/monthly page.

    Returns [{monday, cells:[{date, weekday, text}], notes,
    source_kind}] -- only weeks with ink; empty cells omitted.
    OCR per day cell (structure_lines inside the cell rect);
    without an OCR fn the package still records which days have
    ink, text empty, extract carries the handwriting.
    """
    cells = (weekly_cells(page, page_map) if kind == "week"
             else monthly_cells(page, page_map))
    if not cells:
        return []
    # Enclosing box/circle overrides cell geometry: a sentence
    # may span the whole week ("vacation Aruba scuba") inside a
    # stroke around Mon-Fri; that is a multi-day event, title =
    # enclosed ink, not per-cell fragments.
    from .sections import detect_date_ranges
    ranges = detect_date_ranges(page, page_map, ocr_fn=ocr_fn)
    from .notes_ocr import render_markdown, structure_lines
    weeks: dict[date, dict] = {}
    notes_text = ""
    for cell in cells:
        # Hard boundary rule (Sean): never OCR the full width of
        # a week/month page; no sentence spans Mon-Fri cells.
        # A cell wider than 60% of the page is a geometry bug --
        # refuse its crop rather than reading across days.
        if cell.rect.width > page.rect.width * 0.6:
            continue
        if not _cell_ink(page, cell.rect):
            continue
        text = ""
        if ocr_fn is not None:
            try:
                lines = structure_lines(page, cell.rect, ocr_fn=ocr_fn)
                text = render_markdown(lines)
            except Exception:
                text = ""
        if cell.date is None:
            notes_text = (notes_text + "\n" + text).strip() \
                if notes_text and text else notes_text or text
            continue
        if any(r.start <= cell.date <= r.end and r.rect is not None
               and r.rect.x0 <= (cell.rect.x0 + cell.rect.x1) / 2 <= r.rect.x1
               and r.rect.y0 <= (cell.rect.y0 + cell.rect.y1) / 2 <= r.rect.y1
               for r in ranges):
            continue  # covered by enclosing-stroke event below
        pkg = weeks.setdefault(cell.monday, {
            "monday": cell.monday.isoformat(), "cells": [],
            "notes": "", "source_kind": kind, "ranges": []})
        pkg["cells"].append({
            "date": cell.date.isoformat(),
            "weekday": WEEKDAYS[cell.date.weekday()],
            "text": text})
    for rng in ranges:
        monday = monday_of(rng.start)
        pkg = weeks.setdefault(monday, {
            "monday": monday.isoformat(), "cells": [],
            "notes": "", "source_kind": kind, "ranges": []})
        pkg.setdefault("ranges", []).append({
            "start": rng.start.isoformat(), "end": rng.end.isoformat(),
            "title": rng.title, "contiguous": rng.contiguous})
    for pkg in weeks.values():
        pkg["cells"].sort(key=lambda c: c["date"])
        if notes_text:
            pkg["notes"] = notes_text
    return [weeks[m] for m in sorted(weeks)]


# --- scheduling in state -------------------------------------------------

def schedule_reminders(state, packages: list[dict], *,
                       extract_path=None, routes=None,
                       source_page: int | None = None,
                       output_prefix: str = "",
                       store_dir: Path | None = None,
                       range_ics_paths=None,
                       now: datetime | None = None) -> list[str]:
    """Merge week packages into state["planning_reminders"].

    Keyed by output prefix + Monday + route set, so weekly and
    monthly ink for the same week merge into ONE reminder and a
    re-touch before Monday revises it instead of duplicating.
    Extracts are copied into store_dir (when given) so the
    Monday email still has them after the outbox clears.
    Returns reminder keys touched.
    """
    root = getattr(state, "_root", state.data)
    reminders = root.setdefault("planning_reminders", {})
    routes = sorted(routes or ["personal"])
    now = now or datetime.now(reminder_timezone())
    keys = []
    for pkg in packages:
        monday = pkg["monday"]
        # Finished week: no email, extract/record only (above).
        if date.fromisoformat(monday) + timedelta(days=6) < now.date():
            continue
        key = f"{output_prefix}:{monday}:{','.join(routes)}" \
            if output_prefix else f"{monday}:{','.join(routes)}"
        entry = reminders.get(key) or {
            "monday": monday, "routes": routes, "cells": {},
            "notes": {}, "extracts": {}, "ranges": {},
            "range_ics": {}, "revision": 0,
            "sent_revision": 0, "created_at": now.isoformat()}
        entry["revision"] += 1
        entry["updated_at"] = now.isoformat()
        source = f"{pkg.get('source_kind', 'week')}:{source_page}"
        for cell in pkg["cells"]:
            # Latest reading per (source, day) wins; weekly and
            # monthly readings of the same day both show.
            entry["cells"][f"{source}:{cell['date']}"] = {
                **cell, "source": pkg.get("source_kind", "week")}
        if pkg.get("notes"):
            entry["notes"][source] = pkg["notes"]
        for rng in pkg.get("ranges") or []:
            entry.setdefault("ranges", {})[
                f"{source}:{rng['start']}:{rng['end']}"] = {
                **rng, "source": pkg.get("source_kind", "week")}
        for ics_path in range_ics_paths or []:
            stored_ics = str(ics_path)
            if store_dir is not None:
                dest_dir = Path(store_dir) / monday
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / Path(ics_path).name
                try:
                    if Path(ics_path).resolve() != dest.resolve():
                        shutil.copyfile(ics_path, dest)
                    stored_ics = str(dest)
                except OSError:
                    pass
            entry.setdefault("range_ics", {})[Path(ics_path).name] = stored_ics
        if extract_path is not None:
            stored = str(extract_path)
            if store_dir is not None:
                dest_dir = Path(store_dir) / monday
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / Path(extract_path).name
                try:
                    if Path(extract_path).resolve() != dest.resolve():
                        shutil.copyfile(extract_path, dest)
                    stored = str(dest)
                except OSError:
                    stored = str(extract_path)
            entry["extracts"][source] = stored
        reminders[key] = entry
        keys.append(key)
    return keys


def due_reminders(state, now: datetime | None = None) -> list[tuple[str, dict]]:
    """Reminders whose Monday 8:30 AM has passed and whose latest
    revision has not been sent. Current ongoing week therefore
    sends on the next poll; future weeks wait; finished weeks
    never send."""
    tz = reminder_timezone()
    now = now or datetime.now(tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    out = []
    root = getattr(state, "_root", state.data)
    for key, entry in (root.get("planning_reminders") or {}).items():
        if entry.get("sent_revision", 0) >= entry.get("revision", 0):
            continue
        monday = date.fromisoformat(entry["monday"])
        if monday + timedelta(days=6) < now.date():
            continue  # finished week: never reminder-email
        if now >= due_at(monday, tz):
            out.append((key, entry))
    return sorted(out, key=lambda kv: kv[1]["monday"])


def build_reminder_message(config, entry: dict, route: str):
    """Monday 8:30 AM week-ahead email for one reminder entry."""
    import html as _html
    from email.message import EmailMessage

    from .email_delivery import markdown_to_plain, windows_unique_name
    monday = date.fromisoformat(entry["monday"])
    sunday = monday + timedelta(days=6)
    iso = monday.isocalendar()
    subject = (f"[boox-planner-sync] Week {iso[1]} ahead - "
               f"{monday.isoformat()} to {sunday.isoformat()}")
    body = [f"Planning reminder for the week of {monday.isoformat()} "
            f"(Week {iso[1]}), from your weekly/monthly planner "
            f"pages. Route: {route}.", ""]
    cells = sorted(entry.get("cells", {}).values(),
                   key=lambda c: (c["date"], c.get("source", "")))
    by_date: dict[str, list] = {}
    for cell in cells:
        by_date.setdefault(cell["date"], []).append(cell)
    for offset in range(7):
        d = monday + timedelta(days=offset)
        body.append(f"== {WEEKDAYS[offset]} {d.isoformat()} ==")
        day_cells = by_date.get(d.isoformat()) or []
        if not day_cells:
            body.append("(nothing written)")
        for cell in day_cells:
            text = (cell.get("text") or "").strip()
            plain = markdown_to_plain(text) if text else ""
            source = cell.get("source", "")
            if plain:
                body.append(plain)
            else:
                body.append(f"(ink in the {source} view; no OCR "
                            "text - see extract)")
        body.append("")
    for source, notes in sorted((entry.get("notes") or {}).items()):
        if notes.strip():
            body += ["== Notes ==", markdown_to_plain(notes), ""]
    for rng in sorted((entry.get("ranges") or {}).values(),
                      key=lambda r: r["start"]):
        title = rng.get("title") or "Planner block"
        body += [f"== Multi-day event: {title} ==",
                 f"{rng['start']} to {rng['end']} (all-day, "
                 "boxed/circled on the planner; ICS attached).", ""]
    attachments = []
    taken: set[str] = set()
    for path in sorted(set((entry.get("range_ics") or {}).values())):
        attachments.append((Path(path),
                            windows_unique_name(Path(path).name, taken)))
    for path in sorted(set((entry.get("extracts") or {}).values())):
        attachments.append((Path(path),
                            windows_unique_name(Path(path).name, taken)))
    if attachments:
        body.append("Attached: " + ", ".join(n for _p, n in attachments)
                    + " (multi-day ICS + planner page extract).")
    uid = f"planner-week-{monday.isoformat()}@boox-planner-sync"
    body += ["", f"[boox-planner-sync] UID: {uid}"]
    msg = EmailMessage()
    msg["From"] = config.sender_for(route)
    msg["To"] = ", ".join(config.recipients_for(route))
    msg["Subject"] = subject
    msg["X-Boox-Planner-Sync"] = "1"
    msg["X-Planner-UID"] = uid
    msg["X-Planner-Route"] = route
    if config.email_folder and not config.work_only:
        msg["X-Planner-Folder"] = config.email_folder
    html_body = None
    if config.email_html:
        html_body = ('<html><body style="user-select:text;'
                     '-webkit-user-select:text"><pre>'
                     + _html.escape("\n".join(body))
                     + "</pre></body></html>")
    if config.email_plain:
        msg.set_content("\n".join(body) + "\n")
        if html_body is not None:
            msg.add_alternative(html_body, subtype="html")
    else:
        msg.set_content(html_body, subtype="html")
    for path, name in attachments:
        try:
            payload = path.read_bytes()
        except OSError:
            continue
        if name.endswith(".ics"):
            msg.add_attachment(payload, maintype="text",
                               subtype="calendar", filename=name,
                               params={"method": "REQUEST",
                                       "charset": "utf-8"})
        else:
            msg.add_attachment(payload, maintype="application",
                               subtype="pdf", filename=name)
    return msg


def send_due_reminders(state, config, smtp_factory=None,
                       now: datetime | None = None) -> int:
    """Send every due reminder; returns emails sent.

    Failure leaves sent_revision untouched, so the next poll
    retries (2-minute poll is the scheduler). Email disabled or
    no recipients: nothing sent, reminders stay queued.
    """
    if config is None or not config.enabled:
        return 0
    from .email_delivery import send_message
    sent = 0
    for _key, entry in due_reminders(state, now=now):
        ok_all = True
        for route in entry.get("routes") or ["personal"]:
            if not config.recipients_for(route):
                ok_all = False
                continue
            try:
                msg = build_reminder_message(config, entry, route)
                send_message(config, msg, smtp_factory=smtp_factory,
                             route=route)
                sent += 1
            except Exception as exc:
                ok_all = False
                print(f"planning reminder {entry['monday']} "
                      f"({route}) failed, retry next poll: {exc}")
        if ok_all:
            entry["sent_revision"] = entry["revision"]
            entry["sent_at"] = (now or datetime.now(
                reminder_timezone())).isoformat()
    return sent

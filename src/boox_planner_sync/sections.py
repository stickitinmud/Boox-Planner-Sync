"""Page types and sections beyond the day page.

The planner is not just day pages. Every page kind is recognised from
its printed text/links (never hardcoded page numbers):

- ``cover``        title page (year only)
- ``year``         12 month grids on one page
- ``quarter``      3 month grids
- ``month``        one month, weekday columns, week rows
- ``week``         one week, a cell per day
- ``day``          schedule + Top Priorities (see zones.py)
- ``reflect``      per-day: grateful-for / best-thing / daily-log zones
- ``notes``        per-day notes page
- ``notes-index``  numbered index (01-38, 39-76, ...); a title written
  beside number N belongs to the ``Note N`` page it links to
- ``note``         one numbered note page (``Note 87``)
- ``other``        anything unrecognised (refuse to guess semantics)

Date cells on year/quarter/month/week pages hyperlink to their day
page, so a cell's date is read from the link target's mapped date --
exact, no grid arithmetic. A box/circle stroke enclosing two or more
date cells is a multi-day range event.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import pymupdf

from .glyphs import stroke_rects
from .pagemap import MONTHS

CALENDAR_KINDS = ("year", "quarter", "month", "week")
_WEEKDAYS_FULL = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")
_MONTH_NAMES = {n for n in MONTHS if n.isascii() and len(n) >= 3}
_NOTE_HEAD = re.compile(r"\bNote\s+(\d+)\b")
_INDEX_HEAD = re.compile(r"(?:Notes\s+Index|Index\s+Notes)(?:\s+(\d+))?\b")
_REFLECT_SECTIONS = (
    ("grateful-for", re.compile(r"grateful\s+for", re.I)),
    ("best-thing", re.compile(r"best\s+thing\s+that\s+happened", re.I)),
    ("daily-log", re.compile(r"daily\s+log", re.I)),
)


def classify_page(text: str) -> tuple[str, dict] | None:
    """(kind, meta) for a non-day page from its printed text, or None."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    head = " ".join(lines[:4])
    words = {w.lower().strip(",") for w in re.findall(r"[A-Za-zÀ-ÿ]+", text)}
    months_present = words & _MONTH_NAMES
    year_m = re.search(r"\b(20\d{2})\b", head)
    year = int(year_m[1]) if year_m else None

    m = _INDEX_HEAD.search(head)
    if m and re.search(r"^\d{2}$", text, re.M):
        nums = [int(n) for n in re.findall(r"^(\d{2,3})$", text, re.M)]
        return "notes-index", {
            "year": year,
            "index": int(m[1]) if m[1] else 1,
            "note_from": min(nums) if nums else None,
            "note_to": max(nums) if nums else None,
        }
    m = _NOTE_HEAD.search(head)
    if m and ("index" in head.lower() or lines[0].lower().startswith("note ")):
        return "note", {"year": year, "note_number": int(m[1])}
    if len(lines) <= 2 and year:
        return "cover", {"year": year}
    # Calendar overviews. Week first: its cells are "d, Weekday".
    if re.search(r"\bWeek\s+\d+\b", head) and re.search(
        r"\d{1,2},\s*(Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday)", text
    ):
        wk = re.search(r"\bWeek\s+(\d+)\b", " ".join(lines[:5]))
        month = MONTHS.get(lines[2].lower()) if len(lines) > 2 else None
        return "week", {"year": year, "month": month, "week": int(wk[1]) if wk else None}
    if all(d in words for d in _WEEKDAYS_FULL) and re.search(r"Week\s+\d+", text):
        # Header: year / Qn / current month / neighbour month(s).
        month = MONTHS.get(lines[2].lower()) if len(lines) > 2 else None
        q = re.search(r"\bQ([1-4])\b", head)
        return "month", {"year": year, "month": month, "quarter": int(q[1]) if q else None}
    if len(months_present) >= 10:
        return "year", {"year": year}
    if len(months_present) >= 3:
        months = sorted(MONTHS[n] for n in months_present)
        return "quarter", {"year": year, "quarter": (months[0] - 1) // 3 + 1, "months": months}
    return None


_WRITTEN_ISO = re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")
_WRITTEN_SLASH = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
_WRITTEN_DOT = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b")
_WRITTEN_MONTH = re.compile(
    r"\b(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\s+(\d{1,2})"
    r"(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
    re.IGNORECASE,
)
_WRITTEN_DMONTH = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\.?\s+("
    + "|".join(sorted(MONTHS, key=len, reverse=True))
    + r")\s+(20\d{2})\b",
    re.IGNORECASE,
)


def _written_year(value: str) -> int:
    year = int(value)
    return 2000 + year if year < 100 else year


def parse_written_date(text: str | None) -> date | None:
    """Date written beside an index entry / on a note page, or None.

    Slash dates are month/day/year (``12/22/27``); dot dates are
    day.month.year (``22.12.27``). Invalid calendar dates are
    rejected, never guessed into a neighbouring day.
    """
    if not text:
        return None
    candidates: list[tuple[int, int, int]] = []
    m = _WRITTEN_ISO.search(text)
    if m:
        candidates.append((int(m[1]), int(m[2]), int(m[3])))
    m = _WRITTEN_SLASH.search(text)
    if m:
        candidates.append((_written_year(m[3]), int(m[1]), int(m[2])))
    m = _WRITTEN_DOT.search(text)
    if m:
        candidates.append((_written_year(m[3]), int(m[2]), int(m[1])))
    m = _WRITTEN_MONTH.search(text)
    if m:
        candidates.append((int(m[3]), MONTHS[m[1].lower()], int(m[2])))
    m = _WRITTEN_DMONTH.search(text)
    if m:
        candidates.append((int(m[3]), MONTHS[m[2].lower()], int(m[1])))
    for year, month, day in candidates:
        try:
            return date(year, month, day)
        except ValueError:
            continue
    return None


@dataclass
class DateCell:
    day: date
    rect: pymupdf.Rect

    @property
    def center(self) -> tuple[float, float]:
        return ((self.rect.x0 + self.rect.x1) / 2, (self.rect.y0 + self.rect.y1) / 2)


def date_cells(page: pymupdf.Page, page_map) -> list[DateCell]:
    """Date cells on a calendar page, dated via day-page link targets."""
    cells, seen = [], set()
    for link in page.get_links():
        target = link.get("page")
        if target is None:
            continue
        info = page_map.pages.get(target)
        if info is None or info.kind != "day" or info.date is None:
            continue
        rect = pymupdf.Rect(link["from"])
        key = (info.date, round(rect.x0), round(rect.y0))
        if key in seen:
            continue
        seen.add(key)
        cells.append(DateCell(day=info.date, rect=rect))
    return sorted(cells, key=lambda c: (c.rect.y0, c.rect.x0))


@dataclass
class DateRange:
    start: date
    end: date  # inclusive
    dates: list[date] = field(default_factory=list)
    contiguous: bool = True
    # Enclosed handwriting OCR'd as the event title (Sean,
    # 2026-12-25: box/circle around a period, sentence inside
    # e.g. "vacation Aruba scuba" spanning the week).
    title: str = ""
    rect: pymupdf.Rect | None = None

    def record(self, page: int, kind: str) -> dict:
        return {
            "page": page + 1,
            "page_kind": kind,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "dates": [d.isoformat() for d in self.dates],
            "contiguous": self.contiguous,
            "title": self.title,
        }


def _enclosed_title(page, box: pymupdf.Rect, ocr_fn) -> str:
    """OCR handwriting inside a box/circle, excluding the outline.

    Lines are clustered from enclosed strokes only; the enclosing
    stroke itself (near box-sized) never reaches the engine.
    """
    if ocr_fn is None:
        return ""
    try:
        from .glyphs import stroke_polylines
        from .notes_ocr import cluster_lines
        from .ocr import ocr_ink_rect_result
        pairs = [(r, pts) for r, pts in zip(
            stroke_rects(page), stroke_polylines(page))
            if box.x0 <= (r.x0 + r.x1) / 2 <= box.x1
            and box.y0 <= (r.y0 + r.y1) / 2 <= box.y1
            and not (r.width > box.width * 0.75
                     and r.height > box.height * 0.75)]
        if not pairs:
            return ""
        texts = []
        for line in cluster_lines([r for r, _ in pairs],
                                  [pts for _, pts in pairs]):
            crop = pymupdf.Rect(line.rects[0])
            for r in line.rects[1:]:
                crop |= r
            result = ocr_ink_rect_result(
                page, crop, ocr_fn=ocr_fn, only=list(line.rects))
            if result and result.text.strip():
                texts.append(result.text.strip())
        return " ".join(texts)
    except Exception:
        return ""


def detect_date_ranges(page: pymupdf.Page, page_map,
                       ocr_fn=None) -> list[DateRange]:
    """Box/circle strokes enclosing >=2 date cells -> multi-day ranges.

    A qualifying stroke is large relative to a cell and encloses cell
    centres. Enclosed dates need not be contiguous (a circle around
    two separate weekends is recorded as-is, flagged), but the event
    spans min..max. Duplicate ranges from double-drawn outlines dedupe.
    """
    cells = date_cells(page, page_map)
    if len(cells) < 2:
        return []
    ranges: dict[tuple[date, date], DateRange] = {}
    for rect in stroke_rects(page):
        if rect.width < 24 or rect.height < 12:
            continue
        inside = sorted(
            {
                c.day
                for c in cells
                if rect.x0 <= c.center[0] <= rect.x1 and rect.y0 <= c.center[1] <= rect.y1
            }
        )
        if len(inside) < 2:
            continue
        # A stroke enclosing most of the page is a scribble, not a range.
        if len(inside) > 62:
            continue
        start, end = inside[0], inside[-1]
        contiguous = inside == [start + timedelta(days=i) for i in range((end - start).days + 1)]
        ranges[(start, end)] = DateRange(
            start, end, inside, contiguous,
            title=_enclosed_title(page, rect, ocr_fn), rect=rect)
    return [ranges[k] for k in sorted(ranges)]


@dataclass
class Section:
    name: str
    rect: pymupdf.Rect

    def record(self, has_ink: bool) -> dict:
        return {"section": self.name, "has_ink": has_ink}


def reflect_sections(page: pymupdf.Page) -> list[Section]:
    """Grateful-for / best-thing / daily-log zones from printed headings.

    Each zone runs from its heading to the next heading (or page end).
    """
    heads: list[tuple[str, float]] = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            text = "".join(s["text"] for s in line.get("spans", [])).strip()
            for name, pat in _REFLECT_SECTIONS:
                if pat.search(text):
                    heads.append((name, line["bbox"][1]))
    heads.sort(key=lambda h: h[1])
    sections = []
    for i, (name, y0) in enumerate(heads):
        y1 = heads[i + 1][1] if i + 1 < len(heads) else page.rect.height
        sections.append(Section(name, pymupdf.Rect(0, y0, page.rect.width, y1)))
    return sections


def reflect_records(page: pymupdf.Page) -> list[dict]:
    rects = stroke_rects(page)
    out = []
    for sec in reflect_sections(page):
        has_ink = any(sec.rect.y0 <= (r.y0 + r.y1) / 2 < sec.rect.y1 for r in rects)
        out.append(sec.record(has_ink))
    return out


@dataclass
class IndexEntry:
    number: int
    index_page: int  # 0-based
    note_page: int | None  # 0-based target of the number's link
    title_rect: pymupdf.Rect  # writing line beside the number

    def record(
        self, has_title_ink: bool, title: str | None = None, entry_date: date | None = None
    ) -> dict:
        return {
            "note_number": self.number,
            "index_page": self.index_page + 1,
            "note_page": self.note_page + 1 if self.note_page is not None else None,
            "has_title_ink": has_title_ink,
            "title": title,
            "date": entry_date.isoformat() if entry_date else None,
        }


def index_entries(page: pymupdf.Page, page_index: int) -> list[IndexEntry]:
    """Numbered index rows; note page from each number's hyperlink."""
    links = {}
    for link in page.get_links():
        if link.get("page") is not None:
            r = pymupdf.Rect(link["from"])
            links[(round(r.x0), round(r.y0))] = link["page"]
    entries = []
    for x0, y0, x1, y1, word, *_ in page.get_text("words"):
        if not re.fullmatch(r"\d{2,3}", word) or x0 > 80 or y0 < 28:
            continue
        target = next(
            (t for (lx, ly), t in links.items() if abs(lx - x0) <= 2 and abs(ly - y0) <= 4),
            None,
        )
        entries.append(
            IndexEntry(
                number=int(word),
                index_page=page_index,
                note_page=target,
                title_rect=pymupdf.Rect(x1 + 4, y0 - 3, page.rect.width - 8, y1 + 3),
            )
        )
    return sorted(entries, key=lambda e: e.number)


def index_records(page: pymupdf.Page, page_index: int, ocr_fn=None) -> list[dict]:
    """Index entries that carry title ink, linked to their note page.

    With *ocr_fn* the title line is read and a written date beside
    the entry (``6  ... 12/22/27``) dates that entry; without OCR
    (or no date in the title) the entry stays undated -- it is
    never attributed to the sync date as if that were its date.
    """
    rects = stroke_rects(page)
    out = []
    for entry in index_entries(page, page_index):
        has_ink = any(
            entry.title_rect.x0 <= (r.x0 + r.x1) / 2 <= entry.title_rect.x1
            and entry.title_rect.y0 <= (r.y0 + r.y1) / 2 <= entry.title_rect.y1
            for r in rects
        )
        if has_ink:
            title = None
            if ocr_fn is not None:
                from .ocr import ocr_rect

                title = ocr_rect(page, entry.title_rect, ocr_fn=ocr_fn)
            record = entry.record(True, title=title, entry_date=parse_written_date(title))
            from .provenance import stroke_timestamp

            stamp = stroke_timestamp(page, rect=entry.title_rect)
            record["stroke_date"] = stamp.date().isoformat() if stamp else None
            out.append(record)
    return out

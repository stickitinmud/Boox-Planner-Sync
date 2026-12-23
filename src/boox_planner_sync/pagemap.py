"""Derive a page -> (date, type) map from a planner PDF itself.

No page numbers are hardcoded. Day pages are found via the printed date in
the text layer; notes/reflect pages are found via the hyperlink destinations
on each day page (plus the heading on the target page). This is what makes
planner variants hot-swappable: a different variant/year produces a
different map, derived and validated the same way.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

import pymupdf

# Bump whenever derive_planner_profile() gains/changes fields so
# cached profiles in state re-derive instead of serving stale shape.
# v2: hour_rows (median row map over all day pages).
PROFILE_VERSION = 2

# Bump when page classification gains new layouts/kinds. Also
# versions the folder-mode ignored-nonplanner marker: a file
# ignored by an older classifier is retried once after an upgrade
# instead of staying ignored until its etag changes.
PAGEMAP_VERSION = "pagemap-v5"

MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    # German month names (planner variants may be localised)
    "januar": 1,
    "februar": 2,
    "märz": 3,
    "maerz": 3,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "oktober": 10,
    "dezember": 12,
}

_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DMY = re.compile(r"\b(\d{1,2})\.?\s+(" + "|".join(MONTHS) + r")\s+(20\d{2})\b", re.IGNORECASE)
_MDY = re.compile(
    r"\b(" + "|".join(MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
    re.IGNORECASE,
)

# Heading words that classify a linked page. Order matters: check reflect
# before notes so "Reflection notes" is not misread.
_TYPE_WORDS = [
    ("reflect", ("reflect", "reflection", "journal")),
    ("notes", ("notes", "note", "meeting")),
]


class PageMapError(ValueError):
    """Raised when a planner cannot be mapped confidently."""


@dataclass
class PageInfo:
    page: int  # 0-based
    date: date | None
    kind: str  # day|notes|reflect|cover|year|quarter|month|week|
    #            notes-index|note|other (see sections.py)
    meta: dict = field(default_factory=dict)  # year/quarter/month/week/note_number...


@dataclass
class PageMap:
    fingerprint: str
    pages: dict[int, PageInfo] = field(default_factory=dict)

    def by_date(self, d: date) -> list[PageInfo]:
        order = {"day": 0, "notes": 1, "reflect": 2, "other": 3}
        return sorted(
            (p for p in self.pages.values() if p.date == d),
            key=lambda p: (order.get(p.kind, 9), p.page),
        )

    def dates(self) -> list[date]:
        return sorted({p.date for p in self.pages.values() if p.date})

    def to_json(self) -> dict:
        return {
            "fingerprint": self.fingerprint,
            "pages": {
                str(p.page): {
                    "date": p.date.isoformat() if p.date else None,
                    "kind": p.kind,
                    "meta": p.meta,
                }
                for p in self.pages.values()
            },
        }

    @classmethod
    def from_json(cls, data: dict) -> PageMap:
        pages = {}
        for num, info in data["pages"].items():
            pages[int(num)] = PageInfo(
                page=int(num),
                date=date.fromisoformat(info["date"]) if info["date"] else None,
                kind=info["kind"],
                meta=info.get("meta") or {},
            )
        return cls(fingerprint=data["fingerprint"], pages=pages)


def parse_date(text: str) -> date | None:
    """First plausible full date in *text*, or None."""
    m = _ISO.search(text)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    m = _DMY.search(text)
    if m:
        try:
            return date(int(m[3]), MONTHS[m[2].lower()], int(m[1]))
        except ValueError:
            return None
    m = _MDY.search(text)
    if m:
        try:
            return date(int(m[3]), MONTHS[m[1].lower()], int(m[2]))
        except ValueError:
            return None
    return None


_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_HEADER = re.compile(
    r"^(20\d{2})\n(?:Q[1-4]\n)?(" + "|".join(MONTHS) + r")\n(?:Week \d+\n)?"
    r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday),\s*(\d{1,2})\n"
    r"(?:[A-Z][a-z]{2}, \d{1,2}\n){0,2}"
    r"(schedule|reflect|notes)g?\b",
    re.IGNORECASE | re.MULTILINE,
)


def _parse_header(text: str):
    """LaTeX planner header: year / month / Week n / Weekday, d / Kind.

    Returns (date, kind) with kind day|notes|reflect, validated against
    the printed weekday, or None.
    """
    m = _HEADER.search(text)
    if not m:
        return None
    try:
        d = date(int(m[1]), MONTHS[m[2].lower()], int(m[4]))
    except ValueError:
        return None
    if d.weekday() != _WEEKDAYS[m[3].lower()]:
        return None
    kind = {"schedule": "day", "reflect": "reflect", "notes": "notes"}[m[5].lower()]
    return d, kind


# Months-on-side (MOS) variants -- e.g.
# rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf -- print no
# breadcrumb and no year on day/reflect/notes pages. The heading is
# a big day number, the weekday, and the month:
#
#     12
#     Tuesday
#     January
#     Calendar | To Do | Notes      (side month/quarter tabs follow)
#
# Kind comes from the body: Schedule + Top priorities = day,
# grateful-for/best-thing/daily-log = reflect, neither = the blank
# daily-notes page. The year is printed only on the title/annual
# pages, so it is inferred once for the whole document and every
# heading is validated against its printed weekday.
_MOS_HEAD = re.compile(
    r"(?:^|\n)\s*[<\u27e8]?\s*(\d{1,2})\s*[>\u27e9]?\s*\n"
    r"\s*(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s*\n"
    r"\s*(" + "|".join(MONTHS) + r")\b",
    re.IGNORECASE,
)
_MOS_REFLECT = re.compile(
    r"grateful|best\s+thing|daily\s+log|\bgoals\b", re.IGNORECASE
)
# Day-page body signals. Any one suffices: the printed headings pick
# up appended icon glyphs in the text layer ("Scheduleg",
# "Top prioritiesQ" in the breadcrumb variant), and on the last day
# of the year a heading can merge with a neighbouring glyph so a
# strict word-boundary match fails for that one page. Requiring
# Schedule AND Top priorities misclassified 2027-12-31's day page
# as notes, colliding with its real notes page. A blank notes page
# and a reflect page carry none of these signals.
_MOS_DAY = re.compile(r"schedule|top\s+priorities", re.IGNORECASE)
_MOS_HOUR = re.compile(r"\b\d{1,2}\s*(?:AM|PM)\b|\b(?:[01]?\d|2[0-3]):00\b")


def _mos_candidate(text: str) -> tuple[int, int, int, str] | None:
    """(day, month, weekday, kind) from a MOS heading, or None."""
    m = _MOS_HEAD.search(text[:900])
    if not m:
        return None
    day, weekday, month = int(m[1]), _WEEKDAYS[m[2].lower()], MONTHS[m[3].lower()]
    if not 1 <= day <= 31:
        return None
    if _MOS_DAY.search(text) or len(_MOS_HOUR.findall(text)) >= 3:
        kind = "day"
    elif _MOS_REFLECT.search(text):
        kind = "reflect"
    else:
        kind = "notes"
    return day, month, weekday, kind


def _mos_pages(texts: list[str]) -> dict[int, tuple[date, str]]:
    """{page: (date, kind)} for MOS day/reflect/notes pages.

    Year inference: the title/annual pages print the year alone, so
    the most common 20xx token in the opening pages wins; failing
    that, the year whose weekdays match the printed headings. A
    heading whose weekday does not match the inferred year is
    dropped, never guessed.
    """
    candidates = {
        i: cand for i, text in enumerate(texts) if (cand := _mos_candidate(text)) is not None
    }
    if not candidates:
        return {}
    years = Counter(
        int(y) for text in texts[:12] for y in re.findall(r"\b(20\d{2})\b", text)
    )
    if years:
        year = years.most_common(1)[0][0]
    else:

        def matches(candidate_year: int) -> int:
            count = 0
            for day, month, weekday, _kind in candidates.values():
                try:
                    count += date(candidate_year, month, day).weekday() == weekday
                except ValueError:
                    pass
            return count

        year = max(range(2015, 2041), key=matches)
        if matches(year) < len(candidates) * 0.9:
            return {}
    out: dict[int, tuple[date, str]] = {}
    for i, (day, month, weekday, kind) in candidates.items():
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if d.weekday() == weekday:
            out[i] = (d, kind)
    return out


def _classify(heading_text: str) -> str | None:
    low = heading_text.lower()
    for kind, words in _TYPE_WORDS:
        if any(re.search(rf"\b{w}\b", low) for w in words):
            return kind
    return None


def planner_fingerprint(doc: pymupdf.Document) -> str:
    """Template-stable identity: page texts + link structure.

    Handwriting annotations do not affect text or links, so the fingerprint
    stays constant as a planner fills up, and changes when the user swaps
    to a different planner variant/year.
    """
    h = hashlib.sha256()
    h.update(PAGEMAP_VERSION.encode())  # bump when classification gains new kinds
    h.update(str(doc.page_count).encode())
    for page in doc:
        h.update(hashlib.sha256(page.get_text().encode()).digest())
        for link in page.get_links():
            h.update(f"{link.get('page')}:{link.get('kind')};".encode())
    return h.hexdigest()


def _resolve_header_duplicates(
    candidates: dict[int, tuple[date, str]],
) -> dict[int, tuple[date, str]]:
    """Resolve duplicated (date, kind) header pages instead of
    refusing the whole planner.

    A single page whose body signals fail to extract (seen on
    2027-12-31 in MOS variants: its day page classified as notes,
    colliding with the real notes page) must not get the file
    ignored as a non-planner. Sections are contiguous page blocks,
    so when a date has a duplicated kind and is missing a kind that
    most other dates have, the duplicated pages are assigned to
    [duplicated kind + missing kinds] in page order, with the kinds
    ordered by their section's median page across unambiguous
    dates. Pages beyond that keep the duplicated kind: multiple
    notes pages per day are a legitimate template option
    (``pages_per_day``), and their date attribution is still exact.
    """
    by_date: dict[date, list[tuple[int, str]]] = {}
    for i, (d, kind) in candidates.items():
        by_date.setdefault(d, []).append((i, kind))
    if not any(
        len(kinds) != len(set(kinds))
        for kinds in ([k for _i, k in v] for v in by_date.values())
    ):
        return candidates
    # Kinds most dates have; a kind absent from the template
    # (e.g. no reflect section) is never invented for one date.
    kind_dates = Counter(
        kind for v in by_date.values() for kind in {k for _i, k in v}
    )
    expected = {
        kind
        for kind, count in kind_dates.items()
        if count * 2 >= len(by_date)
    }
    # Section position per kind from dates where it is unambiguous.
    section_pages: dict[str, list[int]] = {}
    for v in by_date.values():
        counts = Counter(k for _i, k in v)
        for i, kind in v:
            if counts[kind] == 1:
                section_pages.setdefault(kind, []).append(i)

    def section_rank(kind: str) -> float:
        pages = sorted(section_pages.get(kind, []))
        if not pages:
            return float("inf")
        mid = len(pages) // 2
        return pages[mid] if len(pages) % 2 else (pages[mid - 1] + pages[mid]) / 2

    resolved = dict(candidates)
    for d, entries in by_date.items():
        counts = Counter(k for _i, k in entries)
        present = {k for _i, k in entries}
        missing = sorted(expected - present, key=section_rank)
        for kind, count in counts.items():
            if count < 2:
                continue
            dup_pages = sorted(i for i, k in entries if k == kind)
            targets = sorted([kind, *missing], key=section_rank)
            for page, target in zip(dup_pages, targets, strict=False):
                resolved[page] = (d, target)
            missing = []
    return resolved


def derive_page_map(doc: pymupdf.Document) -> PageMap:
    """Build and validate the page map for an opened planner document."""
    texts = [page.get_text() for page in doc]
    pages: dict[int, PageInfo] = {
        i: PageInfo(page=i, date=None, kind="other") for i in range(doc.page_count)
    }

    # 0. Numbered-notes section first: notes-index / Note N pages
    #    are undated by definition. Their printed breadcrumb/link
    #    text repeats dates and the word "Notes", which must never
    #    classify them as a dated notes page (that collision is how
    #    a planner gets ignored as a non-planner). Ink on Note 1-4
    #    etc. then processes as numbered-note pages, not a date.
    from .sections import classify_page

    section_pages: dict[int, tuple[str, dict]] = {}
    for i, text in enumerate(texts):
        found = classify_page(text)
        if found is not None and found[0] in ("notes-index", "note"):
            section_pages[i] = found

    # 1. Day pages: printed date in the text layer. A page whose heading is
    #    notes/reflect is not a day page even if it repeats the date.
    day_pages: dict[date, int] = {}
    mos = _mos_pages(texts)
    headers = _resolve_header_duplicates(
        {
            i: header
            for i, text in enumerate(texts)
            if i not in section_pages
            and (header := _parse_header(text) or mos.get(i)) is not None
        }
    )
    for i, (d, kind) in headers.items():
        pages[i] = PageInfo(page=i, date=d, kind=kind)
        if kind == "day" and d not in day_pages:
            day_pages[d] = i
    for i, text in enumerate(texts):
        if i in headers or i in section_pages:
            continue
        first_lines = "\n".join(text.splitlines()[:3])
        if _classify(first_lines) in ("notes", "reflect"):
            continue
        d = parse_date(text)
        if d is None:
            continue
        if d in day_pages:
            # Duplicate dated page (e.g. Dec 31 day page 436 plus a
            # later page repeating its date): keep the first, leave
            # the duplicate to section classification. Never refuse
            # the whole planner over one duplicated date.
            continue
        day_pages[d] = i
        pages[i] = PageInfo(page=i, date=d, kind="day")

    if not day_pages:
        raise PageMapError("no dated day pages found; is this a planner PDF?")

    # 2. Notes/reflect pages: hyperlink targets of day pages, classified by
    #    the heading on the target page.
    for d, day_idx in day_pages.items():
        for link in doc[day_idx].get_links():
            target = link.get("page")
            if (
                target is None
                or target == day_idx
                or target in day_pages.values()
                or target in section_pages
            ):
                continue
            if pages[target].date is not None:
                continue
            heading = "\n".join(texts[target].splitlines()[:3])
            if "index" in heading.lower():
                continue
            kind = _classify(heading)
            if kind is None:
                continue
            existing = pages[target]
            if existing.date is not None and existing.date != d:
                continue  # first link wins; duplicate tolerated
            pages[target] = PageInfo(page=target, date=d, kind=kind)

    # 3. Everything else: cover/year/quarter/month/week overviews,
    #    notes index and numbered note pages, from printed headings.
    for i, text in enumerate(texts):
        if pages[i].kind != "other":
            continue
        found = classify_page(text)
        if found is not None:
            kind, meta = found
            pages[i] = PageInfo(page=i, date=None, kind=kind, meta=meta)

    return PageMap(fingerprint=planner_fingerprint(doc), pages=pages)


# Weekday vocabulary for week-start inference (Monday=0 .. Sunday=6).
# Full names, common abbreviations, and German names/abbreviations for
# localised variants. Single letters are deliberately absent: mini
# calendars print them, and one letter cannot identify a weekday order.
_WEEKDAY_WORDS = {
    name: i
    for i, name in enumerate(
        ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    )
}
_WEEKDAY_WORDS.update(
    {
        "mon": 0,
        "tue": 1,
        "tues": 1,
        "wed": 2,
        "thu": 3,
        "thur": 3,
        "thurs": 3,
        "fri": 4,
        "sat": 5,
        "sun": 6,
        "montag": 0,
        "dienstag": 1,
        "mittwoch": 2,
        "donnerstag": 3,
        "freitag": 4,
        "samstag": 5,
        "sonnabend": 5,
        "sonntag": 6,
        "mo": 0,
        "di": 1,
        "mi": 2,
        "do": 3,
        "fr": 4,
        "sa": 5,
        "so": 6,
    }
)


def _weekday_tokens(page: pymupdf.Page) -> list[tuple[int, float, float, float]]:
    """(weekday, x0, y0, y1) for every weekday word on *page*."""
    tokens = []
    for x0, y0, _x1, y1, word, *_ in page.get_text("words"):
        idx = _WEEKDAY_WORDS.get(word.strip(".,;:()[]{}").lower())
        if idx is not None:
            tokens.append((idx, x0, y0, y1))
    return tokens


def _weekday_rows(tokens: list[tuple[int, float, float, float]]) -> list[list]:
    """Tokens clustered into printed rows (top to bottom, left to right)."""
    rows: list[list] = []
    for token in sorted(tokens, key=lambda t: (t[2], t[1])):
        if rows and token[2] - rows[-1][0][2] <= max(3.0, 0.5 * (token[3] - token[2])):
            rows[-1].append(token)
        else:
            rows.append([token])
    return [sorted(row, key=lambda t: t[1]) for row in rows]


def _is_consecutive(seq: list[int]) -> bool:
    return all(b == (a + 1) % 7 for a, b in zip(seq, seq[1:], strict=False))


def _longest_consecutive_run(seq: list[int]) -> tuple[int, int | None]:
    """(length, first weekday) of the longest +1 (mod 7) run in *seq*."""
    best_length, best_start, run_start = 0, None, 0
    for i, weekday in enumerate(seq):
        if i and weekday != (seq[i - 1] + 1) % 7:
            run_start = i
        if i - run_start + 1 > best_length:
            best_length, best_start = i - run_start + 1, seq[run_start]
    return best_length, best_start


def _page_week_start(page: pymupdf.Page) -> int | None:
    """First weekday of the week as printed on one week/month page.

    A weekday header row (month view: the column headings in x order)
    wins when a row holds at least four distinct weekdays in
    consecutive order; the fullest, then topmost, such row is the
    header. Otherwise (week view: day cells in a grid or list) the
    weekday sequence in positional (row, then column) and extraction
    order must agree on a consecutive run of at least four. Anything
    else is ambiguous and returns None rather than guessing.
    """
    tokens = _weekday_tokens(page)
    if not tokens:
        return None
    rows = _weekday_rows(tokens)
    candidates = []
    for row in rows:
        order: list[int] = []
        for idx, *_ in row:
            if idx not in order:
                order.append(idx)
        if len(order) >= 4 and _is_consecutive(order):
            candidates.append((len(order), row[0][2], order[0]))
    if candidates:
        candidates.sort(key=lambda c: (-c[0], c[1]))
        return candidates[0][2]
    votes = set()
    for seq in (
        [idx for row in rows for idx, *_ in row],  # positional order
        [idx for idx, *_ in tokens],  # text extraction order
    ):
        length, start = _longest_consecutive_run(seq)
        if length >= 4:
            votes.add(start)
    return votes.pop() if len(votes) == 1 else None


def _infer_week_start(doc: pymupdf.Document, page_map: PageMap) -> str:
    """``monday``/``sunday`` from weekday order on week/month pages.

    Every week/month page that yields an order must agree, and the
    agreed first weekday must be Monday or Sunday; no evidence, a
    conflict, or another first weekday all record ``unknown``.
    """
    votes = {
        vote
        for info in page_map.pages.values()
        if info.kind in ("week", "month")
        for vote in [_page_week_start(doc[info.page])]
        if vote is not None
    }
    if votes == {0}:
        return "monday"
    if votes == {6}:
        return "sunday"
    return "unknown"


def derive_planner_profile(doc: pymupdf.Document, page_map: PageMap | None = None) -> dict:
    """Auto-derived profile of one planner file; no layout hardcoded.

    Records page count and size(s), day count and date range, the hour
    range printed on a sample day page (the first day page carrying
    time labels), the week start inferred from weekday order on
    week/month pages, and the zones present across a representative
    page of each page kind (the sample day page for the day kind).
    The dict is JSON-ready for the manifest and state file.
    """
    if page_map is None:
        page_map = derive_page_map(doc)
    from .glyphs import derive_hour_row_map, hour_rows_from_map, parse_time_labels
    from .zones import ZONE_NAMES, derive_zones

    sizes = Counter((round(page.rect.width, 1), round(page.rect.height, 1)) for page in doc)
    page_sizes = [
        {"width": width, "height": height, "count": count}
        for (width, height), count in sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    day_pages = sorted(
        (p for p in page_map.pages.values() if p.kind == "day"), key=lambda p: p.page
    )
    # Exact row map from every day page (median geometry), cached
    # in the profile and used as fallback when a page's own labels
    # are missing/obscured.
    hour_rows = derive_hour_row_map(doc, [info.page for info in day_pages])
    sample, rows = None, hour_rows_from_map(hour_rows)
    for info in day_pages:
        if parse_time_labels(doc[info.page]):
            sample = info
            break
    if sample is None and day_pages:
        sample = day_pages[0]
    hour_range = (
        {
            "start": rows[0].display,
            "end": rows[-1].display,
            "start_hour": rows[0].hour,
            "end_hour": rows[-1].hour,
        }
        if rows
        else None
    )

    representatives: dict[str, PageInfo] = {}
    for info in sorted(page_map.pages.values(), key=lambda p: p.page):
        representatives.setdefault(info.kind, info)
    if sample is not None:
        representatives["day"] = sample
    zones: set[str] = set()
    for kind, info in representatives.items():
        zones.update(zone.name for zone in derive_zones(doc[info.page], kind).zones)

    dates = page_map.dates()
    return {
        "profile_version": PROFILE_VERSION,
        "fingerprint": page_map.fingerprint,
        "page_count": doc.page_count,
        "page_size": (
            {"width": page_sizes[0]["width"], "height": page_sizes[0]["height"]}
            if page_sizes
            else None
        ),
        "page_sizes": page_sizes,
        "day_count": len(day_pages),
        "date_range": (
            {"start": dates[0].isoformat(), "end": dates[-1].isoformat()} if dates else None
        ),
        "sample_day_page": sample.page + 1 if sample is not None else None,
        "sample_date": sample.date.isoformat() if sample is not None and sample.date else None,
        "hour_range": hour_range,
        "hour_rows": hour_rows,
        "week_start": _infer_week_start(doc, page_map),
        "zones": [z for z in ZONE_NAMES if z in zones] + sorted(zones - set(ZONE_NAMES)),
        "page_kinds": dict(sorted(Counter(p.kind for p in page_map.pages.values()).items())),
    }

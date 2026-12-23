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
from dataclasses import dataclass, field
from datetime import date

import pymupdf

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
    h.update(b"pagemap-v2")  # bump when classification gains new kinds
    h.update(str(doc.page_count).encode())
    for page in doc:
        h.update(hashlib.sha256(page.get_text().encode()).digest())
        for link in page.get_links():
            h.update(f"{link.get('page')}:{link.get('kind')};".encode())
    return h.hexdigest()


def derive_page_map(doc: pymupdf.Document) -> PageMap:
    """Build and validate the page map for an opened planner document."""
    texts = [page.get_text() for page in doc]
    pages: dict[int, PageInfo] = {
        i: PageInfo(page=i, date=None, kind="other") for i in range(doc.page_count)
    }

    # 1. Day pages: printed date in the text layer. A page whose heading is
    #    notes/reflect is not a day page even if it repeats the date.
    day_pages: dict[date, int] = {}
    seen: dict[tuple[date, str], int] = {}
    for i, text in enumerate(texts):
        header = _parse_header(text)
        if header is not None:
            d, kind = header
            if (d, kind) in seen:
                raise PageMapError(
                    f"{kind} page for {d} appears twice "
                    f"({seen[(d, kind)] + 1} and {i + 1}); refusing to guess"
                )
            seen[(d, kind)] = i
            pages[i] = PageInfo(page=i, date=d, kind=kind)
            if kind == "day":
                day_pages[d] = i
            continue
        first_lines = "\n".join(text.splitlines()[:3])
        if _classify(first_lines) in ("notes", "reflect"):
            continue
        d = parse_date(text)
        if d is None:
            continue
        if d in day_pages:
            raise PageMapError(
                f"date {d} appears on two day pages "
                f"({day_pages[d] + 1} and {i + 1}); refusing to guess"
            )
        day_pages[d] = i
        pages[i] = PageInfo(page=i, date=d, kind="day")

    if not day_pages:
        raise PageMapError("no dated day pages found; is this a planner PDF?")

    # 2. Notes/reflect pages: hyperlink targets of day pages, classified by
    #    the heading on the target page.
    for d, day_idx in day_pages.items():
        for link in doc[day_idx].get_links():
            target = link.get("page")
            if target is None or target == day_idx or target in day_pages.values():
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
                raise PageMapError(
                    f"page {target + 1} is linked as {kind} from two dates "
                    f"({existing.date} and {d}); refusing to guess"
                )
            pages[target] = PageInfo(page=target, date=d, kind=kind)

    # 3. Everything else: cover/year/quarter/month/week overviews,
    #    notes index and numbered note pages, from printed headings.
    from .sections import classify_page

    for i, text in enumerate(texts):
        if pages[i].kind != "other":
            continue
        found = classify_page(text)
        if found is not None:
            kind, meta = found
            pages[i] = PageInfo(page=i, date=None, kind=kind, meta=meta)

    return PageMap(fingerprint=planner_fingerprint(doc), pages=pages)

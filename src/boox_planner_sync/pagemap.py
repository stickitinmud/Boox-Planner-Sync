"""Derive a page -> (date, type) map from a planner PDF itself.

Hyperlink graph is primary, text is fallback. No page numbers are
hardcoded: a page carrying "More" + "Reflect" + "All notes" links
is a daily page whatever its heading text says, "More" targets are
that day's notes page, "Reflect" targets its reflect page, and
"All notes" targets the shared notes index (never day-bound).
Catalog anchors (year / Qn / month / Week n / Notes Index / Note N
/ index numbers) classify their targets. Printed headings/dates
only seed day dates and classify pages the link graph does not
reach. This is what makes planner variants hot-swappable, and it
prevents the Dec 31 error: daily p.436 misread as notes colliding
with the true More page p.1166, with index/notes pp.1167+ then
inheriting Dec 31. Nothing after the last dated page inherits
its date; general/indexed notes at the end are undated.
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
PAGEMAP_VERSION = "pagemap-v7-reflect-positional"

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

    # Catalog kind names for the meta table of contents.
    _TOC_KINDS = {
        "cover": "title",
        "year": "annual",
        "quarter": "quarterly",
        "month": "monthly",
        "week": "weekly",
        "day": "daily",
        "reflect": "daily_reflect",
        "notes": "daily_notes_more",
        "notes-index": "notes_index",
        "note": "indexed_notes_undated",
        "other": "other",
    }

    def meta_toc(self, filename: str | None = None) -> dict:
        """Meta table of contents: sections, catalog, per-day map.

        Page numbers 1-based. Reproduces catalog/dailycal-2027-map
        shape generically from the derived map (no hardcoded pages).
        """
        ordered = [self.pages[i] for i in sorted(self.pages)]
        sections = []
        for info in ordered:
            kind = self._TOC_KINDS.get(info.kind, info.kind)
            if sections and sections[-1]["kind"] == kind and sections[-1]["pages"][1] == info.page:
                sections[-1]["pages"][1] = info.page + 1
                sections[-1]["count"] += 1
            else:
                sections.append(
                    {"kind": kind, "pages": [info.page + 1, info.page + 1], "count": 1}
                )
        days = []
        for d in self.dates():
            by_kind = {}
            for info in self.by_date(d):
                by_kind.setdefault(info.kind, []).append(info.page + 1)
            if "day" not in by_kind:
                continue
            entry = {
                "date": d.isoformat(),
                "weekday": d.strftime("%A"),
                "daily_page": by_kind["day"][0],
            }
            if by_kind.get("reflect"):
                entry["reflect_page"] = by_kind["reflect"][0]
            if by_kind.get("notes"):
                entry["more_notes_page"] = by_kind["notes"][0]
            all_notes = self.pages[by_kind["day"][0] - 1].meta.get("all_notes_page")
            if all_notes:
                entry["all_notes_page"] = all_notes
            days.append(entry)

        def catalog(kind, key):
            out = []
            for info in ordered:
                if info.kind == kind and info.meta.get(key) is not None:
                    out.append({key: info.meta[key], "page": info.page + 1})
            return sorted(out, key=lambda e: e[key])

        index_pages = [p.page + 1 for p in ordered if p.kind == "notes-index"]
        note_pages = [p for p in ordered if p.kind == "note"]
        years = [p.meta["year"] for p in ordered if p.meta.get("year")]
        for section in sections:
            if section["kind"] == "annual" and years:
                section["period"] = str(Counter(years).most_common(1)[0][0])
        toc = {
            "file": filename,
            "pages": len(ordered),
            "year": Counter(years).most_common(1)[0][0] if years else None,
            "sections": sections,
            "quarters": catalog("quarter", "quarter"),
            "months": catalog("month", "month"),
            "weeks": catalog("week", "week"),
            "days": days,
            "notes_index": [
                {
                    "page": p.page + 1,
                    "index": p.meta.get("index"),
                    "note_from": p.meta.get("note_from"),
                    "note_to": p.meta.get("note_to"),
                }
                for p in ordered
                if p.kind == "notes-index"
            ],
            "indexed_notes": {
                "count": len(note_pages),
                "pages": [note_pages[0].page + 1, note_pages[-1].page + 1]
                if note_pages
                else None,
                "undated": all(p.date is None for p in note_pages),
            },
        }
        toc["validation"] = {
            "unique_daily": len({e["daily_page"] for e in days}),
            "unique_reflect": len(
                {e["reflect_page"] for e in days if "reflect_page" in e}
            ),
            "unique_more": len(
                {e["more_notes_page"] for e in days if "more_notes_page" in e}
            ),
            "all_notes_shared": len(
                {e["all_notes_page"] for e in days if "all_notes_page" in e}
            )
            <= 1,
            "all_notes_page": index_pages[0] if index_pages else None,
            "total_accounted": sum(s["count"] for s in sections),
            "unclassified": sum(1 for p in ordered if p.kind == "other"),
            "days": len(days),
        }
        return toc

    def toc_summary(self) -> dict:
        toc = self.meta_toc()
        return {
            "pages": toc["pages"],
            "year": toc["year"],
            "sections": toc["sections"],
            "validation": toc["validation"],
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
    # Real dailycal extraction: "⟨31\nFriday\nDecember" and
    # "1\nFriday\n⟩\nJanuary" (chevron on its own line, absent on
    # the last day). Synthetic fixtures omit the chevrons.
    r"(?:^|\n)\s*[<\u27e8]?\s*(\d{1,2})\s*[>\u27e9]?\s*\n"
    r"\s*(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s*\n"
    r"(?:\s*[>\u27e9]\s*\n)?"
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


def _anchor_text(words: list, rect) -> str:
    """Printed words whose centre falls in a link rect, x-ordered."""
    inside = [
        w
        for w in words
        if rect.x0 - 2 <= (w[0] + w[2]) / 2 <= rect.x1 + 2
        and rect.y0 - 2 <= (w[1] + w[3]) / 2 <= rect.y1 + 2
    ]
    return " ".join(w[4] for w in sorted(inside, key=lambda w: w[0])).strip()


def link_graph(doc: pymupdf.Document) -> list[list[tuple[str, int]]]:
    """Per page: [(anchor text normalised, target page 0-based)].

    Anchor text is the printed words inside the link rect. This is
    the primary classification signal; headings are fallback.
    """
    graph: list[list[tuple[str, int]]] = []
    for page in doc:
        words = page.get_text("words")
        # Bucket words by vertical band so each link checks few words.
        buckets: dict[int, list] = {}
        for w in words:
            buckets.setdefault(int(((w[1] + w[3]) / 2) // 24), []).append(w)
        links = []
        for link in page.get_links():
            target = link.get("page")
            if target is None or not 0 <= target < doc.page_count:
                continue
            rect = link["from"]
            band = int(((rect.y0 + rect.y1) / 2) // 24)
            nearby = [
                w for b in (band - 1, band, band + 1) for w in buckets.get(b, [])
            ]
            anchor = _anchor_text(nearby, rect).lower().strip(" ⟨⟩<>|")
            anchor = re.sub(r"\s+", " ", anchor)
            links.append((anchor, target))
        graph.append(links)
    return graph


_MONTH_ABBR = {
    name[:3]: num for name, num in MONTHS.items() if name.isascii()
}


def _catalog_anchor(anchor: str):
    """(kind, meta) a catalog anchor assigns its target, or None."""
    if anchor in ("all notes", "notes index", "index notes") or re.fullmatch(
        r"(?:notes index|index notes)(?: \d+)?", anchor
    ):
        m = re.search(r"(\d+)$", anchor)
        return "notes-index", {"index": int(m[1]) if m else 1}
    m = re.fullmatch(r"note (\d+)", anchor)
    if m:
        return "note", {"note_number": int(m[1])}
    m = re.fullmatch(r"q([1-4])", anchor)
    if m:
        return "quarter", {"quarter": int(m[1])}
    if anchor in MONTHS:
        return "month", {"month": MONTHS[anchor]}
    if anchor in _MONTH_ABBR and len(anchor) == 3:
        return "month", {"month": _MONTH_ABBR[anchor]}
    m = re.fullmatch(r"week (\d{1,2})", anchor)
    if m:
        return "week", {"week": int(m[1])}
    if re.fullmatch(r"20\d{2}", anchor):
        return "year", {"year": int(anchor)}
    return None


def derive_page_map(doc: pymupdf.Document) -> PageMap:
    """Build and validate the page map: hyperlink graph primary,
    printed text fallback. See module docstring."""
    texts = [page.get_text() for page in doc]
    pages: dict[int, PageInfo] = {
        i: PageInfo(page=i, date=None, kind="other") for i in range(doc.page_count)
    }
    from .sections import classify_page

    graph = link_graph(doc)
    anchors_by_page = [
        {anchor: target for anchor, target in links} for links in graph
    ]

    # Text seeds: printed headers / MOS headings / dates. These seed
    # day dates; they do not outrank the link graph on kind.
    section_pages: dict[int, tuple[str, dict]] = {}
    for i, text in enumerate(texts):
        found = classify_page(text)
        if found is not None and found[0] in ("notes-index", "note"):
            section_pages[i] = found
    mos = _mos_pages(texts)
    raw_headers = {
        i: header
        for i, text in enumerate(texts)
        if i not in section_pages
        and (header := _parse_header(text) or mos.get(i)) is not None
    }
    headers = _resolve_header_duplicates(raw_headers)

    # 1. Link-authoritative daily pages: More + Reflect + All notes
    #    outgoing links. Kind comes from the graph even when the
    #    heading text misreads (Dec 31 daily p.436 as "notes").
    day_pages: dict[date, int] = {}
    link_dated: set[int] = set()
    for i, anchors in enumerate(anchors_by_page):
        if not {"more", "reflect", "all notes"} <= set(anchors):
            continue
        seed = raw_headers.get(i) or headers.get(i)
        d = seed[0] if seed else parse_date(texts[i])
        if d is None or d in day_pages:
            continue
        day_pages[d] = i
        pages[i] = PageInfo(
            page=i,
            date=d,
            kind="day",
            meta={"source": "hyperlink", "all_notes_page": anchors["all notes"] + 1},
        )
        link_dated.add(i)
        for anchor, kind in (("more", "notes"), ("reflect", "reflect")):
            target = anchors[anchor]
            if target == i or target in day_pages.values():
                continue
            pages[target] = PageInfo(
                page=target,
                date=d,
                kind=kind,
                meta={"source": "hyperlink", "anchor": anchor, "from_page": i + 1},
            )
            link_dated.add(target)
        index_target = anchors["all notes"]
        pages[index_target] = PageInfo(
            page=index_target,
            date=None,
            kind="notes-index",
            meta={"source": "hyperlink", "anchor": "all notes", "shared": True},
        )

    # 2. Text fallback for dated pages the graph did not claim.
    for i, (d, kind) in headers.items():
        if i in link_dated or pages[i].kind == "notes-index":
            continue
        pages[i] = PageInfo(page=i, date=d, kind=kind)
        if kind == "day" and d not in day_pages:
            day_pages[d] = i
    for i, text in enumerate(texts):
        if i in headers or i in section_pages or i in link_dated:
            continue
        first_lines = "\n".join(text.splitlines()[:3])
        if _classify(first_lines) in ("notes", "reflect"):
            continue
        d = parse_date(text)
        if d is None or d in day_pages:
            continue  # duplicate dated page: first wins, tolerated
        day_pages[d] = i
        pages[i] = PageInfo(page=i, date=d, kind="day")

    if not day_pages:
        raise PageMapError("no dated day pages found; is this a planner PDF?")

    # 3. Remaining day-page links, classified by target heading
    #    (variants without More/Reflect anchor text).
    for d, day_idx in day_pages.items():
        for anchor, target in graph[day_idx]:
            if anchor and _catalog_anchor(anchor) is not None:
                continue  # catalog tab, not day-bound
            if anchor in ("calendar", "notes", "all notes"):
                continue  # shared tab, never day-bound
            if (
                target == day_idx
                or target in day_pages.values()
                or target in section_pages
                or pages[target].date is not None
                or pages[target].kind == "notes-index"
            ):
                continue
            heading_lines = texts[target].splitlines()[:3]
            heading = "\n".join(heading_lines)
            if "index" in heading.lower():
                continue
            # Date-cell/catalog links land on overview pages whose
            # side tabs mention Notes; only a page whose own first
            # heading is Notes/Reflect (or a More/Reflect/blank
            # anchor) is this day's notes/reflect page.
            first = heading_lines[0].strip().lower() if heading_lines else ""
            if anchor not in ("", "more", "reflect") and not first.startswith(
                ("notes", "reflect", "reflection", "meeting")
            ):
                continue
            kind = _classify(heading)
            if kind is not None:
                pages[target] = PageInfo(page=target, date=d, kind=kind)

    # 4. Catalog anchors: year/quarter/month/week/index/note targets.
    #    Votes per target; dated link-authoritative pages never move.
    votes: dict[int, Counter] = {}
    notes_anchor_sources: Counter = Counter()
    for i, links in enumerate(graph):
        for anchor, target in links:
            if anchor == "notes":
                notes_anchor_sources[target] += 1
            found = _catalog_anchor(anchor)
            if found is not None:
                kind, meta = found
                votes.setdefault(target, Counter())[(kind, tuple(sorted(meta.items())))] += 1
            elif anchor.isdigit() and (
                pages[i].kind == "notes-index"
                or section_pages.get(i, (None,))[0] == "notes-index"
            ):
                # Index number -> numbered note page, undated.
                votes.setdefault(target, Counter())[
                    ("note", (("note_number", int(anchor)),))
                ] += 1
    for target, counter in votes.items():
        if target in link_dated or pages[target].date is not None:
            continue
        (kind, meta_items), _count = counter.most_common(1)[0]
        text_found = classify_page(texts[target])
        # Week/year anchors also appear as side tabs pointing at
        # title/annual pages; only trust them when text agrees or
        # the page is otherwise unclassified and not the cover.
        if kind in ("week", "year") and text_found is not None and text_found[0] != kind:
            continue
        if kind == "week" and target == 0:
            continue
        meta = dict(meta_items)
        if text_found is not None and text_found[0] == kind:
            meta = {**text_found[1], **meta}
        pages[target] = PageInfo(
            page=target, date=None, kind=kind, meta={**meta, "source": "hyperlink"}
        )
    # Shared "Notes" tab target (many sources) is the notes index.
    for target, count in notes_anchor_sources.items():
        if count >= 10 and target not in link_dated and pages[target].date is None:
            if pages[target].kind in ("other", "notes-index"):
                pages[target] = PageInfo(
                    page=target,
                    date=None,
                    kind="notes-index",
                    meta={**pages[target].meta, "source": "hyperlink", "shared": True},
                )

    # 5. Text fallback for everything still unclassified.
    for i, text in enumerate(texts):
        if pages[i].kind != "other":
            continue
        found = classify_page(text)
        if found is not None:
            kind, meta = found
            pages[i] = PageInfo(page=i, date=None, kind=kind, meta=meta)

    # 5b. Positional section inference. Reflect (and notes) pages
    #     are date-bound by section position -- in the dailycal
    #     layout reflect is 437+i for day i -- never by sync date.
    #     When the link graph / headings left a contiguous run of
    #     reflect-like (or notes-like) pages undated and the run
    #     length matches the dated day count, assign day dates in
    #     order. A reflect page must never fall back to "today".
    day_dates = sorted(day_pages)
    if len(day_dates) >= 2:
        for kind, markers in (
            ("reflect", ("reflect", "reflection", "journal", "grateful", "daily log")),
            ("notes", ("notes", "meeting notes")),
        ):
            dated = {info.date for info in pages.values() if info.kind == kind and info.date}
            if len(dated) >= len(day_dates):
                continue
            candidates = []
            for i, text in enumerate(texts):
                info = pages[i]
                if info.date is not None or info.kind in ("notes-index", "note", "day"):
                    continue
                head = "\n".join(text.splitlines()[:4]).lower()
                if info.kind == kind or any(marker in head for marker in markers):
                    candidates.append(i)
            # Longest contiguous run of candidates.
            runs: list[list[int]] = []
            for i in candidates:
                if runs and i == runs[-1][-1] + 1:
                    runs[-1].append(i)
                else:
                    runs.append([i])
            for run_pages in runs:
                if len(run_pages) != len(day_dates):
                    continue
                for offset, page_no in enumerate(run_pages):
                    pages[page_no] = PageInfo(
                        page=page_no,
                        date=day_dates[offset],
                        kind=kind,
                        meta={"source": "section-position", "offset": offset},
                    )
                break

    # 6. End-of-planner guard: index/indexed/general notes are
    #    undated, and nothing at/after the notes index inherits
    #    the last day's date (Dec 31 stops at its More page).
    index_starts = [p.page for p in pages.values() if p.kind == "notes-index"]
    index_start = min(index_starts) if index_starts else None
    for info in pages.values():
        if info.kind in ("notes-index", "note"):
            info.date = None
        elif (
            index_start is not None
            and info.page >= index_start
            and info.page not in link_dated
            and info.date is not None
        ):
            info.kind = "note" if info.meta.get("note_number") else "other"
            info.date = None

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

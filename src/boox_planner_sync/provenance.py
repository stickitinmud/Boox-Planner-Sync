"""Provenance rule: every emitted object links to its page date.

Date comes from the page itself -- printed date/breadcrumb, hyperlink
target, or date cells enclosed on an overview -- never from sync date.
Only when a page cannot be tied to any date (cover, notes index,
numbered note, unrecognised page) does the fallback apply, explicitly
flagged ``undated`` in manifest, ICS description and extract filename,
so a fallback object can never masquerade as dated. For indexed notes
the ink's own annotation timestamp beats the sync date: it is when
the note was written (or last saved), labelled ``stroke-timestamp``,
still ``undated`` because it is not a page date. Only with no stroke
timestamp at all does today apply, labelled ``fallback-today``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True)
class Provenance:
    date: date  # page date, or fallback today when undated
    source: str  # printed-date|link-target|date-range-cells|fallback-today
    page: int | None = None  # 0-based planner page
    kind: str | None = None
    undated: bool = False
    period: dict | None = None  # overview meta (year/month/quarter...)

    def record(self) -> dict:
        rec = {
            "date": self.date.isoformat(),
            "source": self.source,
            "undated": self.undated,
            "page": self.page + 1 if self.page is not None else None,
            "kind": self.kind,
        }
        if self.period:
            rec["period"] = self.period
        return rec

    def line(self) -> str:
        bits = [f"date={self.date.isoformat()}", f"source={self.source}"]
        if self.page is not None:
            bits.append(f"page={self.page + 1}")
        if self.kind:
            bits.append(f"kind={self.kind}")
        bits.append(f"undated={'true' if self.undated else 'false'}")
        return "Provenance: " + " ".join(bits)


def dated(d: date, source: str, page: int | None = None, kind: str | None = None) -> Provenance:
    return Provenance(date=d, source=source, page=page, kind=kind, undated=False)


def undated_fallback(
    today: date, page: int | None = None, kind: str | None = None, period: dict | None = None
) -> Provenance:
    return Provenance(
        date=today, source="fallback-today", page=page, kind=kind, undated=True, period=period
    )


def page_provenance(info, today: date) -> Provenance:
    """Provenance for one mapped page (pagemap.PageInfo-like)."""
    if info is not None and getattr(info, "date", None) is not None:
        source = "printed-date" if info.kind == "day" else "link-target"
        return dated(info.date, source, page=info.page, kind=info.kind)
    kind = getattr(info, "kind", None) or "other"
    page = getattr(info, "page", None)
    meta = dict(getattr(info, "meta", None) or {})
    return undated_fallback(today, page=page, kind=kind, period=meta or None)


def as_provenance(value, fallback_date: date) -> Provenance:
    if isinstance(value, Provenance):
        return value
    if isinstance(value, dict):
        return Provenance(
            date=date.fromisoformat(value["date"]),
            source=value.get("source", "printed-date"),
            page=(value["page"] - 1) if value.get("page") else None,
            kind=value.get("kind"),
            undated=bool(value.get("undated")),
            period=value.get("period"),
        )
    return dated(fallback_date, "printed-date")


_STAMP_DATE = re.compile(r"D:(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?")


def stroke_timestamp(page, rect=None) -> datetime | None:
    """Latest ink annotation timestamp on *page* (optionally in *rect*).

    BOOX stamps carry ``modDate`` (``D:YYYYMMDDHHMMSS``, local, no
    timezone); other ink may carry ``creationDate``. Honest limit:
    a device may rewrite every stamp on save, so this can be the
    file's last-save time rather than each stroke's creation time --
    still closer to when the note was written than the sync date,
    and always labelled ``stroke-timestamp``, never a page date.
    """
    best: datetime | None = None
    try:
        annots = list(page.annots() or [])
    except Exception:
        return None
    for annot in annots:
        if rect is not None:
            try:
                r = annot.rect
            except Exception:
                continue
            cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
            if not (rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1):
                continue
        info = annot.info or {}
        for key in ("modDate", "creationDate"):
            m = _STAMP_DATE.search(str(info.get(key) or ""))
            if not m:
                continue
            try:
                stamp = datetime(
                    int(m[1]), int(m[2]), int(m[3]),
                    int(m[4] or 0), int(m[5] or 0), int(m[6] or 0),
                )
            except ValueError:
                continue
            if best is None or stamp > best:
                best = stamp
            break
    return best


def undated_stroke_or_fallback(
    page, today: date, page_index: int | None = None, kind: str | None = None, rect=None
) -> Provenance:
    """Undated provenance preferring the stroke timestamp over sync date."""
    stamp = stroke_timestamp(page, rect=rect) if page is not None else None
    if stamp is not None:
        return Provenance(
            date=stamp.date(), source="stroke-timestamp",
            page=page_index, kind=kind, undated=True,
        )
    return undated_fallback(today, page=page_index, kind=kind)

"""Provenance rule: every emitted object links to its page date.

Date comes from the page itself -- printed date/breadcrumb, hyperlink
target, or date cells enclosed on an overview -- never from sync date.
Only when a page cannot be tied to any date (cover, notes index,
numbered note, unrecognised page) does the fallback apply: today's
date, explicitly flagged ``undated`` in manifest, ICS description and
extract filename, so a fallback object can never masquerade as dated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date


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

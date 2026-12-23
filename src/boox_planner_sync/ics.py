"""All-day ICS events with deterministic UIDs.

One event per planner date, forever: UID is derived from the date, and
SEQUENCE increments on every revision, so re-sending an updated invite
updates the existing calendar event instead of duplicating it. Events are
never cancelled by this tool (one-way sync).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

UID_DOMAIN = "boox-planner-sync"


def event_uid(d: date) -> str:
    return f"planner-{d.isoformat()}@{UID_DOMAIN}"


def _fold(line: str) -> str:
    """Fold a content line at 75 octets per RFC 5545."""
    raw = line.encode()
    if len(raw) <= 75:
        return line
    chunks = []
    while raw:
        chunks.append(raw[:75].decode(errors="ignore"))
        raw = raw[len(chunks[-1].encode()):]
    return "\r\n ".join(chunks)


def _escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def build_ics(
    d: date,
    sequence: int,
    extract_name: str,
    page_kinds: list[str],
    extract_url: str | None = None,
    ocr_lines: list[str] | None = None,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(timezone.utc)
    description = (
        f"Planner pages for {d.isoformat()} ({', '.join(page_kinds)}). "
        f"Extract: {extract_name}"
    )
    if extract_url:
        description += f"\n{extract_url}"
    if ocr_lines:
        description += "\nOCR:\n" + "\n".join(ocr_lines)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{event_uid(d)}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART;VALUE=DATE:{d.strftime('%Y%m%d')}",
        f"DTEND;VALUE=DATE:{(d + timedelta(days=1)).strftime('%Y%m%d')}",
        f"SUMMARY:{_escape(f'Planner - {d.isoformat()}')}",
        f"DESCRIPTION:{_escape(description)}",
    ]
    if extract_url:
        lines.append(f"ATTACH:{extract_url}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"

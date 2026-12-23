"""All-day ICS events with deterministic UIDs.

One event per planner date, forever: UID is derived from the date, and
SEQUENCE increments on every revision, so re-sending an updated invite
updates the existing calendar event instead of duplicating it. Events are
never cancelled by this tool (one-way sync).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

UID_DOMAIN = "boox-planner-sync"


def event_uid(d: date) -> str:
    return f"planner-{d.isoformat()}@{UID_DOMAIN}"


def event_summary(d: date) -> str:
    """The event SUMMARY; also used as the email subject when delivered."""
    return f"Planner - {d.isoformat()}"


def _fold(line: str) -> str:
    """Fold a content line at 75 octets per RFC 5545.

    Continuation lines carry a leading space, so they hold at most 74
    octets of content. Folding never splits a multi-byte character;
    unfolding (removing CRLF + space) restores the line exactly, so a
    long URL in DESCRIPTION/ATTACH survives intact.
    """
    if len(line.encode()) <= 75:
        return line
    chunks: list[str] = []
    current = ""
    limit = 75
    for char in line:
        if len(current.encode()) + len(char.encode()) > limit:
            chunks.append(current)
            current = ""
            limit = 74  # leading space on continuation lines
        current += char
    chunks.append(current)
    return "\r\n ".join(chunks)


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_ics(
    d: date,
    sequence: int,
    extract_name: str,
    page_kinds: list[str],
    extract_url: str | None = None,
    ocr_lines: list[str] | None = None,
    now: datetime | None = None,
    method: str = "PUBLISH",
    organizer: str | None = None,
    attendees: list[str] | None = None,
) -> str:
    """Build the ICS text for one planner date.

    Default is a plain ``METHOD:PUBLISH`` calendar file. For email
    delivery pass ``method="REQUEST"`` plus ``organizer``/``attendees``
    (bare email addresses): mail/calendar clients only treat an emailed
    ICS as an invitation they can add/update when it is a REQUEST with
    ORGANIZER and ATTENDEE lines. UID/SEQUENCE are identical either way,
    so the emailed invite updates the same event as the uploaded file.
    """
    now = now or datetime.now(UTC)
    description = (
        f"Planner pages for {d.isoformat()} ({', '.join(page_kinds)}). Extract: {extract_name}"
    )
    if extract_url:
        description += f"\n{extract_url}"
    if ocr_lines:
        description += "\nOCR:\n" + "\n".join(ocr_lines)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        f"METHOD:{method}",
        "BEGIN:VEVENT",
        f"UID:{event_uid(d)}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART;VALUE=DATE:{d.strftime('%Y%m%d')}",
        f"DTEND;VALUE=DATE:{(d + timedelta(days=1)).strftime('%Y%m%d')}",
        f"SUMMARY:{_escape(event_summary(d))}",
        f"DESCRIPTION:{_escape(description)}",
    ]
    if organizer:
        lines.append(f"ORGANIZER:mailto:{organizer}")
    for attendee in attendees or []:
        lines.append(f"ATTENDEE;ROLE=REQ-PARTICIPANT;RSVP=FALSE:mailto:{attendee}")
    if extract_url:
        lines.append(f"ATTACH:{extract_url}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def timed_event_uid(d: date, hour: int, minute: int, action: str) -> str:
    return f"planner-{d.isoformat()}-{hour:02d}{minute:02d}-{action}@{UID_DOMAIN}"


def build_timed_ics(
    d: date,
    hour: int,
    minute: int,
    action: str,
    duration_minutes: int = 60,
    sequence: int = 0,
    now: datetime | None = None,
) -> str:
    """Timed VEVENT for one glyph-action hour block. STUB / TODO interface.

    This is the seam for the minus (``attach-existing``) and triangle
    (``flag-followup``) glyph actions: it builds the one-hour timed
    event such an action would eventually create/attach to, but
    nothing calls it in the pipeline yet -- those actions currently
    produce manifest/state records only, and this text is neither
    written, uploaded, nor emailed anywhere. Wiring it up needs a
    decision on timezone handling and on how an existing meeting is
    matched, so DTSTART/DTEND are floating local times (no TZID, no
    UTC conversion) matching the planner's printed wall-clock hour.
    UID is deterministic per date+hour+action, like the all-day UID.
    """
    now = now or datetime.now(UTC)
    start = datetime.combine(d, time(hour, minute))
    end = start + timedelta(minutes=duration_minutes)
    suffix = "AM" if hour < 12 else "PM"
    display = f"{hour % 12 or 12}:{minute:02d} {suffix}"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{timed_event_uid(d, hour, minute, action)}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{start.strftime('%Y%m%dT%H%M%S')}",
        f"DTEND:{end.strftime('%Y%m%dT%H%M%S')}",
        f"SUMMARY:{_escape(f'Planner {action} - {d.isoformat()} {display}')}",
        f"DESCRIPTION:{_escape(f'Glyph action {action} at {display} (stub, not sent).')}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def block_event_uid(d: date, hour: int, minute: int) -> str:
    return f"planner-{d.isoformat()}-{hour:02d}{minute:02d}@{UID_DOMAIN}"


def build_block_ics(
    d: date,
    start_hour: int,
    start_minute: int,
    end_hour: int,
    end_minute: int,
    sequence: int = 0,
    now: datetime | None = None,
    title: str | None = None,
    description_lines: list[str] | None = None,
) -> str:
    """Timed VEVENT blocking bracketed hours as an appointment.

    Floating local times matching the planner's printed wall clock.
    End at or before start rolls to the next hour (minimum block).
    *title* (OCR of the first bracketed line) becomes SUMMARY when
    given; remaining OCR lines go in DESCRIPTION. Without a title
    the generic planner-block summary is used.
    """
    now = now or datetime.now(UTC)
    start = datetime.combine(d, time(start_hour, start_minute))
    end = datetime.combine(d, time(end_hour, end_minute))
    if end <= start:
        end = start + timedelta(hours=1)

    def disp(h: int, m: int) -> str:
        return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"

    label = f"{disp(start_hour, start_minute)}-{disp(end.hour, end.minute)}"
    generic = f"Planner block - {d.isoformat()} {label}"
    summary = title.strip() if title and title.strip() else generic
    description = f"Bracketed time block {label} from planner margin."
    extra = [line.strip() for line in description_lines or [] if line and line.strip()]
    if extra:
        description += "\n" + "\n".join(extra)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{block_event_uid(d, start_hour, start_minute)}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{start.strftime('%Y%m%dT%H%M%S')}",
        f"DTEND:{end.strftime('%Y%m%dT%H%M%S')}",
        f"SUMMARY:{_escape(summary)}",
        f"DESCRIPTION:{_escape(description)}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"

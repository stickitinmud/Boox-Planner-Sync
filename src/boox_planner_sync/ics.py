"""All-day ICS events with deterministic UIDs.

One event per planner date, forever: UID is derived from the date, and
SEQUENCE increments on every revision, so re-sending an updated invite
updates the existing calendar event instead of duplicating it. A route
change (or a timed glyph erased while other ink remains) cancels the
same UID on the old route; erasing every trace of ink does not.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol

from .provenance import Provenance, as_provenance

UID_DOMAIN = "boox-planner-sync"

#: Project tag stamped on every emitted object (email subject/body,
#: ICS DESCRIPTION, task records) so test output is one search away
#: from cleanup in any mailbox/calendar.
PROJECT_TAG = "[boox-planner-sync]"


def tag_line(uid: str) -> str:
    """Cleanup tag + deterministic UID, e.g. for DESCRIPTION/body."""
    return f"{PROJECT_TAG} UID: {uid}"


#: Value of the X-PLANNER-INTENT property on a minus-glyph stub event:
#: the ink/extract for that hour belongs on the meeting already in the
#: calendar then, not on a new event.
ATTACH_INTENT = "attach-existing"


class _HourMinute(Protocol):
    """Structural type for a planner hour row (see glyphs.HourRow)."""

    hour: int
    minute: int


class ExistingEventLookup(Protocol):
    """Future calendar-lookup interface for the minus glyph. STUB.

    A real implementation (calendar API client, not implemented here
    and deliberately no network code in this module) would find the
    event already scheduled at the planner hour so the caller can
    attach the day's ink/extract to *that* event instead of creating
    a new one. It returns the existing event's UID, or ``None`` when
    nothing is scheduled then. The planner hour is floating local
    wall-clock time; converting it to the calendar's timezone, and
    deciding whether "at that hour" means starting then or merely
    covering it, are the implementation's job.
    """

    def find_existing_event(self, d: date, hour: int) -> str | None:
        """Return the UID of the event at *hour* on *d*, or None."""
        ...


def event_uid(d: date) -> str:
    return f"planner-{d.isoformat()}@{UID_DOMAIN}"


def work_variant_uid(uid: str) -> str:
    """Work-copy variant of a planner UID (``...-work@domain``)."""
    local, sep, domain = uid.partition("@")
    return f"{local}-work@{domain}" if sep else f"{uid}-work"


def route_event_uid(d: date, route: str, routes) -> str:
    """All-day UID for one route copy of a day.

    Single-route days keep the historical UID on whichever route
    they land. A route-split day (personal schedule + work notes,
    say) emits two distinct copies with different extracts, so the
    work copy gets its own UID -- sharing UID+SEQUENCE would make
    calendar clients treat the second copy as a duplicate/revision
    of the first and drop one extract.
    """
    uid = event_uid(d)
    if route == "work" and "personal" in (routes or []):
        return work_variant_uid(uid)
    return uid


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


def _glyph_section(glyph_lines: list[str] | None) -> str:
    """DESCRIPTION section transcribing glyph sightings (icon + zone).

    Lines come from glyphs.glyph_tag_lines; brackets never appear
    (their slot is the event itself).
    """
    lines = [line.strip() for line in glyph_lines or [] if line and line.strip()]
    return "\nGlyphs:\n" + "\n".join(lines) if lines else ""


def _display_time(hour: int, minute: int) -> str:
    """12-hour display form, e.g. ``1:00 PM``."""
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def build_ics(
    d: date,
    sequence: int,
    extract_name: str,
    page_kinds: list[str],
    extract_url: str | None = None,
    ocr_lines: list[str] | None = None,
    now: datetime | None = None,
    provenance: Provenance | dict | None = None,
    method: str = "PUBLISH",
    organizer: str | None = None,
    attendees: list[str] | None = None,
    uid: str | None = None,
    glyph_lines: list[str] | None = None,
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
    description += _glyph_section(glyph_lines)
    description += "\n" + as_provenance(provenance, d).line()
    description += "\n" + tag_line(uid or event_uid(d))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        f"METHOD:{method}",
        "BEGIN:VEVENT",
        f"UID:{uid or event_uid(d)}",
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
    provenance: Provenance | dict | None = None,
    glyph_lines: list[str] | None = None,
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
    display = _display_time(hour, minute)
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
        "DESCRIPTION:"
        + _escape(
            f"Glyph action {action} at {display} (stub, not sent)."
            + _glyph_section(glyph_lines)
            + "\n"
            + as_provenance(provenance, d).line()
            + "\n"
            + tag_line(timed_event_uid(d, hour, minute, action))
        ),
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
    provenance: Provenance | dict | None = None,
    extract_name: str | None = None,
    extract_url: str | None = None,
    uid: str | None = None,
    glyph_lines: list[str] | None = None,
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

    label = f"{_display_time(start_hour, start_minute)}-{_display_time(end.hour, end.minute)}"
    generic = f"Planner block - {d.isoformat()} {label}"
    summary = title.strip() if title and title.strip() else generic
    description = f"Bracketed time block {label} from planner margin."
    extra = [line.strip() for line in description_lines or [] if line and line.strip()]
    if extra:
        description += "\n" + "\n".join(extra)
    if extract_name:
        description += f"\nExtract: {extract_name}"
    if extract_url:
        description += f"\n{extract_url}"
    description += _glyph_section(glyph_lines)
    description += "\n" + as_provenance(provenance, d).line()
    description += "\n" + tag_line(uid or block_event_uid(d, start_hour, start_minute))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{uid or block_event_uid(d, start_hour, start_minute)}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{start.strftime('%Y%m%dT%H%M%S')}",
        f"DTEND:{end.strftime('%Y%m%dT%H%M%S')}",
        f"SUMMARY:{_escape(summary)}",
        f"DESCRIPTION:{_escape(description)}",
    ]
    if extract_url:
        lines.append(f"ATTACH:{extract_url}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def attach_event_uid(d: date, hour: int, minute: int = 0) -> str:
    """Deterministic UID of a minus-glyph attach-intent stub event."""
    return f"planner-{d.isoformat()}-{hour:02d}{minute:02d}-attach@{UID_DOMAIN}"


def _resolve_hour_minute(hour: int | time | _HourMinute, minute: int) -> tuple[int, int]:
    """Normalise an int hour, a ``time``, or an hour row to (hour, minute).

    *minute* only applies to the int-hour form; passing it alongside a
    ``time``/hour row that already carries a minute is a caller error.
    """
    if isinstance(hour, int):
        resolved = (hour, minute)
    elif isinstance(hour, time):
        if minute:
            raise ValueError("minute must not be given with a time start")
        resolved = (hour.hour, hour.minute)
    else:
        if minute:
            raise ValueError("minute must not be given with an hour-row start")
        resolved = (hour.hour, hour.minute)
    time(*resolved)  # range-check; raises ValueError like the other builders
    return resolved


def build_attach_ics(
    d: date,
    hour: int | time | _HourMinute,
    minute: int = 0,
    *,
    sequence: int = 0,
    title: str | None = None,
    description_lines: list[str] | None = None,
    extract_name: str | None = None,
    extract_url: str | None = None,
    existing_event_uid: str | None = None,
    now: datetime | None = None,
    provenance: Provenance | dict | None = None,
    uid: str | None = None,
    glyph_lines: list[str] | None = None,
) -> str:
    """One-hour VEVENT recording a minus glyph's attach-existing intent.

    STUB / interface only: this does not look up or modify any real
    calendar event (see :class:`ExistingEventLookup` for the future
    lookup seam). It emits a self-describing intent record -- marked
    ``X-PLANNER-INTENT:attach-existing`` -- saying the planner
    ink/extract for that hour should be attached to the meeting
    already scheduled then, so a later calendar step (or a human
    importing the file) can act on it. Importing it as-is creates a
    placeholder event at that hour, not an attachment.

    *hour* is the planner hour row: an int hour (with *minute*), a
    ``datetime.time``, or any object with ``hour``/``minute``
    attributes such as ``glyphs.HourRow``. DTSTART/DTEND are the
    floating local hour block, like the other timed builders, and
    the UID is deterministic per date+hour so re-sending with a
    bumped *sequence* updates the same stub. *title* (OCR of the
    first line at that hour) is prefixed in SUMMARY so the stub
    never masquerades as the meeting itself; remaining OCR lines go
    in DESCRIPTION after the intent note. *extract_name* /
    *extract_url* identify the ink extract to attach (the URL also
    becomes ATTACH), and *existing_event_uid*, when a lookup has
    already matched a meeting, is recorded as
    X-PLANNER-EXISTING-UID without changing this stub's own UID.
    """
    start_hour, start_minute = _resolve_hour_minute(hour, minute)
    now = now or datetime.now(UTC)
    start = datetime.combine(d, time(start_hour, start_minute))
    end = start + timedelta(hours=1)
    display = _display_time(start_hour, start_minute)
    clean_title = title.strip() if title and title.strip() else None
    summary = (
        f"Attach to existing - {clean_title}"
        if clean_title
        else f"Planner attach-existing - {d.isoformat()} {display}"
    )
    description = (
        f"Attach the planner ink/extract for {d.isoformat()} {display} "
        "to the existing meeting at that hour. Intent only (stub): "
        "no calendar lookup or attachment has been performed."
    )
    if extract_name:
        description += f"\nExtract: {extract_name}"
    if extract_url:
        description += f"\n{extract_url}"
    if existing_event_uid:
        description += f"\nExisting event UID: {existing_event_uid}"
    extra = [line.strip() for line in description_lines or [] if line and line.strip()]
    if extra:
        description += "\n" + "\n".join(extra)
    description += _glyph_section(glyph_lines)
    description += "\n" + as_provenance(provenance, d).line()
    description += "\n" + tag_line(uid or attach_event_uid(d, start_hour, start_minute))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{uid or attach_event_uid(d, start_hour, start_minute)}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{start.strftime('%Y%m%dT%H%M%S')}",
        f"DTEND:{end.strftime('%Y%m%dT%H%M%S')}",
        f"SUMMARY:{_escape(summary)}",
        f"DESCRIPTION:{_escape(description)}",
        f"X-PLANNER-INTENT:{ATTACH_INTENT}",
    ]
    if existing_event_uid:
        lines.append(f"X-PLANNER-EXISTING-UID:{_escape(existing_event_uid)}")
    if extract_url:
        lines.append(f"ATTACH:{extract_url}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def note_event_uid(number: int, d: date) -> str:
    """UID of a dated indexed-note appointment."""
    return f"planner-note-{number}-{d.isoformat()}@{UID_DOMAIN}"


def build_note_ics(
    d: date,
    number: int,
    sequence: int,
    extract_name: str,
    title: str | None = None,
    now: datetime | None = None,
    provenance: Provenance | dict | None = None,
) -> str:
    """All-day appointment for a dated notes-index entry.

    Only an entry with a written date gets one; undated entries
    never acquire an appointment on the sync date.
    """
    now = now or datetime.now(UTC)
    uid = note_event_uid(number, d)
    summary = title.strip() if title and title.strip() else f"Planner note {number}"
    description = f"Indexed note {number} dated {d.isoformat()}. Extract: {extract_name}"
    description += "\n" + as_provenance(provenance, d).line()
    description += "\n" + tag_line(uid)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART;VALUE=DATE:{d.strftime('%Y%m%d')}",
        f"DTEND;VALUE=DATE:{(d + timedelta(days=1)).strftime('%Y%m%d')}",
        f"SUMMARY:{_escape(summary)}",
        f"DESCRIPTION:{_escape(description)}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def range_event_uid(start: date, end: date) -> str:
    return f"planner-range-{start.isoformat()}-{end.isoformat()}@{UID_DOMAIN}"


def build_range_ics(
    start: date,
    end: date,
    sequence: int,
    extract_name: str,
    page_kind: str,
    now: datetime | None = None,
    provenance: Provenance | dict | None = None,
    title: str = "",
) -> str:
    """Multi-day all-day event from a boxed/circled date range.

    DTEND is exclusive per RFC 5545, so it is the day after *end*.
    """
    now = now or datetime.now(UTC)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{range_event_uid(start, end)}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}",
        f"DTEND;VALUE=DATE:{(end + timedelta(days=1)).strftime('%Y%m%d')}",
        f"SUMMARY:{_escape(title.strip() or f'Planner block - {start.isoformat()} to {end.isoformat()}')}",
        "DESCRIPTION:"
        + _escape(
            f"Boxed/circled date range on {page_kind} page. Extract: {extract_name}\n"
            + as_provenance(provenance, start).line()
            + "\n"
            + tag_line(range_event_uid(start, end))
        ),
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def build_cancel_ics(
    events: list[dict],
    sequence: int,
    *,
    method: str = "CANCEL",
    organizer: str | None = None,
    attendees: list[str] | None = None,
    now: datetime | None = None,
) -> str:
    """Cancellation VEVENTs for previously emitted deterministic UIDs.

    *events* are records as stored in day state: ``uid``, ``summary``,
    ``dtstart``/``dtend`` (``YYYYMMDD`` when ``is_date`` else floating
    ``YYYYMMDDTHHMMSS``). Same UID + bumped SEQUENCE + STATUS:CANCELLED
    is how a route move retracts the old copy without touching the new
    route's event (identical UID, different calendar/mailbox).
    """
    now = now or datetime.now(UTC)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//EN",
        f"METHOD:{method}",
    ]
    for event in events:
        uid = str(event["uid"])
        is_date = bool(event.get("is_date")) or len(str(event.get("dtstart", ""))) == 8
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"SEQUENCE:{sequence}",
            f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART{';VALUE=DATE' if is_date else ''}:{event['dtstart']}",
            f"DTEND{';VALUE=DATE' if is_date else ''}:{event['dtend']}",
            f"SUMMARY:{_escape(str(event.get('summary') or 'Planner'))}",
            "STATUS:CANCELLED",
            "DESCRIPTION:"
            + _escape("Route changed in planner; this copy is cancelled.\n" + tag_line(uid)),
        ]
        if organizer:
            lines.append(f"ORGANIZER:mailto:{organizer}")
        for attendee in attendees or []:
            lines.append(f"ATTENDEE;ROLE=REQ-PARTICIPANT;RSVP=FALSE:mailto:{attendee}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"

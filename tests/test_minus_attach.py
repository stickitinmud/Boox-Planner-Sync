"""Minus glyph: attach-existing intent stub ICS (no calendar lookup)."""

from datetime import UTC, date, datetime, time

import pymupdf
import pytest

from boox_planner_sync.glyphs import HourRow
from boox_planner_sync.ics import (
    ATTACH_INTENT,
    ExistingEventLookup,
    attach_event_uid,
    build_attach_ics,
)

JAN2 = date(2027, 1, 2)
NOW = datetime(2027, 1, 1, tzinfo=UTC)


def unfold(ics: str) -> str:
    """Undo RFC 5545 line folding (CRLF + single space)."""
    return ics.replace("\r\n ", "")


def test_attach_uid_is_deterministic_per_date_and_hour():
    assert attach_event_uid(JAN2, 13) == "planner-2027-01-02-1300-attach@boox-planner-sync"
    assert attach_event_uid(JAN2, 9, 30) == "planner-2027-01-02-0930-attach@boox-planner-sync"
    text = build_attach_ics(JAN2, 13, sequence=4, now=NOW)
    assert "UID:planner-2027-01-02-1300-attach@boox-planner-sync" in text
    assert "SEQUENCE:4" in text
    # Same date+hour, later sequence: same UID, so it updates in place.
    again = build_attach_ics(JAN2, 13, sequence=5, now=NOW)
    assert "UID:planner-2027-01-02-1300-attach@boox-planner-sync" in again
    assert "SEQUENCE:5" in again


def test_attach_is_one_hour_timed_event_with_intent_property():
    text = build_attach_ics(JAN2, 13, 0, now=NOW)
    assert "DTSTART:20270102T130000" in text  # floating local hour block
    assert "DTEND:20270102T140000" in text
    assert f"X-PLANNER-INTENT:{ATTACH_INTENT}" in text
    assert "X-PLANNER-INTENT:attach-existing" in text
    assert "SUMMARY:Planner attach-existing - 2027-01-02 1:00 PM" in unfold(text)
    # Description says what to attach, to what, and that it is a stub.
    description = unfold(text)
    assert "Attach the planner ink/extract for 2027-01-02 1:00 PM" in description
    assert "existing meeting at that hour" in description
    assert "no calendar lookup or attachment has been performed" in description


def test_attach_crossing_midnight_rolls_to_next_date():
    text = build_attach_ics(JAN2, 23, 30, now=NOW)
    assert "DTSTART:20270102T233000" in text
    assert "DTEND:20270103T003000" in text
    assert "UID:planner-2027-01-02-2330-attach@boox-planner-sync" in text


def test_attach_accepts_hour_row_and_time_starts():
    row = HourRow(
        hour=10,
        minute=0,
        label_rect=pymupdf.Rect(39.8, 72.6, 65.2, 84.6),
        center_y=78.6,
    )
    from_row = build_attach_ics(JAN2, row, now=NOW)
    from_time = build_attach_ics(JAN2, time(10, 0), now=NOW)
    from_ints = build_attach_ics(JAN2, 10, 0, now=NOW)
    assert from_row == from_time == from_ints
    assert "DTSTART:20270102T100000" in from_row
    # A minute alongside a row/time start is ambiguous: reject it.
    with pytest.raises(ValueError, match="hour-row"):
        build_attach_ics(JAN2, row, 30, now=NOW)
    with pytest.raises(ValueError, match="time start"):
        build_attach_ics(JAN2, time(10, 0), 30, now=NOW)
    with pytest.raises(ValueError):
        build_attach_ics(JAN2, 24, now=NOW)


def test_attach_title_and_description_lines_are_escaped_and_folded():
    text = build_attach_ics(
        JAN2,
        13,
        title="Sync, weekly; bring \\ notes",
        description_lines=[
            "Ask about budget, timeline; owners",
            "x" * 120,  # long enough that DESCRIPTION must fold
            "  ",  # blank lines are dropped
        ],
        now=NOW,
    )
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    unfolded = unfold(text)
    assert "SUMMARY:Attach to existing - Sync\\, weekly\\; bring \\\\ notes" in unfolded
    assert "Ask about budget\\, timeline\\; owners\\n" + "x" * 120 in unfolded


def test_attach_extract_and_existing_uid_are_recorded():
    url = "https://cloud.example.com/Planner/Extracts/extracts/2027/01/2027-01-02.pdf"
    text = build_attach_ics(
        JAN2,
        13,
        extract_name="2027-01-02.pdf",
        extract_url=url,
        existing_event_uid="meeting-abc@example.com",
        now=NOW,
    )
    unfolded = unfold(text)
    assert "Extract: 2027-01-02.pdf" in unfolded
    assert f"ATTACH:{url}" in unfolded
    assert "X-PLANNER-EXISTING-UID:meeting-abc@example.com" in unfolded
    # The stub keeps its own deterministic UID either way.
    assert "UID:planner-2027-01-02-1300-attach@boox-planner-sync" in unfolded
    # Without them, none of those properties appear.
    bare = build_attach_ics(JAN2, 13, now=NOW)
    assert "ATTACH:" not in bare
    assert "X-PLANNER-EXISTING-UID:" not in bare


def test_existing_event_lookup_protocol_shape():
    """A future lookup only needs find_existing_event(date, hour)."""

    class FakeLookup:
        def find_existing_event(self, d: date, hour: int) -> str | None:
            return "meeting-abc@example.com" if (d, hour) == (JAN2, 13) else None

    lookup: ExistingEventLookup = FakeLookup()
    assert lookup.find_existing_event(JAN2, 13) == "meeting-abc@example.com"
    assert lookup.find_existing_event(JAN2, 14) is None

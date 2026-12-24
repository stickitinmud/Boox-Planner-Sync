"""Cross-reference verification: extract PDF vs ICS vs OCR text.

Sean, 2026-12-24: attachments must be checked against each other,
not trusted -- the ICS objects, the PDF extract and the OCR text
should agree on dates, times and UIDs, and mismatches reported
instead of silently shipped. This helper is pure/local: given an
extract PDF path, ICS texts/paths and OCR lines it returns a list
of mismatch strings (empty = consistent). Used in tests and via
``boox-planner-sync verify --extract X.pdf --ics a.ics [--ocr t.txt]``.
"""

from __future__ import annotations

import re
from pathlib import Path

from .ics import PROJECT_TAG
from .sent_log import parse_ics_object

_DATE_IN_NAME = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_TIME_IN_OCR = re.compile(r"\b(\d{1,2}):(\d{2})\s*(AM|PM)\b", re.IGNORECASE)


def _ics_events(text: str) -> list[dict]:
    events = []
    for chunk in text.split("BEGIN:VEVENT")[1:]:
        events.append(parse_ics_object("BEGIN:VEVENT" + chunk))
    return events


def verify_objects(extract_pdf=None, ics_texts=(), ocr_lines=(),
                   expected_date: str | None = None) -> list[str]:
    """Return mismatch descriptions; [] means consistent."""
    problems: list[str] = []
    # Expected date: explicit, else from the extract filename.
    if expected_date is None and extract_pdf is not None:
        m = _DATE_IN_NAME.search(Path(extract_pdf).name)
        if m:
            expected_date = "-".join(m.groups())
    if extract_pdf is not None:
        path = Path(extract_pdf)
        if not path.exists():
            problems.append(f"extract missing: {path}")
        elif path.stat().st_size == 0:
            problems.append(f"extract empty: {path}")
        else:
            try:
                import pymupdf

                with pymupdf.open(path) as doc:
                    if doc.page_count == 0:
                        problems.append(f"extract has no pages: {path}")
                    text = "\n".join(page.get_text() for page in doc)
                if expected_date:
                    year, month, day = expected_date.split("-")
                    # Planner pages print e.g. "Friday, 3" + month/year
                    # headers; require the year and day number present.
                    if year not in text:
                        problems.append(
                            f"extract text lacks year {year} for {expected_date}")
                    if not re.search(rf"\b{int(day)}\b", text):
                        problems.append(
                            f"extract text lacks day {int(day)} for {expected_date}")
            except Exception as exc:
                problems.append(f"extract unreadable: {path}: {exc}")
    events: list[dict] = []
    for item in ics_texts or ():
        text = item
        if isinstance(item, (str, Path)) and Path(str(item)).exists() \
                and "BEGIN:" not in str(item):
            text = Path(str(item)).read_text()
        if "BEGIN:VEVENT" not in str(text):
            problems.append("ICS without VEVENT")
            continue
        if PROJECT_TAG not in re.sub(r"\r?\n[ \t]", "", str(text)):
            problems.append("ICS missing project tag")
        events.extend(_ics_events(str(text)))
    seen_uids: set[str] = set()
    for ev in events:
        uid = ev["uid"]
        if not uid:
            problems.append("ICS event without UID")
        elif uid in seen_uids:
            problems.append(f"duplicate ICS UID in set: {uid}")
        seen_uids.add(uid)
        if expected_date and ev["dtstart"]:
            start_date = (f"{ev['dtstart'][:4]}-{ev['dtstart'][4:6]}-"
                          f"{ev['dtstart'][6:8]}")
            if start_date != expected_date:
                problems.append(
                    f"ICS {uid} starts {start_date}, expected {expected_date}")
        if ev["dtstart"] and ev["dtend"] and ev["dtend"] <= ev["dtstart"]:
            problems.append(f"ICS {uid} ends at/before start")
        if uid and expected_date and expected_date not in uid \
                and "range" not in uid and "note" not in uid:
            problems.append(f"ICS UID {uid} does not carry date {expected_date}")
    # OCR times should correspond to timed ICS starts when both exist.
    ocr_times = set()
    for line in ocr_lines or ():
        for h, m, suffix in _TIME_IN_OCR.findall(str(line)):
            hour = int(h) % 12 + (12 if suffix.upper() == "PM" else 0)
            ocr_times.add(f"{hour:02d}:{m}")
    timed_starts = {
        f"{ev['dtstart'][9:11]}:{ev['dtstart'][11:13]}"
        for ev in events if not ev["is_date"] and len(ev["dtstart"]) >= 13
    }
    for t in sorted(ocr_times - timed_starts):
        if timed_starts:  # only meaningful when timed blocks exist
            problems.append(f"OCR time {t} has no matching timed ICS start")
    return problems

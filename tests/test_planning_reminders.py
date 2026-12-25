"""Weekly/monthly planning reminders (Sean, 2026-12-25).

Weekly ink -> OCR per day cell -> Monday 8:30 AM week-ahead
email. Monthly ink -> week-sized packages, one Monday email per
touched week. Past/current week sends next poll; future holds.
Geometry measured on the blank dailycal, not guessed.
"""

import shutil
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pymupdf
import pytest

from boox_planner_sync.email_delivery import SmtpConfig
from boox_planner_sync.pagemap import derive_page_map
from boox_planner_sync.pipeline import process as process_planner
from boox_planner_sync.planning import (
    due_reminders,
    monthly_cells,
    read_planning_page,
    schedule_reminders,
    send_due_reminders,
    weekly_cells,
)
from boox_planner_sync.state import State

BLANK = (Path(__file__).parent.parent / "examples" / "planners"
         / "rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf")
BERLIN = ZoneInfo("Europe/Berlin")

pytestmark = pytest.mark.skipif(not BLANK.exists(),
                                reason="blank planner example absent")


def _config():
    return SmtpConfig(host="smtp.example.com",
                      username="planner@example.com", password="x",
                      email_to="me@example.com", notes_ocr="on")


class _FakeSmtp:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg):
        self.log.append(msg)


def _ink(page, x, y):
    annot = page.add_ink_annot(
        [[(x, y), (x + 20, y - 8), (x + 40, y), (x + 60, y - 8)]])
    annot.update()


def test_geometry_all_week_and_month_pages():
    doc = pymupdf.open(BLANK)
    pm = derive_page_map(doc)
    weeks = [p for p in pm.pages.values() if p.kind == "week"]
    months = [p for p in pm.pages.values() if p.kind == "month"]
    assert len(weeks) == 53 and len(months) == 12
    for info in weeks:
        days = [c for c in weekly_cells(doc[info.page], pm) if c.date]
        assert len(days) == 7
        assert days[0].date.weekday() == 0
        assert (days[-1].date - days[0].date).days == 6
    for info in months:
        days = [c for c in monthly_cells(doc[info.page], pm) if c.date]
        assert len(days) % 7 == 0 and 28 <= len(days) <= 42
        # Monthly cells are the small writing space (~54x57 pt).
        assert days[0].rect.width < 60 and days[0].rect.height < 65


def test_weekly_ink_packages_by_day(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_NOTES_OCR", "on")
    path = tmp_path / "planner.pdf"
    shutil.copy(BLANK, path)
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process_planner(path, out, State(state_path),
                    today=date(2026, 12, 25))  # baseline, no emit
    doc = pymupdf.open(path)
    pm = derive_page_map(doc)
    # Week of Monday 2027-03-29 (Sean's calendar-week-13 example).
    week = next(p for p in pm.pages.values() if p.kind == "week"
                and any(c.date == date(2027, 3, 29)
                        for c in weekly_cells(doc[p.page], pm) if c.date))
    cells = {c.date: c for c in weekly_cells(doc[week.page], pm)
             if c.date}
    for d in (date(2027, 3, 29), date(2027, 3, 30), date(2027, 3, 31)):
        r = cells[d].rect
        _ink(doc[week.page], r.x0 + 10, r.y0 + 40)
    doc.saveIncr()
    doc.close()
    readings = iter(["test incoming invoice", "test outgoing invoice",
                     "test France adapter"])
    result = process_planner(
        path, out, State(state_path), today=date(2026, 12, 25),
        ocr_fn=lambda png: next(readings), ocr_enabled=True)
    (page,) = [p for p in result.pages if p.kind == "week"]
    (pkg,) = page.planning_weeks
    assert pkg["monday"] == "2027-03-29"
    assert [c["weekday"] for c in pkg["cells"]] == [
        "Monday", "Tuesday", "Wednesday"]
    assert "France adapter" in pkg["cells"][2]["text"]
    state = State(state_path)
    (entry,) = state.data["planning_reminders"].values()
    assert entry["monday"] == "2027-03-29" and entry["revision"] == 1
    # Future week: not due in December, due Monday 8:30 AM.
    assert due_reminders(state, datetime(2026, 12, 25, 9, 0,
                                         tzinfo=BERLIN)) == []
    assert due_reminders(state, datetime(2027, 3, 29, 8, 29,
                                         tzinfo=BERLIN)) == []
    assert len(due_reminders(state, datetime(2027, 3, 29, 8, 30,
                                             tzinfo=BERLIN))) == 1
    log = []
    sent = send_due_reminders(
        state, _config(), smtp_factory=lambda h, p: _FakeSmtp(log),
        now=datetime(2027, 3, 29, 8, 31, tzinfo=BERLIN))
    assert sent == 1
    (msg,) = log
    assert "Week 13 ahead" in msg["Subject"]
    body = msg.get_body(("plain",)).get_content()
    assert "Monday 2027-03-29" in body
    assert "test incoming invoice" in body
    assert "test France adapter" in body
    assert [a.get_filename() for a in msg.iter_attachments()]
    # Sent revision does not resend.
    assert send_due_reminders(
        state, _config(), smtp_factory=lambda h, p: _FakeSmtp(log),
        now=datetime(2027, 3, 29, 8, 32, tzinfo=BERLIN)) == 0


def test_monthly_ink_splits_into_week_packages(tmp_path):
    doc = pymupdf.open(BLANK)
    pm = derive_page_map(doc)
    march = next(p for p in pm.pages.values()
                 if p.kind == "month" and p.meta.get("month") == 3)
    cells = {c.date: c for c in monthly_cells(doc[march.page], pm)
             if c.date}
    # Ink in two different week rows of March.
    for d in (date(2027, 3, 2), date(2027, 3, 16)):
        r = cells[d].rect
        _ink(doc[march.page], r.x0 + 5, r.y0 + 25)
    pkgs = read_planning_page(doc[march.page], "month", page_map=pm,
                              ocr_fn=lambda png: "plan item")
    assert [p["monday"] for p in pkgs] == ["2027-03-01", "2027-03-15"]
    assert all(p["cells"][0]["text"] == "plan item" for p in pkgs)


def test_retouch_before_monday_revises_not_duplicates(tmp_path):
    state = State(tmp_path / "state.json")
    pkg = {"monday": "2027-03-29", "source_kind": "week", "notes": "",
           "cells": [{"date": "2027-03-29", "weekday": "Monday",
                      "text": "first"}]}
    schedule_reminders(state, [pkg], source_page=32)
    pkg2 = {"monday": "2027-03-29", "source_kind": "month",
            "notes": "",
            "cells": [{"date": "2027-03-30", "weekday": "Tuesday",
                       "text": "monthly add"}]}
    schedule_reminders(state, [pkg2], source_page=9)
    (entry,) = state.data["planning_reminders"].values()
    assert entry["revision"] == 2
    assert len(entry["cells"]) == 2  # weekly + monthly merged


def test_finished_week_no_email_current_week_immediate(tmp_path):
    state = State(tmp_path / "state.json")
    # Week of Dec 14 finished before Dec 25: extract/record only,
    # never scheduled (Sean: jury still out on past weeks).
    keys = schedule_reminders(state, [{
        "monday": "2026-12-14", "source_kind": "week", "notes": "",
        "cells": [{"date": "2026-12-15", "weekday": "Tuesday",
                   "text": "finished week"}]}],
        now=datetime(2026, 12, 25, 7, 0, tzinfo=BERLIN))
    assert keys == []
    assert state.data.get("planning_reminders") in (None, {})
    # Current ongoing week (Mon Dec 21, now Fri Dec 25): immediate
    # summary on next poll, documented choice.
    schedule_reminders(state, [{
        "monday": "2026-12-21", "source_kind": "week", "notes": "",
        "cells": [{"date": "2026-12-22", "weekday": "Tuesday",
                   "text": "this week"}]}],
        now=datetime(2026, 12, 25, 7, 0, tzinfo=BERLIN))
    due = due_reminders(state, datetime(2026, 12, 25, 7, 0,
                                        tzinfo=BERLIN))
    assert len(due) == 1


def test_cell_boundaries_never_full_page_width():
    doc = pymupdf.open(BLANK)
    pm = derive_page_map(doc)
    for info in pm.pages.values():
        if info.kind == "week":
            cells = weekly_cells(doc[info.page], pm)
        elif info.kind == "month":
            cells = monthly_cells(doc[info.page], pm)
        else:
            continue
        for cell in cells:
            assert cell.rect.width < doc[info.page].rect.width * 0.6


def test_box_around_days_is_multiday_event_with_title(tmp_path):
    doc = pymupdf.open(BLANK)
    pm = derive_page_map(doc)
    week = next(p for p in pm.pages.values() if p.kind == "week"
                and any(c.date == date(2027, 3, 29)
                        for c in weekly_cells(doc[p.page], pm) if c.date))
    cells = {c.date: c for c in weekly_cells(doc[week.page], pm)
             if c.date}
    mon, wed = cells[date(2027, 3, 29)].rect, cells[date(2027, 3, 31)].rect
    page = doc[week.page]
    # Sentence ink spanning Mon-Wed, then box around Mon-Wed cells.
    _ink(page, mon.x0 + 20, mon.y0 + 80)
    _ink(page, mon.x0 + 150, mon.y0 + 80)
    box = pymupdf.Rect(mon.x0 + 2, mon.y0 + 2, wed.x1 - 2, mon.y1 - 2)
    annot = page.add_ink_annot([[(box.x0, box.y0), (box.x1, box.y0),
                                 (box.x1, box.y1), (box.x0, box.y1),
                                 (box.x0, box.y0)]])
    annot.update()
    pkgs = read_planning_page(page, "week", page_map=pm,
                              ocr_fn=lambda png: "vacation Aruba scuba")
    (pkg,) = pkgs
    assert pkg["monday"] == "2027-03-29"
    (rng,) = pkg["ranges"]
    assert rng["start"] == "2027-03-29" and rng["end"] == "2027-03-31"
    assert "Aruba" in rng["title"]
    # Enclosing stroke overrides: no per-cell fragments Mon-Wed.
    assert pkg["cells"] == []
    # Reminder attaches the multi-day ICS (DTEND exclusive).
    from boox_planner_sync.ics import build_range_ics
    ics = tmp_path / "range.ics"
    ics.write_text(build_range_ics(date(2027, 3, 29), date(2027, 3, 31),
                                   0, "x.pdf", "week",
                                   title=rng["title"]))
    assert "DTEND;VALUE=DATE:20270401" in ics.read_text()
    assert "SUMMARY:vacation Aruba scuba" in ics.read_text()
    state = State(tmp_path / "state.json")
    schedule_reminders(state, pkgs, range_ics_paths=[ics],
                       now=datetime(2026, 12, 25, tzinfo=BERLIN))
    log = []
    sent = send_due_reminders(
        state, _config(), smtp_factory=lambda h, p: _FakeSmtp(log),
        now=datetime(2027, 3, 29, 8, 31, tzinfo=BERLIN))
    assert sent == 1
    names = [a.get_filename() for a in log[0].iter_attachments()]
    assert "range.ics" in names
    assert "Multi-day event" in log[0].get_body(("plain",)).get_content()

"""Indexed/general notes: ONE aggregate email per poll, async job.

Sean, 2026-12-25 (corrected same morning): a 3-hour meeting
across many indexed pages dumps into ONE email, produced by a
separate async processor so long OCR does not block the day job.

Regression: Sean wrote on Note 3 and no email arrived -- non-day
pages were uploaded to Extracts and sent to Google/Graph only;
email delivery only ever received days.
"""

from datetime import date

import pymupdf
import pytest

from boox_planner_sync.email_delivery import (
    SmtpConfig,
    build_page_message,
    deliver_pages_detailed,
    retry_pending_deliveries,
)
from boox_planner_sync.pipeline import FloodGuardError, PageResult
from boox_planner_sync.pipeline import process as process_planner
from boox_planner_sync.state import State

DAYS = [date(2027, 1, d) for d in range(1, 6)]


def _page(doc, lines):
    page = doc.new_page(width=442, height=592)
    for i, line in enumerate(lines):
        page.insert_text((40, 40 + i * 22), line, fontsize=11)
    return page


def _ink(page, x=90, y=200):
    annot = page.add_ink_annot([[(x, y), (x + 30, y - 12), (x + 60, y), (x + 90, y - 12), (x + 120, y)]])
    annot.update()


def _indexed_planner(tmp_path):
    doc = pymupdf.open()
    _page(doc, ["Planner 2027"])
    for d in DAYS:
        _page(doc, ["2027", "January", f"{d.strftime('%A')}, {d.day}",
                    "Schedule", "Top priorities"])
    index = doc.new_page(width=442, height=592)
    index.insert_text((40, 40), "Notes Index", fontsize=14)
    for n in range(1, 7):
        index.insert_text((40, 80 + n * 30), f"{n:02d}", fontsize=11)
    for n in range(1, 7):
        _page(doc, [f"Note {n}"])
    index = doc[6]
    for n in range(1, 7):
        y = 80 + n * 30
        index.insert_link({"kind": pymupdf.LINK_GOTO,
                           "from": pymupdf.Rect(39, y - 11, 70, y + 4),
                           "page": 6 + n, "to": pymupdf.Point(0, 0)})
    path = tmp_path / "planner.pdf"
    doc.save(path)
    doc.close()
    return path


def _config(**kw):
    fields = dict(host="smtp.example.com", username="planner@example.com",
                  password="x", email_from="planner@example.com",
                  email_to="me@example.com", notes_ocr="on")
    fields.update(kw)
    return SmtpConfig(**fields)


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


def _factory(log):
    return lambda host, port: _FakeSmtp(log)


def test_note3_undated_separate_email_ocr_and_extract_no_ics(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_NOTES_OCR", "on")
    path = _indexed_planner(tmp_path)
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process_planner(path, out, State(state_path), today=date(2026, 12, 25))
    doc = pymupdf.open(path)
    _ink(doc[9])  # Note 3 page (index p7, notes start p8)
    _ink(doc[9], x=90, y=260)
    doc.saveIncr()
    doc.close()
    result = process_planner(
        path, out, State(state_path), today=date(2026, 12, 25),
        ocr_fn=lambda png: "hello indexed notes", ocr_enabled=True)
    assert result.days == []
    (note,) = result.pages
    assert note.kind == "note" and note.meta["note_number"] == 3
    assert note.provenance["undated"] is True
    assert "hello indexed notes" in note.notes_markdown
    assert note.entry_ics_paths == []  # undated: no ICS

    log = []
    detail = deliver_pages_detailed(_config(), result.pages,
                                    smtp_factory=_factory(log),
                                    state=State(state_path))
    assert detail["notes"] == {"personal": True}
    (msg,) = log
    assert msg["Subject"] == "[boox-planner-sync] Note 3 (undated)"
    body = msg.get_body(("plain",)).get_content()
    assert "hello indexed notes" in body
    assert "undated=true" in body and "page=10" in body
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert len(names) == 1 and names[0].endswith("-undated.pdf")


def test_dated_index_entry_note_email_carries_ics_and_title(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_NOTES_OCR", "on")
    path = _indexed_planner(tmp_path)
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process_planner(path, out, State(state_path), today=date(2026, 12, 25))
    doc = pymupdf.open(path)
    _ink(doc[6], x=90, y=80 + 6 * 30 - 4)  # index entry 6 title ink
    doc.saveIncr()
    doc.close()
    process_planner(path, out, State(state_path), today=date(2026, 12, 25),
                    ocr_fn=lambda png: "party 12/22/27", ocr_enabled=True)
    doc = pymupdf.open(path)
    _ink(doc[12])  # Note 6 page
    doc.saveIncr()
    doc.close()
    result = process_planner(
        path, out, State(state_path), today=date(2026, 12, 25),
        ocr_fn=lambda png: "party notes", ocr_enabled=True)
    (note,) = [p for p in result.pages if p.kind == "note"]
    assert note.index_date == "2027-12-22"
    assert note.index_title == "party 12/22/27"
    assert len(note.entry_ics_paths) == 1
    msg = build_page_message(_config(), note)
    assert "Note 6" in msg["Subject"] and "2027-12-22" in msg["Subject"]
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert any(n.endswith(".ics") for n in names)
    assert any(n.endswith(".pdf") for n in names)


def test_index_page_itself_emails_with_entries(tmp_path):
    extract = tmp_path / "index.pdf"
    extract.write_bytes(b"%PDF-1.4 x")
    page = PageResult(
        page=1166, kind="notes-index", extract_path=extract,
        index_records=[{"note_number": 3, "title": "stuff",
                        "date": None}],
        notes_markdown="stuff", provenance={
            "date": "2026-12-25", "source": "stroke-timestamp",
            "undated": True, "page": 1167, "kind": "notes-index"})
    log = []
    detail = deliver_pages_detailed(_config(), [page],
                                    smtp_factory=_factory(log))
    assert detail["notes"] == {"personal": True}
    body = log[0].get_body(("plain",)).get_content()
    assert "Note 3 - stuff - undated" in body
    assert "source=stroke-timestamp" in body


def test_page_email_failure_queues_and_retries(tmp_path):
    extract = tmp_path / "note.pdf"
    extract.write_bytes(b"%PDF-1.4 x")
    page = PageResult(
        page=9, kind="note", meta={"note_number": 3},
        extract_path=extract, notes_markdown="hello",
        provenance={"date": "2026-12-25", "source": "fallback-today",
                    "undated": True, "page": 10, "kind": "note"})
    state = State(tmp_path / "state.json")

    def boom(host, port):
        raise OSError("smtp down")

    detail = deliver_pages_detailed(_config(), [page],
                                    smtp_factory=boom, state=state)
    assert detail["notes"] == {"personal": False}
    assert state.data["pending_deliveries"][0]["notes_email"] is True
    log = []
    assert retry_pending_deliveries(
        _config(), state, smtp_factory=_factory(log)) == 1
    assert state.data["pending_deliveries"] == []
    assert "Note 3" in log[0]["Subject"]


def test_baseline_suppresses_historical_note_ink(tmp_path):
    path = _indexed_planner(tmp_path)
    doc = pymupdf.open(path)
    _ink(doc[9])
    doc.saveIncr()
    doc.close()
    result = process_planner(path, tmp_path / "out",
                             State(tmp_path / "state.json"),
                             today=date(2026, 12, 25))
    assert result.baseline_adopted and result.pages == []


def test_flood_guard_counts_note_pages(tmp_path):
    path = _indexed_planner(tmp_path)
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process_planner(path, out, State(state_path), today=date(2026, 12, 25))
    doc = pymupdf.open(path)
    for n in range(6):
        _ink(doc[7 + n])
    doc.saveIncr()
    doc.close()
    with pytest.raises(FloodGuardError):
        process_planner(path, out, State(state_path),
                        today=date(2026, 12, 25), max_days_per_run=3)


def test_many_pages_one_aggregate_email(tmp_path):
    pages = []
    for n in (3, 4, 5):
        extract = tmp_path / f"note{n}.pdf"
        extract.write_bytes(b"%PDF-1.4 x")
        pages.append(PageResult(
            page=6 + n, kind="note", meta={"note_number": n},
            extract_path=extract, notes_markdown=f"meeting page {n}",
            provenance={"date": "2026-12-25", "source": "stroke-timestamp",
                        "undated": True, "page": 7 + n, "kind": "note"}))
    log = []
    detail = deliver_pages_detailed(_config(), pages,
                                    smtp_factory=_factory(log))
    assert detail["notes"] == {"personal": True}
    assert len(log) == 1  # ONE email, not three
    msg = log[0]
    assert "Note 3, Note 4, Note 5" in msg["Subject"]
    body = msg.get_body(("plain",)).get_content()
    for n in (3, 4, 5):
        assert f"meeting page {n}" in body
    assert len([p for p in msg.iter_attachments()]) == 3


def test_async_job_ocrs_snapshot_and_sends_one_email(tmp_path, monkeypatch):
    monkeypatch.setenv("BPS_NOTES_OCR", "on")
    from boox_planner_sync.notes_job import create_job, run_job
    path = _indexed_planner(tmp_path)
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process_planner(path, out, State(state_path), today=date(2026, 12, 25))
    doc = pymupdf.open(path)
    _ink(doc[9])   # Note 3
    _ink(doc[10])  # Note 4
    doc.saveIncr()
    doc.close()
    # Poller path: OCR deferred, day job not blocked by note OCR.
    result = process_planner(path, out, State(state_path),
                             today=date(2026, 12, 25),
                             ocr_fn=lambda png: "should not run",
                             ocr_enabled=True, defer_note_ocr=True)
    assert len(result.pages) == 2
    assert all(p.notes_markdown == "" for p in result.pages)
    job_path = create_job(path, result.pages, state_path,
                          tmp_path / "notes-jobs")
    assert job_path is not None and job_path.exists()
    log = []
    detail = run_job(job_path, ocr_fn=lambda png: "furious meeting notes",
                     smtp_factory=_factory(log), email_config=_config())
    assert detail["notes"] == {"personal": True}
    assert len(log) == 1
    body = log[0].get_body(("plain",)).get_content()
    assert body.count("furious meeting notes") == 2
    assert not job_path.parent.exists()  # cleaned up on success

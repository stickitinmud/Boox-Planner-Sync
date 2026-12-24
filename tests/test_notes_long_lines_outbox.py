"""Jan 18 long notes lines + outbox stuck-at-5.

Evidence 2026-12-24 10:12 PM email, Jan 18 day+reflect extract
cross-referenced visually: notes were 4 full-width lines
("I'm in a meeting taking notes." / "This is the next line, I'm
writing legibly now. There's no way" / "it can read all of
this.") and reflect 3 lines ("Myself." / "Fucking food." /
"Reflecting on this log that I just dropped."). OCR produced
dash garbage + 10 fragments out of order, reflect absent.
Full-width line aspect ~9:1 squashes to 384x384.
"""
import pymupdf

from boox_planner_sync.notes_ocr import (
    chunk_long_line, cluster_lines, reflect_markdown, structure_lines)
from boox_planner_sync.outbox import (
    add_entry, describe_entries, entry_reason, retireable_entries)


def _word(x, cy, width=38, height=26):
    return pymupdf.Rect(x, cy - height / 2, x + width, cy + height / 2)


def _long_line(cy=200, n_words=6):
    # Jan 18 geometry: ~265 pt wide, ~30 pt tall, word gaps ~10.
    return [_word(180 + i * 46, cy, width=36) for i in range(n_words)]


def test_long_line_chunks_at_word_gaps():
    rects = _long_line()
    crop = pymupdf.Rect(177, 182, 180 + 6 * 46, 218)
    chunks = chunk_long_line(rects, crop)
    assert len(chunks) >= 2
    # Every stroke in exactly one chunk, order preserved.
    flat = [r for _c, rs in chunks for r in rs]
    assert flat == rects
    for chunk_crop, _rs in chunks:
        assert chunk_crop.width <= 5.6 * chunk_crop.height + 6


def test_short_line_not_chunked():
    rects = [_word(200, 200), _word(248, 200)]
    crop = pymupdf.Rect(197, 182, 290, 218)
    assert chunk_long_line(rects, crop) == [(crop, rects)]


def test_fragment_clusters_merge_into_one_line():
    # Ascender-heavy words centre high, x-height words low: one
    # written line, core centres ~9 pt apart at 26 pt height.
    rects = [_word(180, 192, height=34), _word(228, 201, height=20),
             _word(276, 193, height=32), _word(324, 202, height=19),
             _word(180, 228, height=30), _word(228, 230, height=24)]
    lines = cluster_lines(rects)
    assert [len(line.rects) for line in lines] == [4, 2]


def _page_with_ink(rects):
    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    for r in rects:
        annot = page.add_rect_annot(pymupdf.Rect(*r))
        annot.update()
    return doc, page


def test_structure_lines_long_line_stitched_in_order():
    rects = [(r.x0, r.y0, r.x1, r.y1) for r in _long_line()]
    doc, page = _page_with_ink(rects)
    texts = iter(["I'm in a meeting", "taking notes."])
    calls = []

    def ocr_fn(png):
        calls.append(png)
        return {"text": next(texts), "confidence": 0.8,
                "alternatives": [], "tokens": [],
                "weakest_token": None}

    lines = structure_lines(page, pymupdf.Rect(170, 170, 440, 240),
                            ocr_fn=ocr_fn)
    assert [line.text for line in lines] == [
        "I'm in a meeting taking notes."]
    assert len(calls) == 2
    assert lines[0].confidence == 0.8


def test_reflect_markdown_separate_section():
    rects = [(60, 90, 150, 118), (60, 150, 190, 180)] + [
        (60 + i * 58, 215, 108 + i * 58, 243) for i in range(6)]
    doc, page = _page_with_ink(rects)
    texts = iter(["Myself.", "Fucking food.",
                  "Reflecting on this log", "that I just dropped."])
    md, html = reflect_markdown(
        page, ocr_fn=lambda png: {"text": next(texts),
                                  "confidence": 0.9})
    assert "Myself." in md and "Fucking food." in md
    # Stitched in order (dictionary rerank may alter a word).
    assert "Reflecting on this log that I" in md
    assert md.rstrip().endswith("dropped.")
    assert html


def test_reflect_not_in_work_email_without_work_kinds(tmp_path):
    from datetime import date

    from boox_planner_sync.email_delivery import (
        SmtpConfig, build_message)
    from boox_planner_sync.pipeline import DayResult

    extract = tmp_path / "2027-01-18.pdf"
    extract.write_bytes(b"%PDF-1.4 fake")
    day = DayResult(
        date=date(2027, 1, 18), pages=[88, 453],
        kinds=["day", "reflect"], extract_path=extract,
        ics_path=None, sequence=1,
        notes_markdown="meeting notes",
        reflect_markdown="Myself. Fucking food.",
        work_extract_path=extract, work_kinds=["day"])
    cfg = SmtpConfig(
        host="smtp.example.com", username="me@example.com",
        password="x", email_to="me@example.com",
        email_to_work="work@example.com", notes_ocr="on")
    personal = build_message(cfg, day, route="personal")
    assert "Reflect (OCR)" in personal.get_body(
        preferencelist=("plain",)).get_content()
    work = build_message(cfg, day, route="work")
    body = work.get_body(preferencelist=("plain",)).get_content()
    assert "Reflect (OCR)" not in body
    assert "Fucking food" not in body


# -- outbox -------------------------------------------------------


def test_outbox_reason_waiting_and_age():
    state = {}
    add_entry(state, "2027-01-18", files=["extracts/a.pdf"],
              routes=["personal"],
              required=["email:personal", "google"])
    state["outbox"]["2027-01-18"]["delivered"]["email:personal"] = True
    items = describe_entries(state)
    assert items[0]["reason"] == "waiting on google"
    assert items[0]["age_seconds"] is not None
    assert items[0]["created_at"]


def test_outbox_keep_server_reason_and_retireable():
    state = {}
    add_entry(state, "page-1170", files=["extracts/n.pdf"],
              routes=["personal"], required=["email:personal"],
              keep_server=True)
    entry = state["outbox"]["page-1170"]
    assert "by design" in entry_reason(entry)
    assert retireable_entries(state) == []
    entry["delivered"]["email:personal"] = True
    assert [e["key"] for e in retireable_entries(state)] == ["page-1170"]


def test_outbox_no_required_reason():
    state = {}
    add_entry(state, "2027-01-19", files=["extracts/b.pdf"],
              routes=["personal"], required=[])
    assert "no delivery adapter" in entry_reason(
        state["outbox"]["2027-01-19"])


def test_gui_status_outbox_items(tmp_path):
    from boox_planner_sync.gui import GuiApp

    app = GuiApp(repo=tmp_path, state_path=tmp_path / "state.json")
    state = {}
    add_entry(state, "2027-01-18", files=["extracts/a.pdf"],
              routes=["personal"], required=["google"])
    items = app.outbox_items(state, {})
    assert items[0]["key"] == "2027-01-18"
    assert items[0]["reason"] == "waiting on google"

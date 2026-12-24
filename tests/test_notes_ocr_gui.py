"""Notes-section OCR structure + GUI mismatch card."""
from datetime import date
from pathlib import Path

import pymupdf

from boox_planner_sync.email_delivery import SmtpConfig, build_message
from boox_planner_sync.gui import PAGE, GuiApp
from boox_planner_sync.notes_ocr import (
    NoteLine, cluster_lines, notes_ocr_mode, render_html, render_markdown,
    structure_lines,
)
from boox_planner_sync.pipeline import DayResult


def _page_with_ink(rects):
    doc = pymupdf.open()
    page = doc.new_page(width=442, height=592)
    for r in rects:
        annot = page.add_rect_annot(pymupdf.Rect(*r))
        annot.update()
    return doc, page


def test_cluster_underline_heading():
    lines = cluster_lines([
        pymupdf.Rect(200, 100, 300, 112),      # heading text
        pymupdf.Rect(198, 115, 302, 116.5),    # underline
        pymupdf.Rect(200, 140, 280, 152),      # body
    ])
    assert [line.underline for line in lines] == [True, False]


def test_structure_bullets_numbered_indent_heading():
    # heading+underline, bullet item, indented numbered, arrow marker
    rects = [
        (200, 100, 300, 112), (198, 115, 302, 116.5),
        (200, 140, 204, 144), (212, 138, 300, 150),   # bullet mark + text
        (228, 164, 320, 176),                          # indented
        (200, 190, 300, 202),
    ]
    doc, page = _page_with_ink(rects)
    texts = iter(["Meeting notes", "call bank", "1. first step", "-> follow up"])
    lines = structure_lines(page, pymupdf.Rect(190, 90, 440, 300),
                            ocr_fn=lambda png: next(texts))
    assert [(line.kind, line.level) for line in lines] == [
        ("heading", 0), ("bullet", 0), ("numbered", 1), ("text", 1)]
    md = render_markdown(lines)
    assert "## Meeting notes" in md
    assert "- call bank" in md
    assert "  1. first step" in md
    assert "  follow up" in md
    html = render_html(lines)
    assert "<h2>Meeting notes</h2>" in html and "<li>call bank</li>" in html


def test_render_nested_html():
    lines = [NoteLine("a", 0, "bullet"), NoteLine("b", 1, "bullet"),
             NoteLine("c", 0, "numbered", 1)]
    html = render_html(lines)
    assert html.count("<ul>") == 2 and "<ol>" in html


def test_notes_ocr_mode():
    assert notes_ocr_mode({}) == "work"
    assert notes_ocr_mode({"BPS_NOTES_OCR": "on"}) == "on"
    assert notes_ocr_mode({"BPS_NOTES_OCR": "off"}) == "off"


def _day(tmp_path):
    extract = tmp_path / "2026-12-24.pdf"
    extract.write_bytes(b"%PDF-fake")
    work = tmp_path / "2026-12-24-work.pdf"
    work.write_bytes(b"%PDF-fake")
    return DayResult(date=date(2026, 12, 24), pages=[0], kinds=["day"],
                     extract_path=extract, ics_path=None, sequence=1,
                     routes=["work"], work_extract_path=work,
                     work_kinds=["day"],
                     notes_markdown="- call bank",
                     notes_html="<ul><li>call bank</li></ul>")


def test_email_notes_markdown_work_default(tmp_path):
    cfg = SmtpConfig(host="smtp.example.com", email_to="me@example.com",
                     email_to_work="me@work.example.com")
    msg = build_message(cfg, _day(tmp_path), route="work")
    bodies = [p.get_content() for p in msg.walk()
              if p.get_content_type() in ("text/plain", "text/html")]
    # HTML is primary by default (Sean 2026-12-24): plain part is
    # clean readable text, Markdown syntax only in markdown/both.
    assert any("Notes (OCR):" in b and "\u2022 call bank" in b for b in bodies)
    assert any("<li>call bank</li>" in b for b in bodies)
    # attachment unchanged
    assert any(p.get_content_type() == "application/pdf" for p in msg.walk())


def test_email_notes_off_and_personal_default(tmp_path):
    day = _day(tmp_path)
    day.routes = ["personal"]
    cfg = SmtpConfig(host="smtp.example.com", email_to="me@example.com",
                     email_to_work="me@work.example.com")
    msg = build_message(cfg, day, route="personal")
    assert "call bank" not in msg.get_body(("plain",)).get_content()
    cfg.notes_ocr = "off"
    msg = build_message(cfg, _day(tmp_path), route="work")
    assert "call bank" not in msg.get_body(("plain",)).get_content()


def test_gui_mismatch_card_hidden_by_default(tmp_path):
    assert 'id="checklist-card" hidden' in PAGE
    assert "auto-merge" in PAGE and "below the fuzzy threshold" in PAGE
    app = GuiApp(repo=tmp_path, environ={})
    assert app.checklist_mismatches()["enabled"] is False
    assert app.status()["checklist_enabled"] is False
    app2 = GuiApp(repo=tmp_path, environ={"BPS_CHECKLIST": "on"})
    assert app2.checklist_mismatches()["enabled"] is True

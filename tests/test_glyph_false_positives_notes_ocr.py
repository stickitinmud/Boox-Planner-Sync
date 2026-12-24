"""Handwriting in Top Priorities is not circle/triangle; notes OCR."""
import math
import pymupdf
from boox_planner_sync.glyphs import detect_task_glyphs, glyph_tag_lines, page_glyphs
from boox_planner_sync.zones import derive_zones
from tests.test_zones_tasks import day_page, ink

def _circle_pts(cx, cy, r=5):
    return [(cx + r*math.cos(a), cy + r*math.sin(a)) for a in [i*math.pi/6 for i in range(13)]]

def test_handwritten_letters_not_circle_triangle():
    doc = pymupdf.open(); page = day_page(doc); zones = derive_zones(page)
    cy = zones.tasks[1].center_y
    # word "good day": small o/a letters close together on item 2 row
    for cx in (200, 214, 228):
        ink(page, _circle_pts(cx, cy, 4.5))
    ink(page, [(244, cy-5), (238, cy+5), (250, cy+5), (244, cy-5)])  # letter A-ish
    ink(page, [(258, cy-5), (258, cy+5), (266, cy+5)])
    kinds = [g.kind for g in page_glyphs(page) if g.zone == "top-priorities"]
    assert "circle" not in kinds and "triangle" not in kinds

def test_isolated_glyph_still_detected():
    doc = pymupdf.open(); page = day_page(doc); zones = derive_zones(page)
    cy = zones.tasks[3].center_y
    ink(page, [(300, cy-8), (288, cy+7), (312, cy+7), (300, cy-8)])
    assert ("triangle", 4) in [(g.kind, g.item_index) for g in page_glyphs(page)]

def test_tag_lines_deduped():
    rec = {"glyph": "circle", "zone": "top-priorities", "item": 4}
    assert glyph_tag_lines([rec, dict(rec)]) == ["○ circle [zone=top-priorities, item 4]"]

def test_work_only_includes_notes_and_checklist(tmp_path):
    from datetime import date
    from boox_planner_sync.email_delivery import SmtpConfig, build_message
    from boox_planner_sync.pipeline import DayResult
    extract = tmp_path / "2027-01-04.pdf"; extract.write_bytes(b"%PDF-fake")
    day = DayResult(date=date(2027,1,4), pages=[0], kinds=["day"],
                    extract_path=extract, ics_path=None, sequence=1,
                    notes_markdown="- note text", notes_html="<ul><li>note text</li></ul>",
                    checkbox_reports=[{"slot":1,"state":"open","text":"buy milk",
                                       "box_source":"printed","mark":"none"}])
    cfg = SmtpConfig(host="x", email_to="me@example.com",
                     email_to_work="work@example.com", work_only=True,
                     notes_ocr="work", checklist_email="work")
    body = build_message(cfg, day, extract_pdf=b"%PDF").get_body(("plain",)).get_content()
    assert "note text" in body and "buy milk" in body

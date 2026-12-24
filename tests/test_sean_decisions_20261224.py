"""Sean decisions 2026-12-24: half-hour brackets, report-only email
glyph, printed+hand-drawn checkboxes, email address OCR, multipart."""
from datetime import date

import pymupdf

from boox_planner_sync.addresses import correct_domain, recognize_addresses
from boox_planner_sync.checklist import (
    checkbox_report, classify_mark, classify_slots, planner_slots)
from boox_planner_sync.envelope import detect_envelopes, envelope_mode, envelope_report
from boox_planner_sync.glyphs import HourRow, bracket_increment_minutes, round_to_increment
from boox_planner_sync.zones import PageZones, TaskItem, Zone


def test_bracket_rounding_half_hour_default():
    assert bracket_increment_minutes({}) == 30
    assert bracket_increment_minutes({"BPS_BRACKET_INCREMENT_MINUTES": "15"}) == 15
    assert bracket_increment_minutes({"BPS_BRACKET_INCREMENT_MINUTES": "7"}) == 30
    # Measured 4:07 PM -> 4:00 (deadband), 5:15 -> 5:30 tie up,
    # 5:45 -> 6:00. No quarter hours survive.
    assert round_to_increment(16 * 60 + 7) == 16 * 60
    assert round_to_increment(17 * 60 + 15) == 17 * 60 + 30
    assert round_to_increment(17 * 60 + 45) == 18 * 60
    assert round_to_increment(17 * 60 + 45, 15) == 17 * 60 + 45


def _rows():
    return [HourRow(hour=h, minute=0,
                    label_rect=pymupdf.Rect(44, 50 + (h - 8) * 28, 70, 62 + (h - 8) * 28),
                    center_y=56 + (h - 8) * 28, spacing=28.0)
            for h in range(8, 21)]


def test_envelope_report_only_and_checkbox_tick_not_envelope():
    assert envelope_mode({}) == "report"
    assert envelope_mode({"BPS_ENVELOPE_MODE": "draft"}) == "draft"
    rows = _rows()
    # Tick inside a printed Top Priorities checkbox (right side):
    # never an envelope, even with exclusion rects supplied.
    box = pymupdf.Rect(300, 60, 311, 71)
    tick = [pymupdf.Rect(301, 64, 305, 70), pymupdf.Rect(305, 62, 310, 70)]
    assert detect_envelopes(tick, rows, exclude_rects=[box]) == []
    # X in checkbox likewise.
    x = [pymupdf.Rect(301, 61, 310, 70), pymupdf.Rect(301, 61, 310, 70)]
    assert detect_envelopes(x, rows, exclude_rects=[box]) == []
    # Real envelope in margin: outline + chevron flap.
    y = rows[5].center_y  # 1:00 PM
    env = [pymupdf.Rect(8, y - 7, 32, y + 7),      # outline
           pymupdf.Rect(9, y - 7, 31, y + 1)]       # flap chevron bounds
    glyphs = detect_envelopes(env, rows, exclude_rects=[box])
    assert [g.kind for g in glyphs] == ["envelope"]
    report = envelope_report(glyphs, {id(glyphs[0]): "hello"}, mode="report")
    assert report[0]["hour"] == "1:00 PM"
    assert report[0]["zone"] == "margin"
    assert report[0]["nearby_text"] == "hello"
    assert report[0]["report_only"] is True and report[0]["triggered"] is False
    assert "email-draft" in report[0]["would_trigger"]


def _zones_with_printed():
    tasks = [
        TaskItem(index=1, checkbox_rect=pymupdf.Rect(300, 60, 311, 71),
                 row_rect=pymupdf.Rect(294, 54, 438, 78)),
        TaskItem(index=2, checkbox_rect=pymupdf.Rect(300, 84, 311, 95),
                 row_rect=pymupdf.Rect(294, 78, 438, 102)),
    ]
    return PageZones(page_kind="day", tasks=tasks, zones=[
        Zone("top-priorities", pymupdf.Rect(294, 40, 442, 110))])


def _box_stroke(x, y, s=11):
    pts = [(x, y), (x + s, y), (x + s, y + s), (x, y + s), (x, y)]
    return pymupdf.Rect(x, y, x + s, y + s), pts


def test_printed_x_tick_and_hand_drawn_boxes():
    zones = _zones_with_printed()
    rects, lines = [], []
    # Printed slot 1: X mark. Slot 2: tick.
    rects += [pymupdf.Rect(301, 61, 310, 70), pymupdf.Rect(301, 61, 310, 70)]
    lines += [[(301, 61), (310, 70)], [(310, 61), (301, 70)]]
    rects += [pymupdf.Rect(301, 88, 310, 94)]
    lines += [[(301, 90), (304, 94), (310, 86)]]
    # Writing beside printed items ("1", "2").
    rects += [pymupdf.Rect(316, 62, 322, 70), pymupdf.Rect(316, 86, 322, 94)]
    lines += [[(318, 62), (318, 70)], [(316, 86), (322, 86), (316, 94), (322, 94)]]
    # Three hand-drawn boxes below, third checked.
    for n, y in enumerate((116, 140, 164)):
        r, pts = _box_stroke(300, y)
        rects.append(r); lines.append(pts)
        rects.append(pymupdf.Rect(316, y + 2, 340, y + 9))  # item writing
        lines.append([(316, y + 5), (340, y + 5)])
    rects.append(pymupdf.Rect(301, 168, 310, 174))  # tick in 3rd hand box
    lines.append([(301, 171), (304, 174), (310, 166)])

    page = pymupdf.open().new_page(width=442, height=592)
    slots = planner_slots(date(2027, 1, 3), page, 1, zones,
                          rects=rects, polylines=lines)
    assert [s.box_source for s in slots] == (
        ["printed", "printed", "hand-drawn", "hand-drawn", "hand-drawn"])
    states = classify_slots(slots, rects, polylines=lines)
    report = checkbox_report(slots, states, rects, lines)
    by = [(r["box_source"], r["state"], r["mark"]) for r in report]
    assert by[0] == ("printed", "done", "x")
    assert by[1] == ("printed", "done", "tick")
    assert by[2] == ("hand-drawn", "open", "none")
    assert by[3] == ("hand-drawn", "open", "none")
    assert by[4] == ("hand-drawn", "done", "tick")


def test_classify_mark_x_vs_tick():
    box = pymupdf.Rect(0, 0, 11, 11)
    assert classify_mark(box, [pymupdf.Rect(1, 1, 10, 10)] * 2,
                         [[(1, 1), (10, 10)], [(10, 1), (1, 10)]]) == "x"
    assert classify_mark(box, [pymupdf.Rect(1, 3, 10, 9)],
                         [[(1, 6), (4, 9), (10, 2)]]) == "tick"
    assert classify_mark(box, []) == "none"


def test_email_address_domain_correction_and_two_line():
    assert correct_domain("gmail.cam") == ("gmail.com", True)
    assert correct_domain("gmail.chem")[0] == "gmail.com"
    assert correct_domain("gmail.com") == ("gmail.com", False)
    assert correct_domain("vtg.com") == ("vtg.com", False)
    found = recognize_addresses(["write to sean.test", "@gmail.cam"])
    assert [f["address"] for f in found] == ["sean.test@gmail.com"]
    assert found[0]["domain_corrected"] is True
    assert found[0]["lines"] == [0, 1]
    found = recognize_addresses(["mail me at bob@example.chem please"])
    assert found[0]["address"] == "bob@example.com"
    # Local part preserved exactly.
    found = recognize_addresses(["Sean.Stockemer+tag@gmai1.com"])
    assert found[0]["address"] == "Sean.Stockemer+tag@gmail.com"


def test_email_multipart_report_and_notes_same_structure():
    from boox_planner_sync.email_delivery import SmtpConfig, build_message
    from boox_planner_sync.pipeline import DayResult
    day = DayResult(
        date=date(2027, 1, 3), pages=[0], kinds=["day"],
        extract_path=None, ics_path=None, sequence=0,
        notes_markdown="- one\n  - nested", notes_html="<ul><li>one<ul><li>nested</li></ul></li></ul>",
        envelope_reports=[{"zone": "margin", "hour": "1:00 PM",
                           "position": [8, 1, 32, 15], "nearby_text": "hi",
                           "would_trigger": "email-draft", "mode": "report",
                           "triggered": False, "report_only": True}],
        checkbox_reports=[{"slot": 1, "box_source": "printed",
                           "state": "done", "mark": "x"}],
        email_addresses=[{"address": "a@gmail.com", "raw": "a@gmail.cam",
                          "domain_corrected": True}])
    cfg = SmtpConfig(host="smtp.example.com", email_from="p@example.com",
                     email_to="me@example.com", notes_ocr="on")
    msg = build_message(cfg, day, extract_pdf=b"%PDF-fake", route="personal")
    plain = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    for text in (plain, html):
        assert "Recognition report" in text
        assert "✉ envelope [zone=margin, 1:00 PM] seen" in text and "not triggered" in text
        assert "printed" in text and "a@gmail.com" in text
        assert "one" in text and "nested" in text
    # HTML primary by default: clean plain bullets, HTML list.
    assert "\u2022 one" in plain and "<li>one" in html
    cfg.email_format = "both"
    plain = build_message(cfg, day, extract_pdf=b"%PDF-fake",
                          route="personal").get_body(("plain",)).get_content()
    assert "- one" in plain
    # No duplication: report heading once per part.
    assert plain.count("Recognition report") == 1
    assert html.count("Recognition report") == 1

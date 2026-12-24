"""Page zones + Top Priorities tasks (real-page geometry).

Day page 442.2x592.44: time labels x~39.8-65.2, hour rows every
28.3pt from 8 AM, Top Priorities heading x=172.5 with 8 printed
checkboxes (7x9pt) every 14.2pt starting y=48.4.
"""

import json
from datetime import date

import pymupdf

from boox_planner_sync.glyphs import (
    configured_glyph_actions,
    detect_task_glyphs,
    glyph_action_records,
    page_glyphs,
    task_records,
)
from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State
from boox_planner_sync.zones import derive_zones

HOURS = [
    (8, "8 AM"),
    (9, "9 AM"),
    (10, "10 AM"),
    (11, "11 AM"),
    (12, "12 PM"),
    (13, "1 PM"),
    (14, "2 PM"),
    (15, "3 PM"),
    (16, "4 PM"),
    (17, "5 PM"),
    (18, "6 PM"),
    (19, "7 PM"),
    (20, "8 PM"),
]


def day_page(doc):
    page = doc.new_page(width=442.2, height=592.44)
    page.insert_text((46, 24), "2027")
    page.insert_text((39.7, 42), "Schedule")
    for i, (_h, label) in enumerate(HOURS):
        page.insert_text((39.8, 57.3 + i * 28.3), label)
    page.insert_text((172.5, 42), "Top priorities")
    writer = pymupdf.TextWriter(page.rect)
    font = pymupdf.Font("cjk")
    for i in range(8):
        writer.append((172.5, 57.3 + i * 14.2), "□", font=font, fontsize=9)
    writer.write_text(page)
    page.insert_text((87, 454), "January")
    page.insert_text((45, 520), "10 11 12")
    return page


def ink(page, points):
    page.add_ink_annot([points]).update()


def test_zones_derived_from_printed_page():
    doc = pymupdf.open()
    zones = derive_zones(day_page(doc))
    assert zones.page_kind == "day"
    assert len(zones.tasks) == 8
    assert zones.zone_at(20, 195) == "margin"
    assert zones.zone_at(100, 195) == "schedule"
    assert zones.zone_at(300, 95) == "top-priorities"  # triangle spot
    assert zones.zone_at(300, 300) == "schedule"  # below priorities
    assert zones.zone_at(100, 18) == "header"
    assert zones.zone_at(100, 500) == "mini-calendar"
    assert zones.task_at_y(zones.tasks[2].center_y).index == 3


def test_notes_reflect_zones():
    doc = pymupdf.open()
    for heading, kind in [("Reflect", "reflect"), ("Notes", "notes")]:
        page = doc.new_page(width=442.2, height=592.44)
        page.insert_text((264, 24), heading)
        page.insert_text((39.7, 42), "Daily log")
        zones = derive_zones(page)
        assert zones.page_kind == kind
        assert zones.zone_at(200, 300) == kind
        assert zones.tasks == []


def test_checked_task_and_zone_glyphs():
    doc = pymupdf.open()
    page = day_page(doc)
    zones = derive_zones(page)
    box2 = zones.tasks[1].checkbox_rect
    # Hand check over checkbox 2: dip then rise right.
    ink(page, [(box2.x0 + 1, box2.y0 + 4), (box2.x0 + 3, box2.y1 - 1), (box2.x1 + 6, box2.y0 - 3)])
    # Writing on item 2 row.
    ink(page, [(190, box2.y0 + 6), (230, box2.y0 + 3), (270, box2.y0 + 6)])
    # Triangle in priorities at item 4 height.
    cy = zones.tasks[3].center_y
    ink(page, [(300, cy - 8), (288, cy + 7), (312, cy + 7), (300, cy - 8)])
    # Margin plus at 1 PM stays a schedule glyph.
    ink(page, [(20, 188), (20, 202)])
    ink(page, [(12, 195), (30, 195)])

    glyphs = page_glyphs(page)
    by_kind = {(g.kind, g.zone, g.item_index) for g in glyphs}
    assert ("checked-task", "top-priorities", 2) in by_kind
    assert ("triangle", "top-priorities", 4) in by_kind
    assert ("plus", "margin", None) in by_kind

    records = task_records(
        [g.rects[0] for g in glyphs] + [pymupdf.Rect(190, box2.y0, 270, box2.y1)],
        glyphs,
        zones,
        configured_glyph_actions({}),
    )
    item2 = next(r for r in records if r["item"] == 2)
    assert item2["checked"] is True and item2["text"] is None
    assert "task-done" in item2["actions"]
    item4 = next(r for r in records if r["item"] == 4)
    assert item4["checked"] is False and item4["glyphs"] == ["triangle"]
    assert all(r["item"] != 1 for r in records)  # empty slot, no task


def test_check_false_positives():
    doc = pymupdf.open()
    page = day_page(doc)
    zones = derive_zones(page)
    box = zones.tasks[0].checkbox_rect
    # Slash through box, horizontal stroke, square around box: no check.
    ink(page, [(box.x0, box.y1), (box.x1 + 4, box.y0 - 2)])
    box3 = zones.tasks[2].checkbox_rect
    ink(page, [(box3.x0 - 2, box3.y0 + 4), (box3.x1 + 8, box3.y0 + 4)])
    glyphs, _used = detect_task_glyphs(
        [
            pymupdf.Rect(box.x0, box.y0 - 2, box.x1 + 4, box.y1),
            pymupdf.Rect(box3.x0 - 2, box3.y0 + 3, box3.x1 + 8, box3.y0 + 5),
        ],
        [
            [(box.x0, box.y1), (box.x1 + 4, box.y0 - 2)],
            [(box3.x0 - 2, box3.y0 + 4), (box3.x1 + 8, box3.y0 + 4)],
        ],
        zones,
    )
    assert glyphs == []


def test_glyph_records_carry_zone_and_item():
    doc = pymupdf.open()
    page = day_page(doc)
    zones = derive_zones(page)
    box = zones.tasks[0].checkbox_rect
    ink(page, [(box.x0 + 1, box.y0 + 4), (box.x0 + 3, box.y1 - 1), (box.x1 + 6, box.y0 - 3)])
    records = glyph_action_records(page_glyphs(page), configured_glyph_actions({}))
    assert records == [
        {
            "glyph": "checked-task",
            "action": "task-done",
            "zone": "top-priorities",
            "item": 1,
            "tag": "☑ checked-task [zone=top-priorities, item 1]",
        }
    ]


def test_pipeline_tasks_in_manifest_and_state(tmp_path):
    src = tmp_path / "planner.pdf"
    doc = pymupdf.open()
    page = day_page(doc)
    page.insert_text((209, 24), "Friday, 1 January 2027")
    doc.save(src)
    doc.close()

    out, state = tmp_path / "out", State(tmp_path / "state.json")
    assert process(src, out, state, ocr_enabled=False).initialized

    doc = pymupdf.open(src)
    page = doc[0]
    zones = derive_zones(page)
    box = zones.tasks[0].checkbox_rect
    ink(page, [(box.x0 + 1, box.y0 + 4), (box.x0 + 3, box.y1 - 1), (box.x1 + 6, box.y0 - 3)])
    ink(page, [(190, box.y0 + 6), (250, box.y0 + 3)])
    new = tmp_path / "planner2.pdf"
    doc.save(new)
    doc.close()

    result = process(new, out, state, ocr_enabled=False)
    assert len(result.days) == 1
    day = result.days[0]
    assert day.date == date(2027, 1, 1)
    assert day.tasks and day.tasks[0]["item"] == 1 and day.tasks[0]["checked"]
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["days"][0]["tasks"] == day.tasks
    assert state.day("2027-01-01")["tasks"] == day.tasks


def test_multiline_glyph_spans_both_lines_one_item():
    """Bullet journal: tall glyph beside a two-line note = one item."""
    doc = pymupdf.open()
    page = day_page(doc)
    zones = derive_zones(page)
    top, bottom = zones.tasks[2], zones.tasks[3]  # items 3 and 4
    # Tall triangle spanning both lines, ink on both lines.
    ink(
        page,
        [
            (300, top.center_y - 6),
            (290, bottom.center_y + 6),
            (310, bottom.center_y + 6),
            (300, top.center_y - 6),
        ],
    )
    ink(page, [(190, top.center_y), (260, top.center_y - 2)])
    ink(page, [(190, bottom.center_y), (240, bottom.center_y - 2)])
    glyphs = page_glyphs(page)
    tri = next(g for g in glyphs if g.kind == "triangle")
    assert (tri.item_index, tri.item_end_index, tri.line_span) == (3, 4, 2)
    records = task_records(
        [
            pymupdf.Rect(190, top.center_y - 3, 260, top.center_y + 3),
            pymupdf.Rect(190, bottom.center_y - 3, 240, bottom.center_y + 3),
        ],
        glyphs,
        zones,
        configured_glyph_actions({}),
    )
    assert len(records) == 1
    assert records[0]["item"] == 3 and records[0]["items"] == [3, 4]
    assert records[0]["line_span"] == 2 and records[0]["has_ink"] is True
    assert records[0]["extent"][0] <= top.center_y < bottom.center_y <= records[0]["extent"][1]
    rec = next(
        r
        for r in glyph_action_records(glyphs, configured_glyph_actions({}))
        if r["glyph"] == "triangle"
    )
    assert rec["item"] == 3 and rec["item_end"] == 4 and rec["line_span"] == 2


def test_tall_square_bullet_multiline_and_single_line_unchanged():
    doc = pymupdf.open()
    page = day_page(doc)
    zones = derive_zones(page)
    a, b = zones.tasks[0], zones.tasks[1]
    # Tall rectangle bullet over items 1-2.
    ink(
        page,
        [
            (290, a.center_y - 6),
            (308, a.center_y - 6),
            (308, b.center_y + 6),
            (290, b.center_y + 6),
            (290, a.center_y - 6),
        ],
    )
    # Normal square on item 5 stays single-line.
    cy = zones.tasks[4].center_y
    ink(page, [(290, cy - 6), (302, cy - 6), (302, cy + 6), (290, cy + 6), (290, cy - 6)])
    glyphs = [g for g in page_glyphs(page) if g.kind == "square"]
    assert [(g.item_index, g.line_span) for g in glyphs] == [(1, 2), (5, 1)]

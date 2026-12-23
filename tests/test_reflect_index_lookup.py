"""Reflect positional dates, indexed-note dates, circled-X audit
rate, Google calendar lookup dedupe, Graph-unconfigured wording."""

from __future__ import annotations

import json
import math
from datetime import date

import pymupdf

from boox_planner_sync.glyphs import HourRow, detect_glyphs
from boox_planner_sync.google_adapter import GoogleClient, GoogleConfig
from boox_planner_sync.gui import GuiApp
from boox_planner_sync.pagemap import derive_page_map
from boox_planner_sync.pipeline import process as process_planner
from boox_planner_sync.state import State as SyncState

DAYS = [date(2027, 1, d) for d in range(1, 6)]


def _page(doc, lines):
    page = doc.new_page(width=442, height=592)
    for i, line in enumerate(lines):
        page.insert_text((40, 40 + i * 22), line, fontsize=11)
    return page


def _ink(page, x=90, y=200):
    annot = page.add_ink_annot([[(x, y), (x + 60, y + 2), (x + 120, y)]])
    annot.update()


def test_reflect_section_dates_by_position_never_today(tmp_path):
    doc = pymupdf.open()
    _page(doc, ["Planner 2027"])
    for d in DAYS:  # dated day pages, no links to reflect section
        _page(
            doc, ["2027", "January", f"{d.strftime('%A')}, {d.day}", "Schedule", "Top priorities"]
        )
    for _ in DAYS:  # undated reflect section, 437+i shape
        _page(doc, ["Reflect", "Grateful for", "Daily log"])
    for _ in DAYS:
        _page(doc, ["Notes"])
    path = tmp_path / "planner.pdf"
    doc.save(path)
    doc.close()
    with pymupdf.open(path) as opened:
        page_map = derive_page_map(opened)
    reflect = [info for info in page_map.pages.values() if info.kind == "reflect"]
    assert [info.date for info in reflect] == DAYS
    assert all(info.meta["source"] == "section-position" for info in reflect)

    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process_planner(path, out, SyncState(state_path), today=date(2026, 12, 23))
    doc = pymupdf.open(path)
    _ink(doc[1 + 5 + 2])  # third reflect page only
    doc.saveIncr()
    doc.close()
    result = process_planner(path, out, SyncState(state_path), today=date(2026, 12, 23))
    assert [d.date for d in result.days] == [date(2027, 1, 3)]
    assert result.days[0].provenance["source"] == "link-target"
    assert result.days[0].provenance["undated"] is False


def _indexed_planner(tmp_path):
    doc = pymupdf.open()
    _page(doc, ["Planner 2027"])
    for d in DAYS:
        _page(
            doc, ["2027", "January", f"{d.strftime('%A')}, {d.day}", "Schedule", "Top priorities"]
        )
    index = doc.new_page(width=442, height=592)
    index.insert_text((40, 40), "Notes Index", fontsize=14)
    for n in range(1, 7):
        index.insert_text((40, 80 + n * 30), f"{n:02d}", fontsize=11)
    for n in range(1, 7):
        _page(doc, [f"Note {n}"])
    index = doc[6]
    for n in range(1, 7):
        y = 80 + n * 30
        index.insert_link(
            {
                "kind": pymupdf.LINK_GOTO,
                "from": pymupdf.Rect(39, y - 11, 70, y + 4),
                "page": 6 + n,
                "to": pymupdf.Point(0, 0),
            }
        )
    path = tmp_path / "planner.pdf"
    doc.save(path)
    doc.close()
    return path


def test_indexed_notes_undated_fallback_and_dated_entry(tmp_path):
    path = _indexed_planner(tmp_path)
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    process_planner(path, out, SyncState(state_path), today=date(2026, 12, 23))
    doc = pymupdf.open(path)
    for n in (1, 2, 6):  # title ink beside entries 1, 2 and 6
        _ink(doc[6], x=90, y=80 + n * 30 - 4)
    doc.saveIncr()
    doc.close()
    titles = iter(["first thing", "second thing", "dated 12/22/27"])
    result = process_planner(
        path,
        out,
        SyncState(state_path),
        today=date(2026, 12, 23),
        ocr_fn=lambda png: next(titles),
        ocr_enabled=True,
    )
    page = result.pages[0]
    assert page.kind == "notes-index"
    records = {r["note_number"]: r for r in page.index_records}
    assert records[1]["date"] is None and records[2]["date"] is None
    assert records[1]["provenance"]["undated"] is True
    assert records[1]["provenance"]["date"] == "2026-12-23"  # flagged fallback only
    assert records[6]["date"] == "2027-12-22"
    assert records[6]["provenance"]["source"] == "index-entry-date"
    assert page.entry_events[0]["date"] == "2027-12-22"
    ics = page.entry_ics_paths[0].read_text()
    assert "UID:planner-note-6-2027-12-22@boox-planner-sync" in ics
    assert "DTSTART;VALUE=DATE:20271222" in ics
    # Mixed dated/undated index extract stays undated-fallback.
    assert page.provenance["undated"] is True

    # Ink on the dated note page itself inherits the entry date.
    doc = pymupdf.open(path)
    _ink(doc[12])
    doc.saveIncr()
    doc.close()
    result = process_planner(path, out, SyncState(state_path), today=date(2026, 12, 23))
    note = result.pages[0]
    assert note.kind == "note"
    assert note.provenance["date"] == "2027-12-22"
    assert note.provenance["source"] == "index-entry-date"
    assert "2027-12-22-note" in note.extract_path.name


ROWS = [
    HourRow(
        h,
        0,
        pymupdf.Rect(39.8, 53.3 + (h - 8) * 28.3 - 5, 65.2, 53.3 + (h - 8) * 28.3 + 5),
        53.3 + (h - 8) * 28.3,
        28.3,
    )
    for h in range(8, 21)
]


def _rect(pts):
    return pymupdf.Rect(
        min(p[0] for p in pts),
        min(p[1] for p in pts),
        max(p[0] for p in pts),
        max(p[1] for p in pts),
    )


def _loop(cx, cy, rx, ry, rot=0.0, tail=0.9, gap=0.0):
    pts, start = [], -0.6 + gap
    for i in range(41):
        a = start + (2 * math.pi - gap + tail) * i / 40
        x, y = rx * math.cos(a), ry * math.sin(a)
        pts.append(
            (cx + x * math.cos(rot) - y * math.sin(rot), cy + x * math.sin(rot) + y * math.cos(rot))
        )
    return pts


def _kinds(strokes):
    return [g.kind for g in detect_glyphs([_rect(s) for s in strokes], ROWS, strokes=strokes)]


def test_circled_x_audit_grid_rate_and_negatives():
    cases = {}
    for rx, ry in [(7, 9), (9, 12), (11, 14), (14, 17), (17, 20), (20, 14), (8, 18), (16, 10)]:
        cases[f"size{rx}x{ry}"] = [
            _loop(18, 195, rx, ry),
            [(18 - rx, 195 - ry), (18 + rx, 195 + ry)],
            [(18 + rx, 195 - ry), (18 - rx, 195 + ry)],
        ]
    for rot in (-0.6, -0.35, 0.0, 0.35, 0.6):
        cases[f"rot{rot}"] = [
            _loop(18, 195, 11, 14, rot=rot),
            [(7, 181), (29, 209)],
            [(29, 181), (7, 209)],
        ]
    for gap in (0.5, 1.0, 1.5, 2.0):
        cases[f"gap{gap}"] = [
            _loop(18, 195, 11, 14, gap=gap, tail=0.0),
            [(7, 181), (29, 209)],
            [(29, 181), (7, 209)],
        ]
    for arm in (0.6, 0.75, 0.9, 1.0, 1.3):
        dx, dy = 11 * arm, 14 * arm
        cases[f"arm{arm}"] = [
            _loop(18, 195, 11, 14),
            [(18 - dx, 195 - dy), (18 + dx, 195 + dy)],
            [(18 + dx, 195 - dy), (18 - dx, 195 + dy)],
        ]
    for off in ((3, 0), (-3, 2), (5, 4), (0, 6)):
        cx, cy = 18 + off[0], 195 + off[1]
        cases[f"xoff{off}"] = [
            _loop(18, 195, 11, 14),
            [(cx - 11, cy - 14), (cx + 11, cy + 14)],
            [(cx + 11, cy - 14), (cx - 11, cy + 14)],
        ]
    full = _loop(18, 195, 11, 14, tail=0.0)
    cases["curvedX"] = [
        _loop(18, 195, 11, 14),
        [(7, 181), (20, 195), (29, 209)],
        [(29, 181), (16, 195), (7, 209)],
    ]
    cases["twoStrokeLoop"] = [full[:21], full[20:], [(7, 181), (29, 209)], [(29, 181), (7, 209)]]
    cases["smallXbigLoop"] = [
        _loop(18, 195, 16, 19),
        [(12, 188), (24, 202)],
        [(24, 188), (12, 202)],
    ]
    cases["segmentedArm"] = [
        _loop(18, 195, 11, 14),
        [(7, 181), (15, 192)],
        [(21, 198), (29, 209)],
        [(29, 181), (7, 209)],
    ]
    cases["allOneStroke"] = [_loop(18, 195, 11, 14) + [(7, 181), (29, 209), (29, 181), (7, 209)]]
    hits = sum("circle-x" in _kinds(s) for s in cases.values())
    # Synthetic audit grid: 31/31 after widening (was 24/28 on the
    # original 28-case grid). Synthetic rate, not a real-ink claim.
    assert hits == len(cases) == 31
    negatives = {
        "plus": [[(18, 184), (18, 206)], [(8, 195), (28, 195)]],
        "squareSlash": [
            [(8, 185), (28, 185), (28, 205), (8, 205), (8, 185)],
            [(8, 185), (28, 205)],
        ],
        "triangle": [[(18, 184), (28, 206), (8, 206), (18, 184)]],
        "emptyLoop": [_loop(18, 195, 11, 14)],
        "oneDiagonal": [_loop(18, 195, 11, 14), [(7, 181), (29, 209)]],
        "writingLoop": [_loop(80, 197, 9, 11), [(80, 196), (110, 197), (140, 196)]],
        "bracket": [[(62, 182), (34, 182), (33, 195), (34, 214), (62, 214)]],
    }
    assert all("circle-x" not in _kinds(s) for s in negatives.values())


def test_google_lookup_adopts_existing_bracket_event(tmp_path):
    calls = []
    existing = {
        "id": "accepted-invite-id",
        "iCalUID": "planner-2027-01-12-1300@boox-planner-sync",
        "summary": "[boox-planner-sync] Planner 2027-01-12 1:00 PM-2:00 PM",
        "start": {"dateTime": "2027-01-12T13:00:00+01:00"},
        "end": {"dateTime": "2027-01-12T14:00:00+01:00"},
    }

    def transport(method, url, headers, body=None):
        calls.append((method, url, body))
        if method == "GET" and "/events/" in url:
            return 404, {"error": {"code": 404, "message": "not found"}}
        if method == "GET" and "timeMin" in url:
            return 200, {"items": [existing]}
        return 200, {}

    client = GoogleClient(
        GoogleConfig(
            token_file=tmp_path / "t.json", calendar_id="onyx@example", timezone="Europe/Berlin"
        ),
        transport=transport,
    )
    (tmp_path / "t.json").write_text(json.dumps({"access_token": "test"}))
    event_id = client.upsert_event(
        {
            "UID": "planner-2027-01-12-1300@boox-planner-sync",
            "SUMMARY": "Planner 2027-01-12 1:00 PM-2:00 PM",
            "DESCRIPTION": "x",
            "DTSTART": "20270112T130000",
            "DTEND": "20270112T140000",
        }
    )
    assert event_id == "accepted-invite-id"
    assert [c[0] for c in calls] == ["GET", "GET", "PUT"]  # no POST duplicate
    assert calls[-1][2]["id"] == "accepted-invite-id"


def test_graph_unconfigured_stated_plainly(tmp_path):
    (tmp_path / "state").mkdir()
    app = GuiApp(repo=tmp_path, environ={}, runner=lambda *a, **k: None)
    assert app.route_info({})["graph_status"].startswith("not configured")
    assert "email/CalDAV only" in app.route_info({})["graph_status"]

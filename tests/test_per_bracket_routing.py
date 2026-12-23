"""Per-bracket routing + small bracket + AMPM rule (real Jan 12).

Brackets 1-2 PM circled-X, 3-4 PM circled-X, 5-6 PM no circled-X
("Not Work"), 7-8 PM circled-X with a small tight bracket. The work
email attached 1300/1500/1700: the 5 PM personal bracket leaked to
work and the 7 PM work bracket was missed entirely.
"""

import math
from datetime import date, timedelta

import pymupdf

from boox_planner_sync.email_delivery import SmtpConfig, build_message
from boox_planner_sync.glyphs import HourRow, detect_glyphs
from boox_planner_sync.google_adapter import _day_payloads as google_payloads
from boox_planner_sync.graph_adapter import _day_payloads as graph_payloads
from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State

DAY = date(2027, 1, 12)  # Tuesday
DATES = [DAY + timedelta(days=i) for i in range(3)]
HOURS = [
    "8 AM",
    "9 AM",
    "10 AM",
    "11 AM",
    "12 PM",
    "1 PM",
    "2 PM",
    "3 PM",
    "4 PM",
    "5 PM",
    "6 PM",
    "7 PM",
    "8 PM",
]
# Row centres: 8 AM at 53.3, spacing 28.3 (real planner geometry).
CENTER = {label: 53.3 + i * 28.3 for i, label in enumerate(HOURS)}


def build_planner(path):
    doc = pymupdf.open()
    doc.new_page(width=442.2, height=592.44).insert_text((40, 60), "Planner 2027")
    idx = {"day": {}, "notes": {}, "reflect": {}}
    for d in DATES:
        idx["day"][d] = doc.page_count
        page = doc.new_page(width=442.2, height=592.44)
        page.insert_text((40, 24), d.strftime("%A %-d %B %Y"))
        page.insert_text((39.7, 42), "Schedule")
        for i, label in enumerate(HOURS):
            page.insert_text((39.8, 57.3 + i * 28.3), label)
        page.insert_text((172.5, 42), "Top priorities")
        writer = pymupdf.TextWriter(page.rect)
        font = pymupdf.Font("cjk")
        for i in range(8):
            writer.append((172.5, 57.3 + i * 14.2), "□", font=font, fontsize=9)
        writer.write_text(page)
    for kind, heading in (("notes", "Notes"), ("reflect", "Reflect")):
        for d in DATES:
            idx[kind][d] = doc.page_count
            doc.new_page(width=442.2, height=592.44).insert_text((40, 42), heading)
    for d in DATES:
        page = doc[idx["day"][d]]
        for kind, y in (("notes", 460), ("reflect", 500)):
            page.insert_link(
                {
                    "kind": pymupdf.LINK_GOTO,
                    "from": pymupdf.Rect(40, y, 160, y + 20),
                    "page": idx[kind][d],
                    "to": pymupdf.Point(0, 0),
                }
            )
    doc.save(path)
    doc.close()
    return idx


def ink(doc, page_no, points):
    doc[page_no].add_ink_annot([points]).update()


def circle_x(doc, page_no, cx, cy, r=9):
    ink(
        doc,
        page_no,
        [
            (cx + r * math.cos(a), cy + r * math.sin(a))
            for a in [i * math.pi / 8 for i in range(17)]
        ],
    )
    ink(doc, page_no, [(cx - r + 1, cy - r + 1), (cx + r - 1, cy + r - 1)])
    ink(doc, page_no, [(cx + r - 1, cy - r + 1), (cx - r + 1, cy + r - 1)])


def bracket(doc, page_no, start_label, end_label, tight=False):
    """One-stroke "[" from start row to end row (tight = small)."""
    y0 = CENTER[start_label] - (6 if tight else 12)
    y1 = CENTER[end_label] - (14 if tight else 12)
    ink(doc, page_no, [(40, y0), (30, y0), (30, (y0 + y1) / 2), (30, y1), (42, y1)])
    ink(
        doc,
        page_no,
        [(80, CENTER[start_label]), (120, CENTER[start_label] - 3), (150, CENTER[start_label] + 2)],
    )


def jan12_variant(tmp_path, name="planner-ampm-2027.pdf"):
    src = tmp_path / "base.pdf"
    idx = build_planner(src)
    doc = pymupdf.open(src)
    p = idx["day"][DAY]
    bracket(doc, p, "1 PM", "2 PM")
    circle_x(doc, p, 14, CENTER["1 PM"])
    bracket(doc, p, "3 PM", "4 PM")
    circle_x(doc, p, 14, CENTER["3 PM"])
    bracket(doc, p, "5 PM", "6 PM")  # Not Work: no circled-X
    bracket(doc, p, "7 PM", "8 PM", tight=True)  # small bracket
    circle_x(doc, p, 14, CENTER["7 PM"])
    out = tmp_path / name
    doc.save(out)
    doc.close()
    return out


def run_day(tmp_path, pdf):
    result = process(
        pdf,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=tmp_path / "base.pdf",
        ocr_enabled=False,
    )
    days = [d for d in result.days if d.date == DAY]
    assert len(days) == 1
    return days[0]


def test_small_tight_bracket_detected():
    rows = [
        HourRow(19, 0, pymupdf.Rect(39.8, 360, 65, 372), 365.0, 28.3),
        HourRow(20, 0, pymupdf.Rect(39.8, 388, 65, 400), 393.3, 28.3),
    ]
    # One-stroke "[" ~17pt tall (0.6 spacing), caps built in.
    points = [(40, 359), (30, 359), (30, 367), (30, 376), (42, 376)]
    rects = [pymupdf.Rect(30, 359, 42, 376)]
    glyphs = detect_glyphs(rects, rows, strokes=[points])
    assert [(g.kind, g.row.display, g.end_row.display) for g in glyphs] == [
        ("bracket", "7:00 PM", "8:00 PM")
    ]


def test_per_bracket_routing_jan12(tmp_path):
    day = run_day(tmp_path, jan12_variant(tmp_path))
    assert day.timed_ics_routes == {
        "2027-01-12-1300.ics": ["work"],
        "2027-01-12-1500.ics": ["work"],
        "2027-01-12-1700.ics": ["personal"],
        "2027-01-12-1900.ics": ["work"],
    }
    assert day.routes == ["personal", "work"]

    config = SmtpConfig(
        host="smtp.example.com",
        username="me@example.com",
        password="x",
        email_to="me@example.com",
        email_to_work="me@work.example.com",
    )
    work_msg = build_message(config, day, route="work")
    work_names = [a.get_filename() for a in work_msg.iter_attachments()]
    assert "2027-01-12-1700.ics" not in work_names
    assert {"2027-01-12-1300.ics", "2027-01-12-1500.ics", "2027-01-12-1900.ics"} <= set(work_names)

    personal_msg = build_message(config, day, route="personal")
    personal_names = [a.get_filename() for a in personal_msg.iter_attachments()]
    assert "2027-01-12-1700.ics" in personal_names
    assert "2027-01-12-1900.ics" not in personal_names

    google_ics = "\n".join(google_payloads([day], [])[0]["ics"])
    assert "20270112T170000" in google_ics
    assert "20270112T190000" not in google_ics
    graph_ics = "\n".join(graph_payloads([day], [])[0]["ics"])
    assert "20270112T190000" in graph_ics
    assert "20270112T170000" not in graph_ics


def test_work_extract_masks_personal_bracket(tmp_path):
    day = run_day(tmp_path, jan12_variant(tmp_path))
    assert day.work_extract_path is not None
    assert day.work_extract_path != day.extract_path
    doc = pymupdf.open(day.work_extract_path)
    pix = doc[0].get_pixmap(dpi=72, colorspace=pymupdf.csGRAY)
    # Writing at 5 PM row (y~336, x 80-150) masked white in work copy.
    samples = [pix.pixel(x, int(CENTER["5 PM"]))[0] for x in range(80, 151, 10)]
    assert all(v > 240 for v in samples)


def test_ampm_filename_never_24h_summaries(tmp_path):
    day = run_day(tmp_path, jan12_variant(tmp_path))
    assert day.ampm is True
    for path in day.timed_ics_paths:
        text = path.read_text().replace("\r\n ", "")
        summary = next(line for line in text.splitlines() if line.startswith("SUMMARY"))
        assert "17:00" not in summary and "19:00" not in summary
    summaries = {
        p.name: next(
            line
            for line in p.read_text().replace("\r\n ", "").splitlines()
            if line.startswith("SUMMARY")
        )
        for p in day.timed_ics_paths
    }
    assert "5:00 PM-6:00 PM" in summaries["2027-01-12-1700.ics"]
    assert "7:00 PM-8:00 PM" in summaries["2027-01-12-1900.ics"]

"""Negative / retroactive routing: glyph added or erased later moves
the entry between personal (Google) and work (Graph/email) copies.

Circled-X = work, empty/no circle = personal. The glyph works in the
schedule margin, beside a Top Priorities task, on the notes page, and
on the reflect page -- where it is the explicit override of the
never-work guardrail (a day-level glyph alone never sends reflect).
Erasing ALL ink still never deletes the existing entry.
"""

import json
import math
from datetime import date, timedelta

import pymupdf

from boox_planner_sync.email_delivery import SmtpConfig, deliver_days
from boox_planner_sync.google_adapter import _day_payloads as google_payloads
from boox_planner_sync.google_adapter import sync_payloads as google_sync_payloads
from boox_planner_sync.graph_adapter import _day_payloads as graph_payloads
from boox_planner_sync.graph_adapter import sync_payloads as graph_sync_payloads
from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State

DAY = date(2027, 1, 11)  # Monday
DATES = [DAY + timedelta(days=i) for i in range(5)]
HOURS = ["8 AM", "9 AM", "10 AM", "11 AM", "12 PM", "1 PM", "2 PM", "3 PM"]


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
        for kind, y in (("notes", 300), ("reflect", 340)):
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


def writing(doc, page_no, x=80, y=195):
    ink(doc, page_no, [(x, y), (x + 40, y - 4), (x + 80, y + 3), (x + 120, y - 2)])


def circle_x(doc, page_no, cx, cy, r=8):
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


def bracket_1_to_2(doc, page_no):
    ink(doc, page_no, [(38, 195), (32, 195), (32, 251), (38, 251)])


def task_writing(doc, page_no):
    ink(doc, page_no, [(190, 52), (225, 49), (260, 53)])


def variant(tmp_path, name, mutate):
    src = tmp_path / "planner.pdf"
    if not src.exists():
        idx = build_planner(src)
        (tmp_path / "idx.json").write_text(
            json.dumps({k: {str(d): v for d, v in m.items()} for k, m in idx.items()})
        )
    raw = json.loads((tmp_path / "idx.json").read_text())
    idx = {k: {date.fromisoformat(d): v for d, v in m.items()} for k, m in raw.items()}
    doc = pymupdf.open(src)
    mutate(doc, idx)
    out = tmp_path / name
    doc.save(out)
    doc.close()
    return out, idx


def erase_where(src, dst, page_no, predicate):
    doc = pymupdf.open(src)
    page = doc[page_no]
    for annot in list(page.annots() or []):
        r = annot.rect
        if predicate((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2, r):
            page.delete_annot(annot)
    doc.save(dst)
    doc.close()
    return dst


def run(tmp_path, pdf, baseline=None):
    return process(
        pdf,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=baseline,
        ocr_enabled=False,
    )


def work_day(tmp_path, name="v1.pdf"):
    def mutate(doc, idx):
        p = idx["day"][DAY]
        writing(doc, p)
        bracket_1_to_2(doc, p)
        circle_x(doc, p, 18, 195)
        task_writing(doc, p)

    return variant(tmp_path, name, mutate)


def test_erase_circle_x_moves_work_to_personal(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)
    v1, _ = work_day(tmp_path)
    r1 = run(tmp_path, v1, baseline=base)
    day1 = r1.days[0]
    assert day1.routes == ["work"] and day1.sequence == 0
    assert day1.tasks[0]["routes"] == ["work"]

    # Erase only the circled-X (margin, left of the bracket spine).
    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: cx < 29)
    r2 = run(tmp_path, v2)
    day = r2.days[0]
    assert day.skipped_erasure is False and day.erasure_revision is True
    assert day.routes == ["personal"]
    assert day.previous_routes == ["work"]
    assert day.removed_routes == ["work"] and day.added_routes == ["personal"]
    assert day.sequence == 1  # same UIDs, bumped SEQUENCE
    cancelled = {(c["route"], c["kind"], c["uid"]) for c in day.cancellations}
    assert ("work", "event", "planner-2027-01-11@boox-planner-sync") in cancelled
    assert ("work", "event", "planner-2027-01-11-1300@boox-planner-sync") in cancelled
    assert ("work", "task", "planner-2027-01-11-task-1@boox-planner-sync") in cancelled
    assert day.tasks[0]["routes"] == ["personal"]
    assert len(day.cancellation_ics_paths) == 1
    cancel_ics = day.cancellation_ics_paths[0].read_text()
    assert "METHOD:CANCEL" in cancel_ics and "STATUS:CANCELLED" in cancel_ics
    assert "SEQUENCE:1" in cancel_ics
    assert "UID:planner-2027-01-11-1300@boox-planner-sync" in cancel_ics


def test_add_circle_x_moves_personal_to_work(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def personal(doc, i):
        p = i["day"][DAY]
        writing(doc, p)
        bracket_1_to_2(doc, p)
        task_writing(doc, p)

    v1, _ = variant(tmp_path, "v1.pdf", personal)
    assert run(tmp_path, v1, baseline=base).days[0].routes == ["personal"]

    doc = pymupdf.open(v1)
    circle_x(doc, idx["day"][DAY], 18, 195)
    v2 = tmp_path / "v2.pdf"
    doc.save(v2)
    doc.close()
    day = run(tmp_path, v2).days[0]
    assert day.routes == ["work"]
    assert day.removed_routes == ["personal"] and day.added_routes == ["work"]
    cancelled = {(c["route"], c["kind"]) for c in day.cancellations}
    assert cancelled == {("personal", "event"), ("personal", "task")}
    assert day.tasks[0]["routes"] == ["work"]


def test_erase_all_ink_never_deletes(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)
    v1, _ = work_day(tmp_path)
    r1 = run(tmp_path, v1, baseline=base)
    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: True)
    day = run(tmp_path, v2).days[0]
    assert day.skipped_erasure is True
    assert day.cancellations == [] and day.removed_routes == []
    assert day.sequence == r1.days[0].sequence


def test_partial_erasure_reprocesses_without_route_change(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def mutate(doc, i):
        writing(doc, i["day"][DAY])
        writing(doc, i["notes"][DAY], y=120)

    v1, _ = variant(tmp_path, "v1.pdf", mutate)
    assert run(tmp_path, v1, baseline=base).days[0].kinds == ["day", "notes"]
    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["notes"][DAY], lambda cx, cy, r: True)
    day = run(tmp_path, v2).days[0]
    assert day.skipped_erasure is False and day.erasure_revision is True
    assert day.kinds == ["day"] and day.sequence == 1
    assert day.cancellations == [] and day.routes == ["personal"]


def test_top_priorities_glyph_routes_task_only(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def mutate(doc, i):
        p = i["day"][DAY]
        writing(doc, p)
        task_writing(doc, p)
        circle_x(doc, p, 300, 52, r=6)

    v1, _ = variant(tmp_path, "v1.pdf", mutate)
    day1 = run(tmp_path, v1, baseline=base).days[0]
    assert day1.routes == ["personal"]  # event stays personal
    assert day1.tasks[0]["routes"] == ["work"]  # task goes to Exchange
    assert day1.section_routes["tasks"] == ["work"]

    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: cx > 280)
    day = run(tmp_path, v2).days[0]
    assert day.routes == ["personal"] and day.removed_routes == []
    assert day.tasks[0]["routes"] == ["personal"]
    assert [(c["route"], c["kind"]) for c in day.cancellations] == [("work", "task")]


def test_notes_page_glyph_routes_notes_section(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def mutate(doc, i):
        writing(doc, i["day"][DAY])
        writing(doc, i["notes"][DAY], y=120)
        circle_x(doc, i["notes"][DAY], 20, 100)

    v1, _ = variant(tmp_path, "v1.pdf", mutate)
    day1 = run(tmp_path, v1, baseline=base).days[0]
    assert day1.routes == ["personal", "work"]
    assert day1.section_routes["notes"] == ["work"]
    assert day1.work_kinds == ["notes"]
    with pymupdf.open(day1.work_extract_path) as extract:
        assert extract.page_count == 1  # notes page only, no schedule leak

    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["notes"][DAY], lambda cx, cy, r: cx < 40)
    day = run(tmp_path, v2).days[0]
    assert day.routes == ["personal"] and day.removed_routes == ["work"]
    assert any(c["route"] == "work" and c["kind"] == "event" for c in day.cancellations)


def test_reflect_guardrail_and_explicit_override(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def mutate(doc, i):
        p = i["day"][DAY]
        writing(doc, p)
        circle_x(doc, p, 18, 195)  # day-level work glyph
        writing(doc, i["reflect"][DAY], y=120)

    v1, _ = variant(tmp_path, "v1.pdf", mutate)
    day1 = run(tmp_path, v1, baseline=base).days[0]
    assert day1.routes == ["work"]
    assert "reflect" not in day1.work_kinds  # guardrail: day glyph is not enough
    with pymupdf.open(day1.work_extract_path) as extract:
        assert extract.page_count == 1

    # Circled-X on the reflect page itself: explicit override.
    doc = pymupdf.open(v1)
    circle_x(doc, idx["reflect"][DAY], 20, 100)
    v2 = tmp_path / "v2.pdf"
    doc.save(v2)
    doc.close()
    day2 = run(tmp_path, v2).days[0]
    assert day2.section_routes["reflect"] == ["work"]
    assert "reflect" in day2.work_kinds
    with pymupdf.open(day2.work_extract_path) as extract:
        assert extract.page_count == 2  # day + reflect attached to work copy

    # Erasing it restores the guardrail.
    v3 = erase_where(v2, tmp_path / "v3.pdf", idx["reflect"][DAY], lambda cx, cy, r: cx < 40)
    day3 = run(tmp_path, v3).days[0]
    assert "reflect" not in day3.work_kinds and day3.routes == ["work"]


def test_reflect_only_override_adds_work_copy(tmp_path):
    base, _idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def mutate(doc, i):
        writing(doc, i["day"][DAY])
        writing(doc, i["reflect"][DAY], y=120)
        circle_x(doc, i["reflect"][DAY], 20, 100)

    v1, _ = variant(tmp_path, "v1.pdf", mutate)
    day = run(tmp_path, v1, baseline=base).days[0]
    assert day.routes == ["personal", "work"]
    assert day.work_kinds == ["reflect"]


def test_legacy_state_and_baseline_pdf_move(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)
    v1, _ = work_day(tmp_path)
    run(tmp_path, v1, baseline=base)
    # Simulate pre-upgrade state: no stored events/section/task routes.
    state_path = tmp_path / "state" / "state.json"
    data = json.loads(state_path.read_text())
    day_state = data["days"][DAY.isoformat()]
    for key in ("events", "section_routes", "cancellations"):
        day_state.pop(key, None)
    for task in day_state["tasks"]:
        task.pop("routes", None)
    state_path.write_text(json.dumps(data))

    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: cx < 29)
    day = run(tmp_path, v2).days[0]
    assert day.routes == ["personal"] and day.removed_routes == ["work"]
    assert "planner-2027-01-11-1300@boox-planner-sync" in {c["uid"] for c in day.cancellations}

    # Fresh state + explicit baseline PDF also knows the old route.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    result = process(
        v2, fresh / "out", State(fresh / "state.json"), baseline_pdf=v1, ocr_enabled=False
    )
    assert result.days[0].routes == ["personal"]
    assert result.days[0].removed_routes == ["work"]


class FakeAdapterClient:
    def __init__(self):
        self.deleted_events = []
        self.deleted_tasks = []
        self.upserted = []

    def delete_event(self, uid):
        self.deleted_events.append(uid)
        return True

    def delete_task(self, day, item):
        self.deleted_tasks.append((day, item))
        return True

    def upsert_event(self, event):
        self.upserted.append(event["UID"])
        return "id"

    def upsert_task(self, day, task):
        self.upserted.append(task["item"])
        return "id"


def moved_day(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)
    v1, _ = work_day(tmp_path)
    run(tmp_path, v1, baseline=base)
    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: cx < 29)
    return run(tmp_path, v2).days[0]


def test_adapters_delete_old_route_create_new(tmp_path):
    day = moved_day(tmp_path)  # work -> personal
    # Graph payload exists purely to delete the work copies.
    payloads = graph_payloads([day], [])
    assert len(payloads) == 1 and payloads[0]["ics"] == [] and payloads[0]["tasks"] == []
    graph = FakeAdapterClient()
    graph_sync_payloads(graph, payloads)
    assert "planner-2027-01-11@boox-planner-sync" in graph.deleted_events
    assert "planner-2027-01-11-1300@boox-planner-sync" in graph.deleted_events
    assert graph.deleted_tasks == [(DAY, 1)]
    assert graph.upserted == []
    # Google payload creates the personal copies, deletes nothing.
    google = FakeAdapterClient()
    google_sync_payloads(google, google_payloads([day], []))
    assert google.deleted_events == [] and google.deleted_tasks == []
    assert "planner-2027-01-11@boox-planner-sync" in google.upserted


def test_email_cancellation_to_old_route_invite_to_new(tmp_path):
    day = moved_day(tmp_path)  # work -> personal
    config = SmtpConfig(
        host="smtp.example.com",
        username="me@example.com",
        password="x",
        email_to="me@example.com",
        email_to_work="me@work.example.com",
    )
    sent = []

    class FakeSmtp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ehlo(self):
            pass

        def starttls(self, context=None):
            pass

        def login(self, user, password):
            pass

        def send_message(self, msg):
            sent.append(msg)

    assert deliver_days(config, [day], smtp_factory=lambda h, p: FakeSmtp()) == 2
    cancel = next(m for m in sent if m["X-Planner-Cancel"] == "1")
    invite = next(m for m in sent if m["X-Planner-Cancel"] is None)
    assert cancel["To"] == "me@work.example.com"
    assert invite["To"] == "me@example.com"
    cancel_parts = {p.get_content_type(): p for p in cancel.iter_attachments()}
    assert "application/pdf" not in cancel_parts  # no extract leaks to old route
    ics = cancel_parts["text/calendar"].get_payload(decode=True).decode()
    assert "METHOD:CANCEL" in ics and "STATUS:CANCELLED" in ics
    assert "UID:planner-2027-01-11@boox-planner-sync" in ics

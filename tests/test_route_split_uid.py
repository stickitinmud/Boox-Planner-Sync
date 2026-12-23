"""Route-split identity: work notes + personal day are two copies.

Sharing one UID+SEQUENCE across routes made calendar clients treat
the second copy as a duplicate revision and drop one extract. The
work copy of a split day carries its own UID; single-route days keep
the historical UID. Provenance is per page actually extracted, and
an email re-send (pending retry) increments SEQUENCE.
"""

import json

import pymupdf

from boox_planner_sync.email_delivery import (
    SmtpConfig,
    build_message,
    deliver_days,
    retry_pending_deliveries,
)
from boox_planner_sync.google_adapter import _day_payloads as google_payloads
from boox_planner_sync.graph_adapter import _day_payloads as graph_payloads
from boox_planner_sync.ics import route_event_uid
from boox_planner_sync.state import State
from test_retroactive_routing import DAY, circle_x, erase_where, run, variant, writing

PERSONAL_UID = "planner-2027-01-11@boox-planner-sync"
WORK_UID = "planner-2027-01-11-work@boox-planner-sync"


def split_day(tmp_path):
    """Personal schedule writing + circled-X work notes page."""
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def mutate(doc, i):
        writing(doc, i["day"][DAY])
        writing(doc, i["notes"][DAY], y=120)
        circle_x(doc, i["notes"][DAY], 20, 100)

    v1, _ = variant(tmp_path, "v1.pdf", mutate)
    return run(tmp_path, v1, baseline=base).days[0], idx, v1


def unfold(text):
    return text.replace("\r\n ", "")


def test_route_event_uid_split_only():
    assert route_event_uid(DAY, "personal", ["personal", "work"]) == PERSONAL_UID
    assert route_event_uid(DAY, "work", ["personal", "work"]) == WORK_UID
    assert route_event_uid(DAY, "work", ["work"]) == PERSONAL_UID
    assert route_event_uid(DAY, "personal", ["personal"]) == PERSONAL_UID


def test_split_day_distinct_uids_ics_and_provenance(tmp_path):
    day, idx, _v1 = split_day(tmp_path)
    assert day.routes == ["personal", "work"]
    assert day.route_event_uids == {"personal": PERSONAL_UID, "work": WORK_UID}
    assert PERSONAL_UID in day.event_uids and WORK_UID in day.event_uids

    personal_ics = unfold(day.route_ics_paths["personal"].read_text())
    work_ics = unfold(day.route_ics_paths["work"].read_text())
    assert day.route_ics_paths["work"].name == "2027-01-11-work.ics"
    assert f"UID:{PERSONAL_UID}" in personal_ics
    assert f"UID:{WORK_UID}" in work_ics
    assert r"(day\, notes)" in personal_ics
    assert "(notes)" in work_ics and "(day" not in work_ics
    # Work copy provenance is the notes page it actually contains.
    assert day.route_provenance["work"] == {
        "date": "2027-01-11",
        "source": "link-target",
        "undated": False,
        "page": idx["notes"][DAY] + 1,
        "kind": "notes",
    }
    assert f"page={idx['notes'][DAY] + 1} kind=notes" in work_ics
    assert day.route_provenance["personal"]["kind"] == "day"
    assert [rec["kind"] for rec in day.page_provenance] == ["day", "notes"]

    # Adapters each receive their own copy, never the shared file.
    google_ics = google_payloads([day], [])[0]["ics"]
    graph_ics = graph_payloads([day], [])[0]["ics"]
    assert any(f"UID:{PERSONAL_UID}" in unfold(t) for t in google_ics)
    assert not any(WORK_UID in t for t in google_ics)
    assert any(f"UID:{WORK_UID}" in unfold(t) for t in graph_ics)
    assert not any(f"UID:{PERSONAL_UID}" in unfold(t) for t in graph_ics)

    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    entry = manifest["days"][0]
    assert entry["route_event_uids"] == day.route_event_uids
    assert entry["route_ics"]["work"] == "2027-01-11-work.ics"
    assert entry["page_provenance"] == day.page_provenance


def test_split_day_emails_carry_route_uid_and_provenance(tmp_path):
    day, idx, _v1 = split_day(tmp_path)
    config = SmtpConfig(
        host="smtp.example.com",
        username="me@example.com",
        email_to="me@example.com",
        email_to_work="work@example.com",
    )
    personal = build_message(config, day, route="personal")
    work = build_message(config, day, route="work")
    assert personal["X-Planner-UID"] == PERSONAL_UID
    assert work["X-Planner-UID"] == WORK_UID
    work_body = work.get_body().get_content()
    assert f"page={idx['notes'][DAY] + 1} kind=notes" in work_body
    assert "kind=day" not in work_body
    work_ics = next(
        part.get_content()
        for part in work.iter_attachments()
        if part.get_content_type() == "text/calendar"
    )
    assert f"UID:{WORK_UID}" in unfold(work_ics)


def test_notes_only_extract_provenance_is_notes_page(tmp_path):
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def mutate(doc, i):
        writing(doc, i["notes"][DAY], y=120)

    v1, _ = variant(tmp_path, "v1.pdf", mutate)
    day = run(tmp_path, v1, baseline=base).days[0]
    assert day.kinds == ["notes"]
    assert day.provenance == {
        "date": "2027-01-11",
        "source": "link-target",
        "undated": False,
        "page": idx["notes"][DAY] + 1,
        "kind": "notes",
    }
    assert day.page_provenance == [day.provenance]
    ics = unfold(day.ics_path.read_text())
    assert f"page={idx['notes'][DAY] + 1} kind=notes" in ics
    assert "kind=day" not in ics


def test_split_appearing_cancels_legacy_work_uid(tmp_path):
    # Work-only day (legacy UID on work), then personal ink splits it:
    # the legacy work copy is cancelled, the -work copy created.
    base, idx = variant(tmp_path, "base.pdf", lambda doc, i: None)

    def work_only(doc, i):
        writing(doc, i["day"][DAY])
        circle_x(doc, i["day"][DAY], 18, 195)
        writing(doc, i["notes"][DAY], y=120)

    v1, _ = variant(tmp_path, "v1.pdf", work_only)
    day1 = run(tmp_path, v1, baseline=base).days[0]
    assert day1.routes == ["work"]
    assert day1.route_event_uids == {"work": PERSONAL_UID}

    v2 = erase_where(v1, tmp_path / "v2.pdf", idx["day"][DAY], lambda cx, cy, r: cx < 29)
    doc = pymupdf.open(v2)
    circle_x(doc, idx["notes"][DAY], 20, 100)
    v3 = tmp_path / "v3.pdf"
    doc.save(v3)
    doc.close()
    day = run(tmp_path, v3).days[0]
    assert day.routes == ["personal", "work"]
    assert day.route_event_uids == {"personal": PERSONAL_UID, "work": WORK_UID}
    cancelled = {(c["route"], c["uid"]) for c in day.cancellations if c["kind"] == "event"}
    assert ("work", PERSONAL_UID) in cancelled
    assert day.sequence == day1.sequence + 1


def test_pending_email_resend_increments_sequence(tmp_path):
    day, _idx, _v1 = split_day(tmp_path)
    config = SmtpConfig(
        host="smtp.example.com",
        username="me@example.com",
        email_to="me@example.com",
        email_to_work="work@example.com",
    )
    state = State(tmp_path / "state" / "state.json")
    state.data["days"] = {DAY.isoformat(): {"sequence": day.sequence}}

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

    def failing_factory(host, port):
        raise OSError("connection dropped")

    assert deliver_days(config, [day], smtp_factory=failing_factory, state=state) == 0
    assert len(state.data["pending_deliveries"]) == 2  # personal + work

    assert retry_pending_deliveries(config, state, smtp_factory=lambda h, p: FakeSmtp()) == 2
    sequences = {}
    for msg in sent:
        ics = next(
            part.get_content()
            for part in msg.iter_attachments()
            if part.get_content_type() == "text/calendar"
        )
        seq = int(
            next(
                line.split(":")[1]
                for line in unfold(ics).splitlines()
                if line.startswith("SEQUENCE")
            )
        )
        sequences[msg["X-Planner-Route"]] = (msg["X-Planner-UID"], seq)
    # Each re-send is a new revision above the original SEQUENCE,
    # and day state records the bump so it is never reused.
    assert sequences["personal"][0] == PERSONAL_UID
    assert sequences["work"][0] == WORK_UID
    assert all(seq > day.sequence for _uid, seq in sequences.values())
    assert state.data["days"][DAY.isoformat()]["sequence"] == max(
        seq for _uid, seq in sequences.values()
    )
    assert state.data["pending_deliveries"] == []

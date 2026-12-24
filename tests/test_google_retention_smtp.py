"""SMTP TLS/queue, retention, Google adapter (all faked, no network)."""

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from boox_planner_sync.email_delivery import (
    SmtpConfig,
    deliver_days,
    retry_pending_deliveries,
)
from boox_planner_sync.google_adapter import (
    GoogleClient,
    GoogleConfig,
    google_event_id,
    parse_ics_events,
    sync_google,
)
from boox_planner_sync.ics import build_block_ics, build_ics
from boox_planner_sync.pipeline import DayResult
from boox_planner_sync.retention import (
    RetentionConfig,
    parse_propfind,
    prune_history,
    prune_local,
    prune_webdav,
)
from boox_planner_sync.state import State

DAY = date(2027, 1, 10)


def make_day(tmp_path, **kw):
    extract = tmp_path / "2027-01-10.pdf"
    extract.write_bytes(b"%PDF fake")
    ics = tmp_path / "2027-01-10.ics"
    ics.write_text(build_ics(DAY, 1, extract.name, ["day"]))
    block = tmp_path / "2027-01-10-1300.ics"
    block.write_text(build_block_ics(DAY, 13, 0, 14, 0, sequence=1))
    fields = dict(
        date=DAY,
        pages=[1],
        kinds=["day"],
        extract_path=extract,
        ics_path=ics,
        sequence=1,
        timed_ics_paths=[block],
        tasks=[
            {"item": 1, "checked": True, "text": None},
            {"item": 2, "checked": False, "text": "Call bank"},
        ],
    )
    fields.update(kw)
    return DayResult(**fields)


class FakeSmtp:
    def __init__(self, log, fail=False):
        self.log, self.fail = log, fail

    def __enter__(self):
        if self.fail:
            raise OSError("Connection unexpectedly closed")
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        self.log.append("ehlo")

    def starttls(self, context=None):
        self.log.append("starttls")

    def login(self, user, password):
        self.log.append("login")

    def send_message(self, msg):
        self.log.append(("send", msg["Subject"]))


def smtp_config(**kw):
    fields = dict(
        host="smtp.gmail.com",
        username="me@example.com",
        password="app-pw",
        email_to="me@example.com",
    )
    fields.update(kw)
    return SmtpConfig(**fields)


def test_smtp_465_implicit_ssl_no_starttls(tmp_path):
    config = SmtpConfig.from_env(
        {
            "BPS_SMTP_HOST": "smtp.gmail.com",
            "BPS_SMTP_PORT": "465",
            "BPS_EMAIL_TO": "me@example.com",
        }
    )
    assert config.implicit_ssl is True
    log = []
    assert deliver_days(config, [make_day(tmp_path)], smtp_factory=lambda h, p: FakeSmtp(log)) == 1
    assert "starttls" not in log and log.count("ehlo") == 1


def test_smtp_587_starttls_ehlo_twice_and_ssl_override(tmp_path):
    assert smtp_config().implicit_ssl is False
    assert smtp_config(port=465, use_ssl=False).implicit_ssl is False
    log = []
    deliver_days(smtp_config(), [make_day(tmp_path)], smtp_factory=lambda h, p: FakeSmtp(log))
    assert log == [
        "ehlo",
        "starttls",
        "ehlo",
        "login",
        ("send", "[boox-planner-sync] Planner - 2027-01-10"),
    ]
    with pytest.raises(ValueError):
        SmtpConfig.from_env({"BPS_SMTP_SSL": "maybe"})


def test_failed_email_queues_and_retries(tmp_path):
    state = State(tmp_path / "state.json")
    day = make_day(tmp_path)
    sent = deliver_days(
        smtp_config(), [day], state=state, smtp_factory=lambda h, p: FakeSmtp([], fail=True)
    )
    assert sent == 0
    assert len(state.data["pending_deliveries"]) == 1
    assert state.data["pending_deliveries"][0]["attempts"] == 1
    # Still failing: stays queued, attempts grow, no duplicates.
    retry_pending_deliveries(
        smtp_config(), state, smtp_factory=lambda h, p: FakeSmtp([], fail=True)
    )
    assert len(state.data["pending_deliveries"]) == 1
    assert state.data["pending_deliveries"][0]["attempts"] == 2
    log = []
    assert (
        retry_pending_deliveries(smtp_config(), state, smtp_factory=lambda h, p: FakeSmtp(log)) == 1
    )
    assert state.data["pending_deliveries"] == []


def test_retention_history_3_days(tmp_path):
    state = State(tmp_path / "state.json")
    today = date(2026, 12, 23)
    state.data["history"] = [
        {"at": (today - timedelta(days=10)).isoformat()},
        {"at": today.isoformat()},
        {"at": "garbage"},
    ]
    assert prune_history(state, 3, today=today) == 1
    assert len(state.data["history"]) == 2
    assert RetentionConfig.from_env({}).days is None  # opt-in
    assert RetentionConfig.from_env({"BPS_RETENTION_DAYS": "30"}).days == 30


def test_retention_local_and_webdav_opt_in(tmp_path):
    out = tmp_path / "out"
    old = out / "ics" / "2026-01-01.ics"
    new = out / "ics" / "2026-12-22.ics"
    keep = out / "manifest.json"
    for path in (old, new, keep):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    today = date(2026, 12, 23)
    assert prune_local(out, RetentionConfig(days=None), today) == []
    assert prune_local(out, RetentionConfig(days=30, dry_run=True), today) == ["ics/2026-01-01.ics"]
    assert old.exists()
    assert prune_local(out, RetentionConfig(days=30), today) == ["ics/2026-01-01.ics"]
    assert not old.exists() and new.exists() and keep.exists()

    class FakeDav:
        deleted = []

        def list_recursive(self, path):
            return [
                {
                    "href": "/dav/Out/extracts/2026/01/2026-01-02.pdf",
                    "modified": None,
                    "is_dir": False,
                },
                {"href": "/dav/Out/ics/2026-12-22.ics", "modified": None, "is_dir": False},
                {"href": "/dav/Out/planner.pdf", "modified": None, "is_dir": False},
            ]

        def delete(self, path):
            self.deleted.append(path)

    dav = FakeDav()
    removed = prune_webdav(dav, "Out", RetentionConfig(days=30), today)
    assert removed == ["extracts/2026/01/2026-01-02.pdf"]
    assert dav.deleted == ["Out/extracts/2026/01/2026-01-02.pdf"]


def test_parse_propfind():
    xml = b"""<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">
    <d:response><d:href>/dav/Out/ics/2026-01-01.ics</d:href><d:propstat><d:prop>
    <d:getlastmodified>Thu, 01 Jan 2026 10:00:00 GMT</d:getlastmodified>
    <d:resourcetype/></d:prop></d:propstat></d:response></d:multistatus>"""
    entries = parse_propfind(xml)
    assert entries[0]["href"].endswith("2026-01-01.ics")
    assert entries[0]["modified"].year == 2026 and not entries[0]["is_dir"]


class FakeGoogle:
    """In-memory Calendar+Tasks transport."""

    def __init__(self):
        self.events = {}
        self.tasks = {}
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, body))
        if "calendarList" in url:
            return 200, {
                "items": [
                    {"id": "primary-id", "summary": "me@example.com"},
                    {"id": "onyx-id", "summary": "ONYX Calendar"},
                ]
            }
        if "/events/" in url and method == "GET":
            eid = url.rsplit("/", 1)[1]
            return (200, self.events[eid]) if eid in self.events else (404, {})
        if url.endswith("/events") and method == "POST":
            self.events[body["id"]] = body
            return 200, body
        if "/events/" in url and method == "PUT":
            self.events[body["id"]] = body
            return 200, body
        if "/events?" in url:
            return 200, {"items": list(self.events.values())}
        if "/events/" in url and method == "DELETE":
            self.events.pop(url.rsplit("/", 1)[1], None)
            return 204, {}
        if "/lists/" in url and method == "GET":
            return 200, {"items": list(self.tasks.values())}
        if "/lists/" in url and method == "POST":
            task = {**body, "id": f"task-{len(self.tasks) + 1}"}
            self.tasks[task["id"]] = task
            return 200, task
        if "/tasks/" in url and method == "PATCH":
            tid = url.rsplit("/", 1)[1]
            self.tasks[tid].update(body)
            return 200, self.tasks[tid]
        return 404, {"error": {"message": url}}


def google_client(tmp_path, fake):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({"access_token": "tok"}))
    config = GoogleConfig(token_file=str(token), timezone="Europe/Berlin")
    return config, GoogleClient(config, transport=fake)


def test_google_sync_onyx_tagged_deterministic_and_tasks(tmp_path):
    fake = FakeGoogle()
    config, client = google_client(tmp_path, fake)
    day = make_day(tmp_path)
    assert (
        sync_google(config, [day], state=State(tmp_path / "s.json"), client=client) == 3
    )  # all-day + block + 1 OCR task (no-OCR task skipped)
    assert client.calendar_id() == "onyx-id"  # never primary
    assert len(fake.events) == 2
    for event in fake.events.values():
        assert event["summary"].startswith("[boox-planner-sync]")
        assert event["extendedProperties"]["private"]["booxPlannerSync"] == "1"
        assert event["id"] == google_event_id(event["extendedProperties"]["private"]["plannerUid"])
    timed = [e for e in fake.events.values() if "dateTime" in e["start"]][0]
    assert timed["start"] == {"dateTime": "2027-01-10T13:00:00", "timeZone": "Europe/Berlin"}
    assert {t["status"] for t in fake.tasks.values()} == {"needsAction"}
    # Re-sync upserts, no duplicates.
    sync_google(config, [day], client=client)
    assert len(fake.events) == 2 and len(fake.tasks) == 1


def test_google_cleanup_only_tagged(tmp_path):
    fake = FakeGoogle()
    config, client = google_client(tmp_path, fake)
    sync_google(config, [make_day(tmp_path)], client=client)
    fake.events["human"] = {"id": "human", "summary": "Dentist", "description": "real appointment"}
    assert len(client.cleanup(dry_run=True)) == 2
    assert len(fake.events) == 3
    assert len(client.cleanup(dry_run=False)) == 2
    assert list(fake.events) == ["human"]


def test_google_failure_queues(tmp_path):
    config, _ = google_client(tmp_path, FakeGoogle())
    state = State(tmp_path / "s.json")

    def boom(method, url, headers, body):
        raise OSError("down")

    client = GoogleClient(config, transport=boom)
    assert sync_google(config, [make_day(tmp_path)], state=state, client=client) == 0
    assert len(state.data["pending_google"]) == 1


def test_parse_ics_events():
    events = parse_ics_events(build_ics(DAY, 1, "x.pdf", ["day"]))
    assert events[0]["UID"] == "planner-2027-01-10@boox-planner-sync"
    assert events[0]["DTSTART"] == "20270110"
    assert Path(__file__).name  # keep Path import honest


def test_routing_defaults_safety_and_config():
    from boox_planner_sync.routing import parse_glyph_routes, resolve_routes

    # Final routing: no circle = personal, empty circle = personal, circle-x = work.
    assert resolve_routes([], ["day"])["routes"] == ["personal"]
    assert resolve_routes(["circle-x"], ["day", "notes"])["routes"] == ["work"]
    assert resolve_routes(["circle"], ["day"])["routes"] == ["personal"]
    assert resolve_routes(["circle", "circle-x"], ["day"])["routes"] == ["personal", "work"]
    # Reflect-only via generic resolver: day-level glyph cannot override;
    # reflect-page glyph override is pipeline section routing.
    blocked = resolve_routes(["circle-x"], ["reflect"])
    assert blocked["routes"] == ["personal"] and "reflect page itself" in blocked["reason"]
    assert resolve_routes([], ["reflect"])["routes"] == ["personal"]
    # Day+reflect, circle-x: work, reflect excluded from work extract.
    mixed = resolve_routes(["circle-x"], ["day", "reflect"])
    assert mixed["routes"] == ["work"]
    assert mixed["work_safe_kinds"] == ["day"]
    assert parse_glyph_routes("square=work,circle=none")["square"] == "work"
    assert resolve_routes([], ["day"], default_route="both")["routes"] == ["personal", "work"]


def test_circle_and_circle_x_detection():
    import math

    import pymupdf

    from boox_planner_sync.glyphs import HourRow, detect_glyphs

    rows = [
        HourRow(9, 0, pymupdf.Rect(40, 90, 65, 100), 95, 28),
        HourRow(10, 0, pymupdf.Rect(40, 118, 65, 128), 123, 28),
    ]
    circle = [
        (20 + 10 * math.cos(a), 95 + 10 * math.sin(a)) for a in [i * math.pi / 8 for i in range(17)]
    ]
    circle2 = [
        (20 + 9 * math.cos(a), 123 + 9 * math.sin(a)) for a in [i * math.pi / 8 for i in range(17)]
    ]
    # X exceeding the circle bounds.
    x1 = [(8, 111), (32, 135)]
    x2 = [(32, 111), (8, 135)]
    rects = [
        pymupdf.Rect(10, 85, 30, 105),
        pymupdf.Rect(11, 114, 29, 132),
        pymupdf.Rect(8, 111, 32, 135),
        pymupdf.Rect(8, 111, 32, 135),
    ]
    glyphs = detect_glyphs(rects, rows, strokes=[circle, circle2, x1, x2])
    assert [(g.kind, g.row.hour) for g in glyphs] == [("circle", 9), ("circle-x", 10)]


def test_work_email_reflect_free_and_google_personal_only(tmp_path):
    from boox_planner_sync.email_delivery import build_message

    day = make_day(
        tmp_path, kinds=["day", "reflect"], routes=["personal", "work"], work_kinds=["day"]
    )
    work_pdf = tmp_path / "2027-01-10-work.pdf"
    work_pdf.write_bytes(b"%PDF work-safe")
    day.work_extract_path = work_pdf
    config = smtp_config(email_to_work="me@work.example.com")
    log = []
    sent = deliver_days(config, [day], smtp_factory=lambda h, p: FakeSmtp(log))
    assert sent == 2
    subjects = [entry[1] for entry in log if isinstance(entry, tuple)]
    assert len(subjects) == 2
    work_msg = build_message(config, day, route="work")
    assert work_msg["To"] == "me@work.example.com"
    assert work_msg["X-Planner-Route"] == "work"
    names = [p.get_filename() for p in work_msg.iter_attachments()]
    assert "2027-01-10-work.pdf" in names and "2027-01-10.pdf" not in names
    body = work_msg.get_body(("plain",)).get_content()
    assert "reflect" not in body
    # Work-only day: Google sync is a no-op.
    fake = FakeGoogle()
    gconfig, client = google_client(tmp_path, fake)
    work_only = make_day(tmp_path, routes=["work"])
    assert sync_google(gconfig, [work_only], client=client) == 0
    assert fake.events == {}

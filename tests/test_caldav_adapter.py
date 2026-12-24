"""CalDAV tasks work adapter (all faked, no network)."""

from datetime import date
from types import SimpleNamespace

import pytest

from boox_planner_sync.caldav_adapter import (
    CaldavClient,
    CaldavConfig,
    build_checklist_vtodo,
    build_vtodo,
    has_work_tasks,
    retry_pending_caldav,
    sync_caldav,
    sync_caldav_detailed,
    task_uid,
)
from boox_planner_sync.outbox import add_entry, clearable_entries, reconcile, required_adapters
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config

DAY = date(2027, 1, 12)
BASE = "https://cloud.example.com/remote.php/dav/calendars/you/"
COLLECTION = BASE + "planner-work/"


def config(**kw):
    fields = dict(url=BASE, username="you", password="app-pw", list_name="planner-work")
    fields.update(kw)
    return CaldavConfig(**fields)


def make_day(**kw):
    fields = dict(
        date=DAY,
        tasks=[
            {"item": 1, "checked": False, "text": "Ship it", "routes": ["work"]},
            {"item": 2, "checked": True, "text": None, "routes": ["personal"]},
        ],
        routes=["work", "personal"],
        cancellations=[],
        skipped_erasure=False,
    )
    fields.update(kw)
    return SimpleNamespace(**fields)


class FakeCaldav:
    """In-memory CalDAV: collections + resources, optional failure."""

    def __init__(self, *, collection_exists=True, fail=False):
        self.calls = []
        self.collections = {COLLECTION} if collection_exists else set()
        self.resources = {}  # url -> bytes
        self.fail = fail

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        assert headers["Authorization"].startswith("Basic ")
        if self.fail:
            return 500, {}, b"boom"
        if method == "PROPFIND":
            return (207, {}, b"<multistatus/>") if url in self.collections else (404, {}, b"")
        if method == "MKCALENDAR":
            self.collections.add(url)
            return 201, {}, b""
        if method == "GET":
            if url in self.resources:
                return 200, {}, self.resources[url]
            return 404, {}, b""
        if method == "PUT":
            assert url.rsplit("/", 1)[0] + "/" in self.collections
            created = url not in self.resources
            self.resources[url] = body
            return (201 if created else 204), {}, b""
        if method == "DELETE":
            if url in self.resources:
                del self.resources[url]
                return 204, {}, b""
            return 404, {}, b""
        raise AssertionError(method)


def test_collection_url_list_appended_once():
    assert config().collection_url == COLLECTION
    assert config(url=COLLECTION).collection_url == COLLECTION  # not twice
    assert config(list_name=None, url=COLLECTION).collection_url == COLLECTION
    assert config(list_name="Work Tasks").collection_url == BASE + "Work%20Tasks/"


def test_vtodo_shape_checked_and_unchecked():
    text = build_vtodo(DAY, {"item": 3, "checked": True, "text": "Call; A, B"})
    assert "BEGIN:VTODO" in text
    assert f"UID:{task_uid(DAY, 3)}" in text
    assert "SUMMARY:[x] [boox-planner-sync] Call\\; A\\, B" in text
    assert "DUE;VALUE=DATE:20270112" in text
    assert "STATUS:COMPLETED" in text and "PERCENT-COMPLETE:100" in text
    assert "COMPLETED:" in text
    open_text = build_vtodo(DAY, {"item": 3, "checked": False, "text": None})
    assert "STATUS:NEEDS-ACTION" in open_text and "PERCENT-COMPLETE:0" in open_text
    assert "SUMMARY:[ ] [boox-planner-sync] Planner task 2027-01-12 item 3" in open_text
    assert "Planner task 2027-01-12 item 3" in open_text


def test_checklist_vtodo_is_done_or_open_with_stable_uid():
    task = {
        "task_uid": "planner-task-2027-01-12-tp2@boox-planner-sync",
        "title": "Call bank",
        "state": "done",
        "completed_at": "2027-01-12T18:30:00Z",
        "provenance": {"date": "2027-01-12", "slot": 2, "kind": "day"},
    }
    text = build_checklist_vtodo(task)
    assert "UID:planner-task-2027-01-12-tp2@boox-planner-sync" in text
    assert "SUMMARY:Call bank" in text
    assert "STATUS:COMPLETED" in text
    assert "PERCENT-COMPLETE:100" in text
    assert "COMPLETED:" in text

    open_task = dict(task, state="open", completed_at=None)
    open_text = build_checklist_vtodo(open_task)
    assert "STATUS:NEEDS-ACTION" in open_text
    assert "PERCENT-COMPLETE:0" in open_text


def test_sync_only_work_tasks_deterministic_resource_sequence_bumps(tmp_path):
    fake = FakeCaldav()
    client = CaldavClient(config(), transport=fake)
    state = State(tmp_path / "state.json")
    assert sync_caldav(config(), [make_day()], state=state, client=client) == 1
    (url,) = fake.resources
    assert url == COLLECTION + "planner-2027-01-12-task-1@boox-planner-sync.ics"
    assert b"SEQUENCE:0" in fake.resources[url]
    # Revision PUTs over the same resource, SEQUENCE +1, no duplicate.
    day = make_day(tasks=[{"item": 1, "checked": True, "text": "Ship it", "routes": ["work"]}])
    assert sync_caldav(config(), [day], state=state, client=client) == 1
    assert list(fake.resources) == [url]
    assert b"SEQUENCE:1" in fake.resources[url]
    assert b"STATUS:COMPLETED" in fake.resources[url]
    assert not state.data.get("pending_caldav")


def test_missing_collection_created_via_mkcalendar(tmp_path):
    fake = FakeCaldav(collection_exists=False)
    client = CaldavClient(config(), transport=fake)
    sync_caldav(config(), [make_day()], state=State(tmp_path / "s.json"), client=client)
    methods = [c[0] for c in fake.calls]
    assert methods[:2] == ["PROPFIND", "MKCALENDAR"]
    assert b"VTODO" in fake.calls[1][3]
    assert len(fake.resources) == 1


def test_route_move_work_to_personal_deletes_vtodo(tmp_path):
    fake = FakeCaldav()
    client = CaldavClient(config(), transport=fake)
    state = State(tmp_path / "state.json")
    sync_caldav(config(), [make_day()], state=state, client=client)
    assert len(fake.resources) == 1
    moved = make_day(
        tasks=[{"item": 1, "checked": False, "text": "Ship it", "routes": ["personal"]}],
        routes=["personal"],
        cancellations=[
            {"route": "work", "kind": "task", "date": DAY.isoformat(), "item": 1},
            # Event cancellations are not CalDAV's job: ignored, no error.
            {
                "route": "work",
                "kind": "event",
                "date": DAY.isoformat(),
                "uid": "planner-2027-01-12@boox-planner-sync",
            },
        ],
    )
    assert sync_caldav_detailed(config(), [moved], state=state, client=client) == {DAY.isoformat()}
    assert fake.resources == {}
    # Deleting an absent VTODO is success, not a queued failure.
    assert sync_caldav(config(), [moved], state=state, client=client) == 1
    assert not state.data.get("pending_caldav")


def test_failure_queues_and_retry_delivers(tmp_path):
    fake = FakeCaldav(fail=True)
    client = CaldavClient(config(), transport=fake)
    state = State(tmp_path / "state.json")
    assert sync_caldav(config(), [make_day()], state=state, client=client) == 0
    (pending,) = state.data["pending_caldav"]
    assert pending["key"] == DAY.isoformat() and pending["attempts"] == 1
    fake.fail = False
    assert retry_pending_caldav(config(), state, client=client) == 1
    assert state.data["pending_caldav"] == []
    assert len(fake.resources) == 1


def test_off_and_partial_config():
    assert sync_caldav(CaldavConfig(), [make_day()]) == 0
    assert CaldavConfig(url=BASE).partial
    env = {
        "BPS_WEBDAV_URL": "https://cloud.example.com/dav",
        "BPS_WEBDAV_USER": "you",
        "BPS_WEBDAV_PASSWORD": "pw",
        "BPS_PLANNER_PATH": "Planner/2027.pdf",
        "BPS_CALDAV_URL": BASE,
    }
    with pytest.raises(SystemExit, match="BPS_CALDAV"):
        Config.from_env(env)
    env.update(BPS_CALDAV_USER="you", BPS_CALDAV_PASSWORD="app-pw", BPS_CALDAV_LIST="planner-work")
    assert Config.from_env(env).caldav.collection_url == COLLECTION


def test_outbox_requires_caldav_only_with_work_tasks():
    configured = {"email_work": True, "caldav": True}
    assert required_adapters(["work"], configured) == ["email:work", "caldav"]
    assert has_work_tasks(make_day())
    assert not has_work_tasks(make_day(tasks=[], routes=["work"]))
    state = {"outbox": {}}
    add_entry(
        state, DAY.isoformat(), files=["x.pdf"], routes=["work"], required=["email:work", "caldav"]
    )
    reconcile(state, pending_email=[], pending_caldav=[{"key": DAY.isoformat()}])
    assert clearable_entries(state) == []  # caldav still pending
    reconcile(state, pending_email=[], pending_caldav=[])
    assert [e["key"] for e in clearable_entries(state)] == [DAY.isoformat()]

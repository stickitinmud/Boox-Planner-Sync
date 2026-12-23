"""Microsoft Graph work adapter (all faked, no network)."""

import json
import urllib.parse
from datetime import UTC, date, datetime, timedelta

import pytest

from boox_planner_sync.google_adapter import parse_ics_events
from boox_planner_sync.graph_adapter import (
    GraphClient,
    GraphConfig,
    GraphError,
    retry_pending_graph,
    sync_graph,
    sync_graph_detailed,
)
from boox_planner_sync.ics import build_block_ics, build_ics
from boox_planner_sync.pipeline import DayResult, PageResult
from boox_planner_sync.state import State

DAY = date(2027, 1, 10)


def make_day(tmp_path, **kw):
    extract = tmp_path / "2027-01-10.pdf"
    extract.write_bytes(b"%PDF fake")
    ics = tmp_path / "2027-01-10.ics"
    ics.write_text(build_ics(DAY, 1, extract.name, ["day"]))
    block = tmp_path / "2027-01-10-1300.ics"
    block.write_text(build_block_ics(DAY, 13, 0, 14, 0, sequence=1, title="Standup"))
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
            {"item": 2, "checked": False, "text": "Ship it"},
        ],
        routes=["work"],
        work_kinds=["day"],
    )
    fields.update(kw)
    return DayResult(**fields)


def make_page(tmp_path, kind="note", page=87, routes=("work",), **kw):
    extract = tmp_path / f"{kind}-{page + 1}.pdf"
    extract.write_bytes(b"%PDF fake")
    result = PageResult(
        page=page,
        kind=kind,
        meta=kw.pop("meta", {"note_number": 87} if kind == "note" else {}),
        extract_path=extract,
        provenance={"date": "2027-01-10", "undated": True},
        **kw,
    )
    result.routes = list(routes)  # routing attr, as the parent wiring sets it
    return result


class FakeGraph:
    """In-memory Graph transport: calendars, events, To Do, OneNote, token."""

    def __init__(self, *, planner_calendar=True, paginate=False, fail_first_api=False):
        self.calls = []
        self.calendars = [
            {"id": "primary-id", "name": "Calendar", "isDefaultCalendar": True},
        ]
        if planner_calendar:
            self.calendars.append(
                {"id": "planner-cal-id", "name": "Planner", "isDefaultCalendar": False}
            )
        self.events = {}  # (calendar_id, event_id) -> body
        self.todo_lists = [
            {"id": "default-list", "displayName": "Tasks", "wellknownListName": "defaultList"},
            {"id": "planner-list", "displayName": "Planner", "wellknownListName": "none"},
        ]
        self.tasks = {}  # (list_id, task_id) -> body
        self.sections = [
            {"id": "section-other", "displayName": "Quick Notes"},
            {"id": "section-1", "displayName": "Planner"},
        ]
        self.notes = []  # (section_id, html)
        self.paginate = paginate
        self.fail_first_api = fail_first_api
        self._seq = 0
        self._last_items = []

    def _page(self, items, query):
        if not self.paginate or len(items) <= 1:
            return {"value": items}
        skip = int(query.get("$skip", ["0"])[0])
        chunk = items[skip : skip + 1]
        body = {"value": chunk}
        if skip + 1 < len(items):
            body["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/next?$skip={skip + 1}"
        return body

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        parsed = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)
        parts = [p for p in path.split("/") if p]
        if "login.microsoftonline.com" in url:
            assert method == "POST" and "_form" in body
            return 200, {
                "access_token": "fresh-token",
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            }
        if self.fail_first_api:
            self.fail_first_api = False
            return 401, {"error": {"code": "InvalidAuthenticationToken", "message": "expired"}}
        if parts[-1:] == ["next"]:  # pagination nextLink: replay last collection
            return 200, self._page(self._last_items, query)
        if path.endswith("/me/calendars") and method == "GET":
            self._last_items = self.calendars
            return 200, self._page(self.calendars, query)
        if "/me/calendars/" in path and path.endswith("/events"):
            cal = parts[parts.index("calendars") + 1]
            if method == "GET":
                items = [e for (c, _), e in self.events.items() if c == cal]
                self._last_items = items
                return 200, self._page(items, query)
            if method == "POST":
                self._seq += 1
                event = {**body, "id": f"event-{self._seq}"}
                self.events[(cal, event["id"])] = event
                return 201, event
        if "/me/calendars/" in path and "/events/" in path and method == "PATCH":
            cal = parts[parts.index("calendars") + 1]
            eid = parts[-1]
            self.events[(cal, eid)].update(body)
            return 200, self.events[(cal, eid)]
        if path.endswith("/me/todo/lists") and method == "GET":
            self._last_items = self.todo_lists
            return 200, self._page(self.todo_lists, query)
        if "/me/todo/lists/" in path and path.endswith("/tasks"):
            lst = parts[parts.index("lists") + 1]
            if method == "GET":
                items = [t for (lst_id, _), t in self.tasks.items() if lst_id == lst]
                self._last_items = items
                return 200, self._page(items, query)
            if method == "POST":
                self._seq += 1
                task = {**body, "id": f"task-{self._seq}"}
                self.tasks[(lst, task["id"])] = task
                return 201, task
        if "/me/todo/lists/" in path and "/tasks/" in path and method == "PATCH":
            lst = parts[parts.index("lists") + 1]
            tid = parts[-1]
            self.tasks[(lst, tid)].update(body)
            return 200, self.tasks[(lst, tid)]
        if path.endswith("/me/onenote/sections") and method == "GET":
            self._last_items = self.sections
            return 200, self._page(self.sections, query)
        if "/me/onenote/sections/" in path and path.endswith("/pages") and method == "POST":
            section = parts[parts.index("sections") + 1]
            self._seq += 1
            self.notes.append((section, body["_html"]))
            return 201, {"id": f"note-{self._seq}"}
        return 404, {"error": {"code": "ResourceNotFound", "message": url}}


def graph_client(tmp_path, fake, token=None, **config_kw):
    token_path = tmp_path / "graph-token.json"
    token_path.write_text(json.dumps(token if token is not None else {"access_token": "tok"}))
    fields = dict(token_file=str(token_path), timezone="Europe/Berlin")
    fields.update(config_kw)
    config = GraphConfig(**fields)
    return config, GraphClient(config, transport=fake)


def test_config_defaults_env_and_disabled(tmp_path):
    assert GraphConfig.from_env({}).enabled is False
    assert GraphConfig.from_env({}).calendar_name == "Planner"
    config = GraphConfig.from_env(
        {
            "BPS_GRAPH_TOKEN_FILE": "/tmp/t.json",
            "BPS_GRAPH_TASKS_LIST": "Planner",
            "BPS_GRAPH_ONENOTE_SECTION": "section-1",
            "BPS_GRAPH_TIMEZONE": "Europe/Berlin",
        }
    )
    assert config.enabled and config.tasks_list_name == "Planner"
    assert config.onenote_section == "section-1" and config.timezone == "Europe/Berlin"
    fake = FakeGraph()
    assert (
        sync_graph(GraphConfig(), [make_day(tmp_path)], client=GraphClient(GraphConfig(), fake))
        == 0
    )
    assert sync_graph_detailed(None, [make_day(tmp_path)]) == set()
    assert fake.calls == []


def test_token_refresh_rotates_and_writes_back(tmp_path):
    fake = FakeGraph()
    expired = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    config, client = graph_client(
        tmp_path,
        fake,
        token={
            "access_token": "stale",
            "refresh_token": "old-refresh",
            "client_id": "client-1",
            "tenant": "tenant-1",
            "expiry": expired,
        },
    )
    assert client.calendar_id() == "planner-cal-id"
    method, url, _, body = fake.calls[0]
    assert method == "POST"
    assert url == "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/token"
    assert body["_form"]["grant_type"] == "refresh_token"
    assert body["_form"]["refresh_token"] == "old-refresh"
    assert body["_form"]["client_id"] == "client-1"
    assert fake.calls[1][2]["Authorization"] == "Bearer fresh-token"
    saved = json.loads((tmp_path / "graph-token.json").read_text())
    assert saved["access_token"] == "fresh-token"
    assert saved["refresh_token"] == "rotated-refresh"
    assert datetime.fromisoformat(saved["expiry"]) > datetime.now(UTC)
    # Valid token: no refresh call.
    fake2 = FakeGraph()
    _, client2 = graph_client(
        tmp_path,
        fake2,
        token={
            "access_token": "tok",
            "expiry": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
    )
    client2.calendar_id()
    assert all("login.microsoftonline" not in url for _, url, _, _ in fake2.calls)


def test_expired_token_without_refresh_material_raises(tmp_path):
    _, client = graph_client(
        tmp_path,
        FakeGraph(),
        token={"access_token": "stale", "expiry": "2020-01-01T00:00:00Z"},
    )
    with pytest.raises(GraphError, match="refresh_token/client_id/tenant"):
        client.calendar_id()


def test_401_refreshes_once_and_retries(tmp_path):
    fake = FakeGraph(fail_first_api=True)
    _, client = graph_client(
        tmp_path,
        fake,
        token={
            "access_token": "revoked",
            "refresh_token": "r",
            "client_id": "c",
            "tenant": "t",
            "expiry": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
    )
    assert client.calendar_id() == "planner-cal-id"
    assert [c[2].get("Authorization") for c in fake.calls if "graph.microsoft" in c[1]] == [
        "Bearer revoked",
        "Bearer fresh-token",
    ]


def test_calendar_resolve_never_primary_and_missing_raises(tmp_path):
    fake = FakeGraph()
    _, client = graph_client(tmp_path, fake)
    assert client.calendar_id() == "planner-cal-id"  # not primary-id
    _, missing = graph_client(tmp_path, FakeGraph(planner_calendar=False))
    with pytest.raises(GraphError, match="refusing to fall back to the primary"):
        missing.calendar_id()
    dup = FakeGraph()
    dup.calendars.append({"id": "planner-2", "name": "Planner"})
    _, ambiguous = graph_client(tmp_path, dup)
    with pytest.raises(GraphError, match="ambiguous"):
        ambiguous.calendar_id()


def test_upsert_event_all_day_timed_tagged_and_upserts(tmp_path):
    fake = FakeGraph()
    config, client = graph_client(tmp_path, fake)
    day = make_day(tmp_path)
    assert sync_graph(config, [day], client=client) == 4  # 2 events + 2 tasks
    assert {cal for cal, _ in fake.events} == {"planner-cal-id"}
    events = list(fake.events.values())
    all_day = [e for e in events if e["isAllDay"]][0]
    assert all_day["iCalUId"] == "planner-2027-01-10@boox-planner-sync"
    assert all_day["subject"] == "[boox-planner-sync] Planner - 2027-01-10"
    assert (
        "[boox-planner-sync] UID: planner-2027-01-10@boox-planner-sync"
        in (all_day["body"]["content"])
    )
    assert all_day["start"] == {"dateTime": "2027-01-10T00:00:00", "timeZone": "Europe/Berlin"}
    assert all_day["end"]["dateTime"] == "2027-01-11T00:00:00"  # exclusive
    timed = [e for e in events if not e["isAllDay"]][0]
    assert timed["subject"] == "[boox-planner-sync] Standup"
    assert timed["start"] == {"dateTime": "2027-01-10T13:00:00", "timeZone": "Europe/Berlin"}
    assert timed["transactionId"]
    # Fresh client (index reloaded from Graph): revision PATCHes, no duplicates.
    _, client2 = graph_client(tmp_path, fake)
    revised = parse_ics_events(build_ics(DAY, 2, "2027-01-10.pdf", ["day"]))[0]
    revised["SUMMARY"] = "Planner - revised"
    assert client2.upsert_event(revised) == all_day["id"]
    assert len(fake.events) == 2
    assert fake.events[("planner-cal-id", all_day["id"])]["subject"].endswith("revised")


def test_upsert_task_named_and_default_list_dedupe(tmp_path):
    fake = FakeGraph()
    _, client = graph_client(tmp_path, fake, tasks_list_name="Planner")
    first = client.upsert_task(DAY, {"item": 2, "checked": False, "text": "Ship it"})
    task = fake.tasks[("planner-list", first)]
    assert task["title"] == "[boox-planner-sync] Ship it"
    assert task["status"] == "notStarted"
    assert task["dueDateTime"] == {"dateTime": "2027-01-10T00:00:00", "timeZone": "Europe/Berlin"}
    assert (
        "[boox-planner-sync] UID: planner-2027-01-10-task-2@boox-planner-sync"
        in task["body"]["content"]
    )
    # Re-upsert with checked=True patches the same task.
    assert client.upsert_task(DAY, {"item": 2, "checked": True, "text": "Ship it"}) == first
    assert len(fake.tasks) == 1
    assert fake.tasks[("planner-list", first)]["status"] == "completed"
    # Unset list name: well-known default list; unknown name: error, no fallback.
    _, default_client = graph_client(tmp_path, fake)
    default_client.upsert_task(DAY, {"item": 1, "checked": True, "text": None})
    assert any(lst == "default-list" for lst, _ in fake.tasks)
    _, bad = graph_client(tmp_path, fake, tasks_list_name="Nope")
    with pytest.raises(GraphError, match="To Do list 'Nope' not found"):
        bad.upsert_task(DAY, {"item": 3, "checked": False, "text": "x"})


def test_create_note_section_dedupe_and_html(tmp_path):
    fake = FakeGraph()
    _, client = graph_client(tmp_path, fake, onenote_section_name="Planner")
    delivered = set()
    marker = "[boox-planner-sync] UID: planner-note-page-88@boox-planner-sync"
    page_id = client.create_note(
        "Planner Note 87", marker=marker, delivered=delivered, body_text="a < b\nsecond"
    )
    assert page_id and delivered == {marker}
    section, page_html = fake.notes[0]
    assert section == "section-1"
    assert "<title>[boox-planner-sync] Planner Note 87</title>" in page_html
    assert "<p>a &lt; b</p><p>second</p>" in page_html
    assert marker in page_html
    # Dedupe: same marker, no second API call.
    calls = len(fake.calls)
    assert client.create_note("again", marker=marker, delivered=delivered, body_text="x") is None
    assert len(fake.calls) == calls and len(fake.notes) == 1
    # Section by id-or-name value, and HTML fragment body.
    _, by_id = graph_client(tmp_path, fake, onenote_section="section-other")
    by_id.create_note("Frag", "<p>hi</p>", marker="m2", delivered=set())
    assert fake.notes[-1][0] == "section-other" and "<p>hi</p>" in fake.notes[-1][1]
    # No section configured: clear error.
    _, unconfigured = graph_client(tmp_path, fake)
    with pytest.raises(GraphError, match="no OneNote section configured"):
        unconfigured.create_note("x", body_text="y")


def test_sync_work_only_notes_and_detailed(tmp_path):
    fake = FakeGraph()
    config, client = graph_client(tmp_path, fake, onenote_section_name="Planner")
    state = State(tmp_path / "s.json")
    work_day = make_day(tmp_path)
    personal_day = make_day(tmp_path, routes=["personal"])
    reflect_day = make_day(tmp_path, kinds=["reflect"], work_kinds=[])
    pages = [
        make_page(tmp_path),  # note, work
        make_page(tmp_path, page=88, routes=("personal",)),  # note, personal: skipped
        make_page(
            tmp_path,
            kind="notes-index",
            page=10,
            meta={"note_from": 1, "note_to": 38},
            index_records=[{"number": 87, "has_title_ink": True}],
        ),
        make_page(tmp_path, kind="month", page=3),  # not a note kind: skipped
    ]
    delivered = sync_graph_detailed(
        config, [work_day, personal_day, reflect_day], pages, state=state, client=client
    )
    assert delivered == {"2027-01-10"}  # one work day, once
    assert len(fake.events) == 2 and len(fake.tasks) == 2
    assert len(fake.notes) == 2  # work note + work notes-index only
    titles = [page_html for _, page_html in fake.notes]
    assert any("Planner Note 87 (page 88)" in t for t in titles)
    assert any("Planner Notes Index 1-38 (page 11)" in t for t in titles)
    assert any("Note 87: title written" in t for t in titles)
    assert len(state.data["graph_onenote_delivered"]) == 2
    assert "pending_graph" not in state.data
    # Re-sync: events/tasks upsert, notes deduped by persisted markers.
    assert sync_graph(config, [work_day], pages, state=state, client=client) == 4
    assert len(fake.events) == 2 and len(fake.tasks) == 2 and len(fake.notes) == 2


def test_failure_queues_and_retry_delivers(tmp_path):
    config, _ = graph_client(tmp_path, FakeGraph(), onenote_section_name="Planner")
    state = State(tmp_path / "s.json")

    def boom(method, url, headers, body):
        raise OSError("down")

    down = GraphClient(config, transport=boom)
    day = make_day(tmp_path)
    page = make_page(tmp_path)
    assert sync_graph_detailed(config, [day], [page], state=state, client=down) == set()
    pending = state.data["pending_graph"]
    assert [p["key"] for p in pending] == ["2027-01-10", "page-88"]
    assert all(p["attempts"] == 1 for p in pending)
    # Still down: attempts grow, no duplicate queue entries.
    assert retry_pending_graph(config, state, client=down) == 0
    assert [p["attempts"] for p in state.data["pending_graph"]] == [2, 2]
    fake = FakeGraph()
    _, up = graph_client(tmp_path, fake, onenote_section_name="Planner")
    assert retry_pending_graph(config, state, client=up) == 5  # 2 events+2 tasks+1 note
    assert state.data["pending_graph"] == []
    assert len(fake.notes) == 1


def test_partial_failure_day_delivered_note_queued(tmp_path):
    fake = FakeGraph()
    # No OneNote section configured: day payload succeeds, note queues.
    config, client = graph_client(tmp_path, fake)
    state = State(tmp_path / "s.json")
    delivered = sync_graph_detailed(
        config, [make_day(tmp_path)], [make_page(tmp_path)], state=state, client=client
    )
    assert delivered == {"2027-01-10"}
    assert [p["key"] for p in state.data["pending_graph"]] == ["page-88"]
    # Configure the section, retry delivers just the note.
    config2, client2 = graph_client(tmp_path, fake, onenote_section_name="Planner")
    assert retry_pending_graph(config2, state, client=client2) == 1
    assert state.data["pending_graph"] == [] and len(fake.notes) == 1


def test_event_index_paging(tmp_path):
    fake = FakeGraph(paginate=True)
    for n in (1, 2):
        fake.events[("planner-cal-id", f"event-seed-{n}")] = {
            "id": f"event-seed-{n}",
            "iCalUId": f"planner-seed-{n}@boox-planner-sync",
            "subject": "seed",
            "body": {"contentType": "Text", "content": ""},
        }
    _, client = graph_client(tmp_path, fake)
    event = parse_ics_events(build_ics(DAY, 1, "x.pdf", ["day"]))[0]
    event["UID"] = "planner-seed-2@boox-planner-sync"
    assert client.upsert_event(event) == "event-seed-2"  # found on page 2, PATCHed
    assert len(fake.events) == 2


def test_urllib_transport_html_and_form_encoding(monkeypatch):
    from boox_planner_sync import graph_adapter

    seen = []

    class FakeResponse:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"id": "x"}'

    def fake_urlopen(req, timeout=None):
        seen.append(req)
        return FakeResponse()

    monkeypatch.setattr(graph_adapter.urllib.request, "urlopen", fake_urlopen)
    status, body = graph_adapter._urllib_transport(
        "POST", "https://example.invalid/pages", {}, {"_html": "<html>hi</html>"}
    )
    assert (status, body) == (201, {"id": "x"})
    assert seen[0].data == b"<html>hi</html>"
    assert seen[0].headers["Content-type"] == "text/html"
    graph_adapter._urllib_transport(
        "POST", "https://example.invalid/token", {}, {"_form": {"grant_type": "refresh_token"}}
    )
    assert seen[1].data == b"grant_type=refresh_token"
    assert seen[1].headers["Content-type"] == "application/x-www-form-urlencoded"


def test_create_note_full_html_document_and_plain_text_body(tmp_path):
    fake = FakeGraph()
    _, client = graph_client(tmp_path, fake, onenote_section_id="section-1")
    client.create_note(
        "Doc",
        "<!DOCTYPE html><html><head><title>Doc</title></head><body><p>x</p></body></html>",
        marker="marker-doc",
        delivered=set(),
    )
    assert fake.notes[-1][1].endswith("<p>marker-doc</p></body></html>")
    client.create_note("Plain", "just text", marker="marker-plain", delivered=set())
    assert "<p>just text</p>" in fake.notes[-1][1]


def test_upsert_event_utc_and_all_day_end_adjustment(tmp_path):
    fake = FakeGraph()
    _, client = graph_client(tmp_path, fake)
    client.upsert_event(
        {
            "UID": "planner-utc@boox-planner-sync",
            "SUMMARY": "UTC block",
            "DTSTART": "20270110T120000Z",
            "DTEND": "20270110T130000Z",
        }
    )
    utc_event = list(fake.events.values())[-1]
    assert utc_event["start"] == {"dateTime": "2027-01-10T12:00:00", "timeZone": "UTC"}
    assert utc_event["isAllDay"] is False
    client.upsert_event(
        {
            "UID": "planner-sameday@boox-planner-sync",
            "DTSTART": "20270110",
            "DTSTART_IS_DATE": "1",
            "DTEND": "20270110",
            "DTEND_IS_DATE": "1",
        }
    )
    all_day = list(fake.events.values())[-1]
    assert all_day["isAllDay"] is True
    assert all_day["end"]["dateTime"] == "2027-01-11T00:00:00"
    with pytest.raises(GraphError, match="lacks UID"):
        client.upsert_event({"SUMMARY": "no uid"})


def test_refresh_form_includes_scope_and_client_secret(tmp_path):
    fake = FakeGraph()
    _, client = graph_client(
        tmp_path,
        fake,
        token={
            "access": "stale",
            "refresh": "r",
            "client_id": "c",
            "client_secret": "s",
            "tenant_id": "t",
            "scope": ["offline_access", "Calendars.ReadWrite"],
            "expiry": "2020-01-01T00:00:00Z",
        },
    )
    client.calendar_id()
    form = fake.calls[0][3]["_form"]
    assert form["scope"] == "offline_access Calendars.ReadWrite"
    assert form["client_secret"] == "s"
    assert "login.microsoftonline.com/t/" in fake.calls[0][1]

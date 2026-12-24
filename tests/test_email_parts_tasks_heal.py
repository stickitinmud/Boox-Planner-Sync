"""2026-12-24 evening: email body-part toggles + Tasks healing.

Screenshot that evening: "1 23" Jan 16, "4 123" Jan 15 (plus
beside box read as 4), "t 123 ." Jan 15, "1 23" Jan 15, "123"
Jan 14 twice, "Task task task" Jan 14 twice. Those polls ran
before the plus/whitespace/pagination fixes were pulled, but
code gaps kept them alive afterwards: Google matching was
exact-title only, existing state duplicates were never
re-suppressed, existing OCR titles never healed, plus geometry
was synthetic-only, and a no-change Pull+Poll never synced.
"""
from datetime import date

import pymupdf

from boox_planner_sync.checklist import (
    ChecklistConfig, ChecklistSlot, leading_plus_or_t)
from boox_planner_sync.checklist_sync import (
    apply_observations, checklist_state, duplicate_suppressed_uids,
    sync_tasks)
from boox_planner_sync.email_delivery import (
    SmtpConfig, build_message, email_parts_mode)
from boox_planner_sync.gui import GuiApp
from boox_planner_sync.pipeline import DayResult
from boox_planner_sync.state import State


def make_day(tmp_path):
    extract = tmp_path / "2027-01-15.pdf"
    extract.write_bytes(b"%PDF fake")
    return DayResult(
        date=date(2027, 1, 15), pages=[1], kinds=["day"],
        extract_path=extract, ics_path=tmp_path / "x.ics",
        sequence=1, ocr_lines=["9:00 AM standup"],
        checkbox_reports=[{"slot": 2, "box_source": "printed",
                           "state": "open", "mark": None,
                           "text": "123"}],
        notes_markdown="- call bank",
        notes_html="<ul><li>call bank</li></ul>")


def make_cfg(**kw):
    fields = dict(host="smtp.example.com", username="p@example.com",
                  email_from="p@example.com", email_to="me@example.com",
                  checklist_email="on", notes_ocr="on")
    fields.update(kw)
    return SmtpConfig(**fields)


def body_types(msg):
    return [p.get_content_type() for p in msg.walk()
            if p.get_content_type() in ("text/plain", "text/html")
            and p.get_content_disposition() != "attachment"]


def test_email_parts_both_is_multipart_alternative(tmp_path):
    msg = build_message(make_cfg(), make_day(tmp_path))
    assert body_types(msg) == ["text/plain", "text/html"]
    assert any(p.get_content_type() == "multipart/alternative"
               for p in msg.walk())


def test_email_parts_plain_only_and_html_only(tmp_path):
    cfg = make_cfg()
    cfg.email_html = False
    msg = build_message(cfg, make_day(tmp_path))
    assert body_types(msg) == ["text/plain"]
    assert "123" in msg.get_body(("plain",)).get_content()

    cfg = make_cfg()
    cfg.email_plain = False
    msg = build_message(cfg, make_day(tmp_path))
    assert body_types(msg) == ["text/html"]
    assert msg.get_body(("plain",)) is None
    assert "123" in msg.get_body(("html",)).get_content()


def test_email_parts_both_off_falls_back_to_plain(tmp_path):
    cfg = make_cfg()
    cfg.email_plain = False
    cfg.email_html = False
    assert (cfg.email_plain, cfg.email_html) == (True, False)
    assert body_types(build_message(cfg, make_day(tmp_path))) == \
        ["text/plain"]
    # Selected state stays both-off; builder falls back to plain.
    assert email_parts_mode(
        {"BPS_EMAIL_PLAIN": "off", "BPS_EMAIL_HTML": "off"}) == \
        (False, False)
    assert cfg.email_body_fallback


def test_email_parts_env_and_format_derivation():
    assert email_parts_mode({}) == (True, True)
    assert email_parts_mode({"BPS_EMAIL_FORMAT": "markdown"}) == \
        (True, False)
    assert email_parts_mode({"BPS_EMAIL_HTML": "off"}) == (True, False)
    assert email_parts_mode({"BPS_EMAIL_PLAIN": "off"}) == (False, True)
    cfg = SmtpConfig.from_env({"BPS_EMAIL_PLAIN": "off"})
    assert (cfg.email_plain, cfg.email_html) == (False, True)


def test_html_is_selectable_no_disabled_label(tmp_path):
    msg = build_message(make_cfg(), make_day(tmp_path))
    html = msg.get_body(("html",)).get_content()
    assert "user-select:text" in html
    assert "-webkit-user-select:text" in html
    assert "user-select:none" not in html
    assert "<label>" not in html  # disabled-checkbox label wrapper


def test_gui_email_parts_persist_both_off_allowed(tmp_path):
    (tmp_path / ".env").write_text(
        "BPS_EMAIL_TO_WORK=me@work.example.com\nSECRET=keepme\n")
    app = GuiApp(repo=tmp_path, environ={})
    assert app.set_email_parts(True, False)["ok"]
    env = (tmp_path / ".env").read_text()
    assert "BPS_EMAIL_PLAIN=on" in env
    assert "BPS_EMAIL_HTML=off" in env
    assert "SECRET=keepme" in env
    both_off = app.set_email_parts(False, False)
    assert both_off["ok"] and both_off["email_body_fallback"]
    env = (tmp_path / ".env").read_text()
    assert "BPS_EMAIL_PLAIN=off" in env
    assert "BPS_EMAIL_HTML=off" in env
    routes = app.route_info(app.config())
    assert routes["email_plain"] is False
    assert routes["email_html"] is False


def test_graph_html_only_sends_html_body(tmp_path):
    from boox_planner_sync.graph_adapter import GraphClient, GraphConfig

    cfg = make_cfg()
    cfg.email_plain = False
    msg = build_message(cfg, make_day(tmp_path))
    sent = {}

    def transport(method, url, headers, body):
        sent.update(body or {})
        return 202, {}

    client = GraphClient(GraphConfig(token_file=str(tmp_path / "t.json")),
                         transport=transport)
    client._access_token = lambda: "x"  # noqa: S105 - test stub
    client.send_mail(msg)
    assert sent["message"]["body"]["contentType"] == "HTML"
    assert "123" in sent["message"]["body"]["content"]


# -- Tasks healing ---------------------------------------------------


def slot(n=2, day="2027-01-15"):
    return ChecklistSlot(
        source="planner-top-priorities",
        provenance={"date": day, "page": 86, "kind": "day", "slot": n},
        checkbox=pymupdf.Rect(100, 100, 111, 111),
        row=pymupdf.Rect(100, 98, 320, 114))


def test_slanted_plus_beside_box_detected():
    # Slanted strokes: rects fatter than axis-aligned synthetics.
    rects = [pymupdf.Rect(117, 99, 123, 112),   # slanted vertical
             pymupdf.Rect(114, 103, 126, 108),  # slanted horizontal
             pymupdf.Rect(132, 101, 137, 110),
             pymupdf.Rect(140, 101, 145, 110)]
    kind, _ = leading_plus_or_t(slot(), rects)
    assert kind == "plus"


def test_single_stroke_plus_beside_box_detected():
    rects = [pymupdf.Rect(115, 99, 126, 112),
             pymupdf.Rect(132, 101, 137, 110)]
    lines = [[(120.5, 99), (120.5, 112), (120.5, 105.5),
              (115, 105.5), (126, 105.5)],
             [(132, 101), (137, 110)]]
    kind, _ = leading_plus_or_t(slot(), rects, lines)
    assert kind == "plus"


def test_plus_overlapping_box_edge_beside_detected():
    rects = [pymupdf.Rect(112, 100, 114, 111),
             pymupdf.Rect(108, 104, 119, 106),
             pymupdf.Rect(124, 101, 129, 110)]
    kind, _ = leading_plus_or_t(slot(), rects)
    assert kind == "plus"


def _obs(n, day, text, leading=None, force=False):
    return {"slot": slot(n, day), "state": "open", "ocr_text": text,
            "force_add": force, "leading": leading}


def test_existing_misread_titles_heal(tmp_path):
    st, cfg = State(tmp_path / "s.json"), ChecklistConfig(enabled=True)
    apply_observations(st, [_obs(4, "2027-01-15", "4 123"),
                            _obs(6, "2027-01-15", "t 123 .")],
                       cfg, allow_backfill=True)
    apply_observations(st, [_obs(4, "2027-01-15", "+123", "plus"),
                            _obs(6, "2027-01-15", "t 123", "t")],
                       cfg, allow_backfill=True)
    titles = sorted(t["title"]
                    for t in checklist_state(st)["tasks"].values())
    assert titles == ["+123", "t 123"]


def test_existing_whitespace_duplicates_suppressed_in_sync(tmp_path):
    st, cfg = State(tmp_path / "s.json"), ChecklistConfig(enabled=True)
    # Pre-fix state: all three created before suppression existed.
    cs = checklist_state(st)
    for n, day, title, gid in [
            (2, "2027-01-14", "123", "g14"),
            (2, "2027-01-15", "1 23", "g15"),
            (2, "2027-01-16", "1 23", "g16")]:
        uid = slot(n, day).task_uid
        cs["tasks"][uid] = {
            "task_uid": uid, "title": title, "state": "open",
            "provenance": {"date": day, "slot": n},
            "first_seen": day, "google_task_id": gid,
            "title_source": "ocr", "deleted": False}
    suppressed = duplicate_suppressed_uids(cs["tasks"].values())
    assert len(suppressed) == 2

    deleted, upserted = [], []

    class FakeGoogle:
        def list_checklist_tasks(self):
            return []

        def upsert_checklist_task(self, task):
            upserted.append(task["title"])
            return task.get("google_task_id") or "g-new"

        def delete_checklist_task(self, uid, title=None,
                                  google_task_id=None, due=None):
            deleted.append(google_task_id)
            return True

    result = sync_tasks(st, cfg, google_client=FakeGoogle())
    assert result["suppressed_duplicates"] == 2
    assert upserted == ["123"]  # keeper only
    assert sorted(deleted) == ["g15", "g16"]


def test_force_add_not_suppressed_as_duplicate(tmp_path):
    tasks = [
        {"task_uid": "a", "title": "123", "state": "open",
         "provenance": {"date": "2027-01-14"}, "first_seen": "1"},
        {"task_uid": "b", "title": "123", "state": "open",
         "force_add": True,
         "provenance": {"date": "2027-01-15"}, "first_seen": "2"},
    ]
    assert duplicate_suppressed_uids(tasks) == {}


def test_google_whitespace_variant_heals_same_due(tmp_path):
    from boox_planner_sync.google_adapter import GoogleClient, GoogleConfig

    calls = []
    existing = [
        {"id": "g1", "title": "1 23",
         "due": "2027-01-14T00:00:00.000Z"},
        {"id": "g2", "title": "123",
         "due": "2027-01-14T00:00:00.000Z"},
        {"id": "g3", "title": "Task task task",
         "due": "2027-01-14T00:00:00.000Z"},
        {"id": "g4", "title": "Task task task",
         "due": "2027-01-14T00:00:00.000Z"},
    ]

    def transport(method, url, headers, body):
        calls.append((method, url, body))
        if url.endswith("/users/@me/lists?maxResults=100"):
            return 200, {"items": [{"id": "L1", "title": "Boox-Planner"}]}
        if method == "GET":
            return 200, {"items": existing}
        return 200, {"id": "new"}

    cfg = GoogleConfig(token_file=str(tmp_path / "t.json"),
                       checklist_tasks_list="Boox-Planner")
    client = GoogleClient(cfg, transport=transport)
    client._access_token = lambda: "x"  # noqa: S105 - test stub
    task = {"task_uid": "u1", "title": "123", "state": "open",
            "google_task_id": None,
            "provenance": {"date": "2027-01-14", "slot": 2}}
    # Finds whitespace variant, deletes the exact duplicate.
    assert client.upsert_checklist_task(task) == "g1"
    task2 = dict(task, task_uid="u2", title="Task task task")
    assert client.upsert_checklist_task(task2) == "g3"
    deletes = [url for method, url, _ in calls if method == "DELETE"]
    assert len(deletes) == 2
    assert any(url.endswith("/g2") for url in deletes)
    assert any(url.endswith("/g4") for url in deletes)
    assert not [c for c in calls if c[0] == "POST"]


def test_no_change_heal_runs_once(tmp_path, monkeypatch):
    from boox_planner_sync.webdav import Poller

    monkeypatch.setenv("BPS_CHECKLIST", "on")
    st = State(tmp_path / "s.json")
    cs = checklist_state(st)
    for day, title, gid in [("2027-01-14", "123", "g14"),
                            ("2027-01-15", "1 23", "g15")]:
        uid = slot(2, day).task_uid
        cs["tasks"][uid] = {
            "task_uid": uid, "title": title, "state": "open",
            "provenance": {"date": day, "slot": 2},
            "first_seen": day, "google_task_id": gid,
            "title_source": "ocr", "deleted": False}
    deleted = []

    class FakeGoogle:
        def list_checklist_tasks(self):
            return []

        def upsert_checklist_task(self, task):
            return task.get("google_task_id") or "g-new"

        def delete_checklist_task(self, uid, title=None,
                                  google_task_id=None, due=None):
            deleted.append(google_task_id)
            return True

    poller = Poller.__new__(Poller)
    poller.state = st
    poller.google_client = FakeGoogle()
    poller.caldav_client = None
    poller.config = type("C", (), {"google": None, "caldav": None})()
    poller._status = lambda *a, **k: None
    poller._checklist_heal(st)
    assert deleted == ["g15"]
    assert checklist_state(st)["heal_version"] == 2
    poller._checklist_heal(st)  # gated: no second pass
    assert deleted == ["g15"]


def test_all_four_toggle_combos_keep_ics_pdf_and_tasks(tmp_path):
    """Hard requirement (Sean, 2026-12-24): body toggles are
    presentation only. Every combination -- both off included --
    keeps ICS + PDF attachments, and Google/CalDAV task delivery
    runs regardless."""
    expected = {
        (True, True): ["text/plain", "text/html"],
        (True, False): ["text/plain"],
        (False, True): ["text/html"],
        (False, False): ["text/plain"],  # plain-text fallback body
    }
    for (plain, html), types in expected.items():
        cfg = make_cfg(email_format="both")
        cfg.email_plain = plain
        cfg.email_html = html
        msg = build_message(cfg, make_day(tmp_path))
        assert body_types(msg) == types, (plain, html)
        attachments = {p.get_filename(): p.get_content_type()
                       for p in msg.iter_attachments()}
        assert attachments == {"2027-01-15.ics": "text/calendar",
                               "2027-01-15.pdf": "application/pdf"}, \
            (plain, html)
        body = msg.get_body(("plain", "html")).get_content()
        assert "123" in body
        if not plain and not html:
            # Fallback is clean plain text, not raw Markdown,
            # even with BPS_EMAIL_FORMAT=both.
            assert "\u2022 call bank" in body
            assert "- call bank" not in body

    # Task delivery has no dependency on email body config at all.
    st = State(tmp_path / "tasks.json")
    cs = checklist_state(st)
    uid = slot(2, "2027-01-15").task_uid
    cs["tasks"][uid] = {
        "task_uid": uid, "title": "123", "state": "open",
        "provenance": {"date": "2027-01-15", "slot": 2},
        "first_seen": "2027-01-15", "google_task_id": None,
        "title_source": "ocr", "deleted": False}
    calls = {"google": 0, "caldav": 0}

    class FakeGoogle:
        def list_checklist_tasks(self):
            return []

        def upsert_checklist_task(self, task):
            calls["google"] += 1
            return "g1"

    class FakeCaldav:
        def upsert_checklist_task(self, task):
            calls["caldav"] += 1
            return task

    result = sync_tasks(st, ChecklistConfig(enabled=True),
                        caldav_client=FakeCaldav(),
                        google_client=FakeGoogle())
    assert calls == {"google": 1, "caldav": 1}
    assert result["google"] == 1 and result["caldav"] == 1

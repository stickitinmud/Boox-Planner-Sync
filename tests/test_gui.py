"""LAN web GUI: status masking, auth, pull+poll sequence, logs."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request

from boox_planner_sync.gui import GuiApp, make_server


def fake_runner(calls, fail_on=None):
    def run(argv, cwd, timeout=900):
        calls.append(list(argv))
        if fail_on and argv[: len(fail_on)] == fail_on:
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        out = ""
        if argv[:2] == ["git", "rev-parse"] and "--short" in argv:
            out = "abc1234\n"
        elif argv[:2] == ["git", "rev-parse"]:
            out = "main\n"
        elif argv[0] == "systemctl" and "is-active" in argv:
            out = "active\n"
        elif argv[0] == "journalctl":
            out = "poll: no change\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    return run


def make_app(tmp_path, calls=None, environ=None, fail_on=None):
    (tmp_path / "state").mkdir(exist_ok=True)
    state = {
        "days": {"2027-01-12": {}},
        "outbox": {"a": {}},
        "planners": {"Planner/2027.pdf": {}},
        "pending_deliveries": [
            {"date": "2027-01-12", "route": "work", "attempts": 3, "body": "secret"}
        ],
        "pending_google": [],
        "history": [{"event": "poll", "days": 1}],
    }
    (tmp_path / "state" / "state.json").write_text(json.dumps(state))
    env = {
        "BPS_PLANNER_DIR": "Planner",
        "BPS_EMAIL_TO": "me@example.com",
        "BPS_EMAIL_TO_WORK": "me@work.example",
        "BPS_SMTP_HOST": "smtp.example.com",
        "BPS_SMTP_PASSWORD": "hunter2",
        "BPS_WEBDAV_PASSWORD": "hunter2",
    }
    env.update(environ or {})
    return GuiApp(
        repo=tmp_path, environ=env, runner=fake_runner(calls if calls is not None else [], fail_on)
    )


def test_status_masks_secrets_and_reports_queues(tmp_path):
    status = make_app(tmp_path).status()
    blob = json.dumps(status)
    assert "hunter2" not in blob
    assert status["git_head"] == "abc1234"
    assert status["timer_active"] == "active"
    assert status["planners"] == ["Planner", "Planner/2027.pdf"]
    assert status["pending"]["total"] == 1
    item = status["pending"]["queues"]["email"]["items"][0]
    assert item == {"date": "2027-01-12", "route": "work", "attempts": 3}
    assert status["routes"]["work_email"] == "me@work.example"
    assert status["routes"]["adapters"]["email"] is True
    assert status["auth_required"] is False


def test_pull_poll_runs_pull_install_poll_in_order(tmp_path):
    calls = []
    result = make_app(tmp_path, calls).run_action("pull-poll")
    assert result["ok"] is True
    assert calls[0] == ["git", "pull"]
    assert "install" in calls[1] and calls[1][-2:] == ["-e", "."]
    assert calls[2][-2:] == ["poll", "--once"]


def test_pull_poll_stops_at_first_failure(tmp_path):
    calls = []
    result = make_app(tmp_path, calls, fail_on=["git", "pull"]).run_action("pull-poll")
    assert result["ok"] is False
    assert len(result["steps"]) == 1
    assert "boom" in result["steps"][0]["output"]


def test_logs_from_journal(tmp_path):
    assert make_app(tmp_path).logs()["source"] == "journal"


def test_last_error_excerpt_from_last_error_line_to_end():
    from boox_planner_sync.gui import last_error_excerpt

    text = "\n".join(
        [
            "poll: no change",
            "email delivery failed for 2027-01-12: SMTP authentication fail",
            "no change",
            "ignoring non-planner PDF in planner folder: BooxCalendar/x.dailycal.2027.pdf",
            "no change",
            "Finished boox-planner-sync.service",
        ]
    )
    assert last_error_excerpt(text) == (
        "ignoring non-planner PDF in planner folder: BooxCalendar/x.dailycal.2027.pdf\n"
        "no change\n"
        "Finished boox-planner-sync.service"
    )
    # Error as the final line copies just that line.
    assert last_error_excerpt("ok\nTraceback (most recent call last):") == (
        "Traceback (most recent call last):"
    )
    assert last_error_excerpt("poll: no change\nprocessed 1 day(s)") == ""
    assert last_error_excerpt("") == ""


def test_logs_include_last_error_and_page_has_copy_button(tmp_path):
    app = make_app(tmp_path)
    assert app.logs()["last_error"] == ""  # fake journal: no change
    server, base = serve(app)
    try:
        code, page = fetch(base + "/")
        assert code == 200
        assert 'id="copy-error"' in page and "Copy Last Error" in page
        # Plain-HTTP LAN: clipboard API fallback must be present.
        assert "execCommand('copy')" in page
        code, body = fetch(base + "/api/logs")
        assert code == 200 and "last_error" in json.loads(body)
    finally:
        server.shutdown()


def serve(app):
    server = make_server("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def fetch(url, headers=None, method="GET"):
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_http_page_responsive_and_api(tmp_path):
    server, base = serve(make_app(tmp_path))
    try:
        code, page = fetch(base + "/")
        assert code == 200
        assert 'name="viewport"' in page
        assert "Pull + Poll" in page and "Poll Now" in page
        code, body = fetch(base + "/api/status")
        assert code == 200 and json.loads(body)["pending"]["total"] == 1
        # POST without the custom header is refused (CSRF guard).
        code, _ = fetch(base + "/api/poll", method="POST")
        assert code == 403
        code, body = fetch(base + "/api/poll", {"X-BPS-GUI": "1"}, method="POST")
        assert code == 200 and json.loads(body)["ok"] is True
    finally:
        server.shutdown()


def test_http_token_required_when_set(tmp_path):
    app = make_app(tmp_path, environ={"BPS_GUI_TOKEN": "s3cret-token"})
    server, base = serve(app)
    try:
        code, _ = fetch(base + "/api/status")
        assert code == 401
        code, _ = fetch(base + "/api/status", {"X-BPS-Token": "wrong"})
        assert code == 401
        code, body = fetch(base + "/api/status", {"X-BPS-Token": "s3cret-token"})
        assert code == 200
        assert "s3cret-token" not in body
    finally:
        server.shutdown()


class FakeDav:
    def __init__(self):
        self.calls = []

    def list_recursive(self, path):
        self.calls.append(path)
        from datetime import UTC, datetime

        return [
            {"href": f"/dav/files/u/{path}/2027.pdf", "is_dir": False,
             "size": 2187178, "modified": datetime(2026, 12, 23, 16, 0, tzinfo=UTC)},
            {"href": f"/dav/files/u/{path}/Extracts", "is_dir": True,
             "size": None, "modified": None},
            {"href": f"/dav/files/u/{path}/Extracts/2027-01-12.pdf",
             "is_dir": False, "size": 83112, "modified": None},
        ]


def test_files_lists_planner_and_extracts_without_credentials(tmp_path):
    app = make_app(
        tmp_path,
        environ={
            "BPS_PLANNER_DIR": "BooxCalendar",
            "BPS_OUTPUT_PATH": "BooxCalendar/Extracts",
            "BPS_WEBDAV_URL": "https://cloud.example.com/dav",
            "BPS_WEBDAV_USER": "u@example.com",
        },
    )
    app._dav_client = FakeDav()
    result = app.files()
    assert result["roots"] == ["BooxCalendar"]  # Extracts inside it
    paths = [e["path"] for e in result["entries"]]
    assert "BooxCalendar/2027.pdf" in paths
    assert "BooxCalendar/Extracts/2027-01-12.pdf" in paths
    pdf = next(e for e in result["entries"] if e["name"] == "2027.pdf")
    assert pdf["size"] == 2187178 and pdf["modified"].startswith("2026-12-23")
    assert "hunter2" not in json.dumps(result)


def test_files_rejects_paths_outside_roots(tmp_path):
    app = make_app(tmp_path, environ={"BPS_PLANNER_DIR": "BooxCalendar"})
    app._dav_client = FakeDav()
    assert "outside" in app.files("../etc")["error"]
    assert "outside" in app.files("OtherFolder")["error"]
    assert app.files("BooxCalendar/Extracts")["entries"]


def test_page_script_has_no_literal_newline_in_js_strings():
    # PAGE is a plain Python string: a single-backslash n in the JS
    # becomes a real newline inside a JS string literal, which is a
    # SyntaxError that kills the whole script (all sections stuck on
    # "loading..."). JS escapes in PAGE must be double-escaped.
    import re

    from boox_planner_sync.gui import PAGE

    script = re.search(r"<script>(.*)</script>", PAGE, re.S).group(1)
    assert ".join('\n')" not in script
    assert ".join('\\n')" in script


def test_pull_poll_deferred_restart_not_scheduled_until_after_response(tmp_path):
    # Regression (Klopper 2026-12-24 21:32): scheduling the GUI
    # restart inside run_action raced it against the HTTP
    # response; the poll succeeded but the phone showed
    # "TypeError: Failed to fetch". Deferred mode decides only.
    calls = []
    app = make_app(tmp_path, calls)
    result = app.run_action("pull-poll", defer_gui_restart=True)
    assert result["ok"] is True
    assert result["gui_restart"]["scheduled"] is True
    assert result["gui_restart"]["deferred"] is True
    assert not any(c[0] == "systemd-run" for c in calls)
    # The handler calls this after flushing the response.
    assert app.schedule_gui_restart()["scheduled"] is True
    assert any(c[0] == "systemd-run" and "restart" in c for c in calls)


def test_http_pull_poll_responds_then_schedules_restart(tmp_path):
    calls = []
    app = make_app(tmp_path, calls)
    server, base = serve(app)
    try:
        code, body = fetch(
            base + "/api/pull-poll", {"X-BPS-GUI": "1"}, method="POST"
        )
        assert code == 200
        result = json.loads(body)
        assert result["ok"] is True
        assert result["gui_restart"]["scheduled"] is True
        # Restart scheduled (after the response above was read).
        assert any(c[0] == "systemd-run" and "restart" in c for c in calls)
        # Boot id lets the page wait for the new GUI process.
        code, body = fetch(base + "/api/status")
        assert json.loads(body)["gui_boot"] == app.boot_id
    finally:
        server.shutdown()


def test_page_treats_restart_disconnect_as_restarting_not_error():
    from boox_planner_sync.gui import PAGE

    # A dropped connection during pull-poll/restart-gui waits for
    # the new GUI (different gui_boot) and reloads instead of
    # showing "error: TypeError: Failed to fetch".
    assert "waitForGuiRestart" in PAGE
    assert "GUI restarting, waiting for it to come back" in PAGE
    assert "body.gui_boot!==oldBoot" in PAGE

"""Config validation, WebDAV retry/backoff, structured status lines."""

import json
import urllib.error

import pytest

from boox_planner_sync import cli
from boox_planner_sync.state import State
from boox_planner_sync.webdav import (
    Config,
    HttpDavClient,
    Poller,
    call_with_retries,
    status_line,
)

PASSWORD = "s3cr3t-app-password-value"

VALID_ENV = {
    "BPS_WEBDAV_URL": "https://cloud.example.com/dav/files/USER",
    "BPS_WEBDAV_USER": "USER",
    "BPS_WEBDAV_PASSWORD": PASSWORD,
    "BPS_PLANNER_PATH": "Planner/planner-2027.pdf",
}


def env_with(**overrides):
    env = dict(VALID_ENV)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def config_error(env) -> str:
    with pytest.raises(SystemExit) as excinfo:
        Config.from_env(env)
    return str(excinfo.value)


# --- config validation ---------------------------------------------------


def test_valid_env_defaults():
    config = Config.from_env(env_with())
    assert config.webdav_url == "https://cloud.example.com/dav/files/USER"
    assert config.poll_interval == 120
    assert config.webdav_retries == 3
    assert config.log_format == "text"


def test_trailing_slash_stripped_from_url():
    config = Config.from_env(env_with(BPS_WEBDAV_URL="https://example.com/dav/"))
    assert config.webdav_url == "https://example.com/dav"


@pytest.mark.parametrize(
    "name",
    [
        "BPS_WEBDAV_URL",
        "BPS_WEBDAV_USER",
        "BPS_WEBDAV_PASSWORD",
        "BPS_PLANNER_PATH",
    ],
)
def test_missing_required_var_named(name):
    message = config_error(env_with(**{name: None}))
    assert name in message
    assert PASSWORD not in message


def test_all_missing_vars_listed_at_once():
    message = config_error({})
    for name in VALID_ENV:
        assert name in message


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_required_var_counts_as_missing(blank):
    message = config_error(env_with(BPS_PLANNER_PATH=blank))
    assert "BPS_PLANNER_PATH" in message


@pytest.mark.parametrize(
    "url",
    [
        "not-a-url",
        "ftp://cloud.example.com/dav",
        "https://",
        "https://exa mple.com/dav",
        "//cloud.example.com/dav",
    ],
)
def test_malformed_url_named_not_echoed(url):
    message = config_error(env_with(BPS_WEBDAV_URL=url))
    assert "BPS_WEBDAV_URL" in message
    assert "not a valid" in message
    assert PASSWORD not in message


def test_distinctive_malformed_url_not_echoed():
    url = "ht!tp://weird-host.invalid/dav"
    message = config_error(env_with(BPS_WEBDAV_URL=url))
    assert url not in message
    assert "weird-host" not in message


def test_url_with_embedded_credentials_rejected_without_echo():
    url = "https://USER:embedded-secret@cloud.example.com/dav"
    message = config_error(env_with(BPS_WEBDAV_URL=url))
    assert "BPS_WEBDAV_URL" in message
    assert "embedded-secret" not in message
    assert PASSWORD not in message


def test_malformed_extract_base_url_named():
    message = config_error(env_with(BPS_EXTRACT_BASE_URL="::bad"))
    assert "BPS_EXTRACT_BASE_URL" in message


@pytest.mark.parametrize(
    "name",
    ["BPS_POLL_INTERVAL", "BPS_STABILITY_WAIT", "BPS_WEBDAV_RETRIES"],
)
def test_non_integer_var_named(name):
    message = config_error(env_with(**{name: "soon"}))
    assert name in message
    assert PASSWORD not in message


@pytest.mark.parametrize(
    "name,value",
    [
        ("BPS_POLL_INTERVAL", "0"),
        ("BPS_POLL_INTERVAL", "-5"),
        ("BPS_STABILITY_WAIT", "-1"),
        ("BPS_WEBDAV_RETRIES", "-1"),
    ],
)
def test_out_of_range_var_named(name, value):
    message = config_error(env_with(**{name: value}))
    assert name in message


def test_multiple_problems_reported_together():
    message = config_error(env_with(BPS_WEBDAV_URL="nope", BPS_POLL_INTERVAL="soon"))
    assert "BPS_WEBDAV_URL" in message
    assert "BPS_POLL_INTERVAL" in message


def test_invalid_log_format_named():
    message = config_error(env_with(BPS_LOG_FORMAT="xml"))
    assert "BPS_LOG_FORMAT" in message


def test_log_format_json_case_insensitive_and_retries_parsed():
    config = Config.from_env(env_with(BPS_LOG_FORMAT="JSON", BPS_WEBDAV_RETRIES="5"))
    assert config.log_format == "json"
    assert config.webdav_retries == 5


# --- retry helper --------------------------------------------------------


def http_error(code, headers=None):
    return urllib.error.HTTPError(
        "https://cloud.example.com/dav/x", code, "err", headers or {}, None
    )


class Flaky:
    """Callable failing with the given errors, then returning a value."""

    def __init__(self, errors, value="ok"):
        self.errors = list(errors)
        self.value = value
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.value


def test_retry_succeeds_after_connection_errors():
    fn = Flaky([urllib.error.URLError("refused")] * 2)
    sleeps = []
    assert call_with_retries(fn, sleep=sleeps.append) == "ok"
    assert fn.calls == 3
    assert sleeps == [0.5, 1.0]  # exponential backoff


def test_retry_succeeds_after_http_503_and_429():
    fn = Flaky([http_error(503), http_error(429)])
    assert call_with_retries(fn, sleep=lambda _: None) == "ok"
    assert fn.calls == 3


def test_retry_gives_up_after_max_retries():
    fn = Flaky([urllib.error.URLError("down")] * 10)
    sleeps = []
    with pytest.raises(urllib.error.URLError):
        call_with_retries(fn, retries=2, sleep=sleeps.append)
    assert fn.calls == 3  # first attempt + 2 retries
    assert len(sleeps) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404, 405])
def test_no_retry_on_client_errors(code):
    fn = Flaky([http_error(code)] * 5)
    sleeps = []
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        call_with_retries(fn, sleep=sleeps.append)
    assert excinfo.value.code == code
    assert fn.calls == 1
    assert sleeps == []


def test_zero_retries_single_attempt():
    fn = Flaky([http_error(500)] * 5)
    with pytest.raises(urllib.error.HTTPError):
        call_with_retries(fn, retries=0, sleep=lambda _: None)
    assert fn.calls == 1


def test_backoff_capped():
    fn = Flaky([http_error(500)] * 3)
    sleeps = []
    assert call_with_retries(fn, base_delay=10.0, max_delay=15.0, sleep=sleeps.append) == "ok"
    assert sleeps == [10.0, 15.0, 15.0]


def test_retry_after_header_respected_and_capped():
    fn = Flaky([http_error(429, {"Retry-After": "2"})])
    sleeps = []
    assert call_with_retries(fn, sleep=sleeps.append) == "ok"
    assert sleeps == [2.0]

    fn = Flaky([http_error(503, {"Retry-After": "3600"})])
    sleeps = []
    assert call_with_retries(fn, max_delay=30.0, sleep=sleeps.append) == "ok"
    assert sleeps == [30.0]


def test_non_transient_error_not_retried():
    fn = Flaky([ValueError("bug")] * 5)
    with pytest.raises(ValueError):
        call_with_retries(fn, sleep=lambda _: None)
    assert fn.calls == 1


# --- HttpDavClient with a fake transport ---------------------------------


class FakeResponse:
    def __init__(self, body=b"", headers=None):
        self._body = body
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeTransport:
    """urlopen stand-in: per-method queue of responses/exceptions."""

    def __init__(self, outcomes):
        self.outcomes = {m: list(v) for m, v in outcomes.items()}
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        outcome = self.outcomes[req.get_method()].pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def make_client(transport, sleeps, **config_overrides):
    config = Config(
        webdav_url="https://cloud.example.com/dav",
        username="USER",
        password=PASSWORD,
        planner_path="Planner/planner.pdf",
        **config_overrides,
    )
    return HttpDavClient(config, sleep=sleeps.append, urlopen=transport)


def test_client_etag_retries_transient_failure(caplog):
    transport = FakeTransport(
        {
            "HEAD": [
                http_error(503),
                urllib.error.URLError("reset"),
                FakeResponse(headers={"ETag": '"v9"'}),
            ]
        }
    )
    sleeps = []
    client = make_client(transport, sleeps)
    with caplog.at_level("WARNING"):
        assert client.etag("Planner/planner.pdf") == '"v9"'
    assert len(transport.requests) == 3
    assert sleeps == [0.5, 1.0]
    # Retry warnings carry no credentials.
    assert PASSWORD not in caplog.text
    assert "HTTP 503" in caplog.text


def test_client_download_404_not_retried(tmp_path):
    transport = FakeTransport({"GET": [http_error(404)] * 5})
    sleeps = []
    client = make_client(transport, sleeps)
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        client.download("Planner/planner.pdf", tmp_path / "p.pdf")
    assert excinfo.value.code == 404
    assert len(transport.requests) == 1
    assert sleeps == []


def test_client_download_succeeds_after_retry(tmp_path):
    transport = FakeTransport({"GET": [http_error(502), FakeResponse(body=b"%PDF-fake")]})
    client = make_client(transport, [])
    dest = tmp_path / "sub" / "p.pdf"
    client.download("Planner/planner.pdf", dest)
    assert dest.read_bytes() == b"%PDF-fake"


def test_client_upload_retries_put_and_ignores_mkcol_conflict(tmp_path):
    src = tmp_path / "x.ics"
    src.write_bytes(b"ics")
    transport = FakeTransport(
        {
            # Collections already exist: 405, ignored, not retried.
            "MKCOL": [http_error(405)] * 3,
            "PUT": [http_error(500), FakeResponse()],
        }
    )
    client = make_client(transport, [])
    client.upload(src, "Planner/Extracts/ics/x.ics")
    methods = [r.get_method() for r in transport.requests]
    assert methods == ["MKCOL", "MKCOL", "MKCOL", "PUT", "PUT"]


def test_client_respects_configured_retry_count():
    transport = FakeTransport({"HEAD": [http_error(503)] * 10})
    client = make_client(transport, [], webdav_retries=1)
    with pytest.raises(urllib.error.HTTPError):
        client.etag("Planner/planner.pdf")
    assert len(transport.requests) == 2


# --- structured status lines ---------------------------------------------


def test_status_line_text_unchanged():
    assert status_line("no change", "text") == "no change"
    assert status_line("poll failed", "text", level="error") == "poll failed"


def test_status_line_json():
    record = json.loads(status_line("processed 2 day(s)", "json", level="info", days=2))
    assert record["msg"] == "processed 2 day(s)"
    assert record["level"] == "info"
    assert record["days"] == 2
    assert record["ts"]  # ISO timestamp present


class ExplodingClient:
    def etag(self, path):
        raise RuntimeError("boom")


def run_one_failed_poll(tmp_path, log_format):
    lines = []

    def sleep(_seconds):
        raise KeyboardInterrupt  # break out of run_forever after one pass

    config = Config(
        webdav_url="https://cloud.example.com/dav",
        username="USER",
        password=PASSWORD,
        planner_path="Planner/planner.pdf",
        log_format=log_format,
    )
    poller = Poller(
        config,
        State(tmp_path / "state.json"),
        tmp_path / "work",
        client=ExplodingClient(),
        sleep=sleep,
        log=lines.append,
    )
    with pytest.raises(KeyboardInterrupt):
        poller.run_forever()
    return lines


def test_poller_failure_line_text_compatible(tmp_path):
    assert run_one_failed_poll(tmp_path, "text") == ["poll failed, will retry: boom"]


def test_poller_failure_line_json(tmp_path):
    (line,) = run_one_failed_poll(tmp_path, "json")
    record = json.loads(line)
    assert record["level"] == "error"
    assert record["msg"] == "poll failed, will retry: boom"
    assert PASSWORD not in line


# --- CLI poll output compatibility ---------------------------------------


class FakePoller:
    def __init__(self, config, state, work_dir):
        self.config = config

    def poll_once(self):
        return None


def run_cli_poll_once(monkeypatch, capsys, **env_overrides):
    for key, value in env_with(**env_overrides).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli, "Poller", FakePoller)
    assert cli.main(["poll", "--once"]) == 0
    return capsys.readouterr().out


def test_cli_poll_once_text_output_unchanged(monkeypatch, capsys):
    assert run_cli_poll_once(monkeypatch, capsys) == "no change\n"


def test_cli_poll_once_json_output(monkeypatch, capsys):
    out = run_cli_poll_once(monkeypatch, capsys, BPS_LOG_FORMAT="json")
    record = json.loads(out)
    assert record["msg"] == "no change"
    assert PASSWORD not in out


def test_cli_poll_bad_config_fails_fast(monkeypatch):
    for key in VALID_ENV:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["poll", "--once"])
    assert "BPS_WEBDAV_URL" in str(excinfo.value)

"""Stale exported BPS_SMTP_WORK_* must not survive .env removal.

Regression: work SMTP lines deleted from .env, but the shell that
had sourced the old file still exported them, so pending work
delivery retries kept authenticating against Exchange and failing
instead of falling back to personal Gmail SMTP.
"""

from datetime import date

from boox_planner_sync.email_delivery import SmtpConfig, retry_pending_deliveries
from boox_planner_sync.envfile import load_env_file, parse_env_file
from boox_planner_sync.state import State

ENV_TEXT = """\
BPS_SMTP_HOST=smtp.gmail.example
BPS_SMTP_PORT=465
BPS_SMTP_USER=me@example.com
BPS_SMTP_PASSWORD=app-password
BPS_EMAIL_TO=me@example.com
BPS_EMAIL_TO_WORK=me@work.example
"""


def stale_environ():
    # What `set -a && source .env` left behind before the sed delete.
    return {
        "BPS_SMTP_HOST": "smtp.gmail.example",
        "BPS_SMTP_WORK_HOST": "smtp.office365.com",
        "BPS_SMTP_WORK_PORT": "587",
        "BPS_SMTP_WORK_USER": "me@work.example",
        "BPS_SMTP_WORK_PASSWORD": "stale",
        "PATH": "/usr/bin",
    }


def test_parse_quoted_and_comments():
    values = parse_env_file("# c\nexport A='x)y'\nB=\"two words\"\nBADLINE\n")
    assert values == {"A": "x)y", "B": "two words"}


def test_removed_work_smtp_falls_back_to_personal(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(ENV_TEXT)
    environ = stale_environ()
    assert load_env_file(env_file, environ) == env_file
    assert not any(k.startswith("BPS_SMTP_WORK_") for k in environ)
    assert environ["PATH"] == "/usr/bin"  # non-BPS untouched
    config = SmtpConfig.from_env(environ)
    host, port, user, _pw, _ssl = config.server_for("work")
    assert (host, port, user) == ("smtp.gmail.example", 465, "me@example.com")


def test_no_env_file_leaves_environ_untouched(tmp_path):
    environ = stale_environ()
    assert load_env_file(tmp_path / "missing.env", environ) is None
    assert environ == stale_environ()


class FakeSmtp:
    def __init__(self, host, port, log):
        log.append(("connect", host, port))
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        self.log.append(("login", user))

    def send_message(self, msg):
        self.log.append(("send", msg["To"]))


def test_pending_work_retry_uses_current_config(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(ENV_TEXT)
    environ = stale_environ()
    load_env_file(env_file, environ)
    config = SmtpConfig.from_env(environ)

    extract = tmp_path / "2027-01-12.pdf"
    extract.write_bytes(b"%PDF-1.4 fake")
    state = State(tmp_path / "state.json")
    state.data["pending_deliveries"] = [
        {
            "date": date(2027, 1, 12).isoformat(),
            "kinds": ["day"],
            "sequence": 1,
            "ocr_lines": [],
            "extract_path": str(extract),
            "route": "work",
            "routes": ["work"],
            "work_extract_path": str(extract),
            "work_kinds": ["day"],
            "attempts": 27,
        }
    ]
    log = []
    sent = retry_pending_deliveries(config, state, smtp_factory=lambda h, p: FakeSmtp(h, p, log))
    assert sent == 1
    assert state.data["pending_deliveries"] == []
    assert ("connect", "smtp.gmail.example", 465) in log
    assert ("login", "me@example.com") in log
    assert ("send", "me@work.example") in log

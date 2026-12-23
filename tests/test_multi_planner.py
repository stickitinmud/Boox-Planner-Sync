"""Multi-planner polling: BPS_PLANNER_PATH with several files."""

from datetime import date
from pathlib import Path

import pytest

from boox_planner_sync.email_delivery import SmtpConfig
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config, Poller, parse_planner_routes
from conftest import scribble

JAN2 = date(2027, 1, 2)
JAN3 = date(2027, 1, 3)


class FakeDavMulti:
    def __init__(self):
        self.files: dict[str, tuple[Path, str]] = {}
        self.uploads: dict[str, bytes] = {}

    def etag(self, path):
        if path not in self.files:
            raise RuntimeError(f"HTTP 404 {path}")
        return self.files[path][1]

    def download(self, path, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.files[path][0].read_bytes())

    def upload(self, src, path):
        self.uploads[path] = Path(src).read_bytes()

    def delete(self, path):
        self.uploads.pop(path, None)

    def list_dir(self, path):
        prefix = path.strip("/") + "/"
        return sorted(p for p in self.files if p.startswith(prefix) and "/" not in p[len(prefix) :])


def make_poller(tmp_path, fake, planner_path, **config_kw):
    smtp_factory = config_kw.pop("smtp_factory", None)
    config = Config(
        webdav_url="https://example.invalid/dav",
        username="u",
        password="p",
        planner_path=planner_path,
        stability_wait=0,
        **config_kw,
    )
    return Poller(
        config,
        State(tmp_path / "state" / "state.json"),
        tmp_path / "work",
        client=fake,
        sleep=lambda _: None,
        smtp_factory=smtp_factory,
    )


def test_planner_paths_parsing():
    cfg = Config(
        webdav_url="https://example.invalid/dav",
        username="u",
        password="p",
        planner_path=" Planner/2026.pdf, Planner/2027.pdf ,Planner/2026.pdf",
    )
    assert cfg.planner_paths == ["Planner/2026.pdf", "Planner/2027.pdf"]


def test_env_empty_entry_rejected():
    env = {
        "BPS_WEBDAV_URL": "https://example.invalid/dav",
        "BPS_WEBDAV_USER": "u",
        "BPS_WEBDAV_PASSWORD": "p",
        "BPS_PLANNER_PATH": "Planner/2026.pdf,,Planner/2027.pdf",
    }
    with pytest.raises(SystemExit, match="BPS_PLANNER_PATH"):
        Config.from_env(env)


def test_two_planners_independent_baselines(variant_a, variant_b, tmp_path):
    base_a, idx_a = variant_a
    base_b, idx_b = variant_b
    fake = FakeDavMulti()
    fake.files["Planner/2026.pdf"] = (base_a, '"a1"')
    fake.files["Planner/2027.pdf"] = (base_b, '"b1"')
    poller = make_poller(tmp_path, fake, "Planner/2026.pdf,Planner/2027.pdf")

    result = poller.poll_once()
    assert result is not None and result.initialized
    assert fake.uploads == {}
    planners = poller.state.data["planners"]
    assert planners["Planner/2026.pdf"]["webdav_etag"] == '"a1"'
    assert planners["Planner/2027.pdf"]["webdav_etag"] == '"b1"'
    assert (
        planners["Planner/2026.pdf"]["fingerprint"] != planners["Planner/2027.pdf"]["fingerprint"]
    )
    assert poller.poll_once() is None

    # Ink in only the second planner: only it reprocesses.
    new_b = tmp_path / "new-b.pdf"
    scribble(base_b, new_b, [idx_b["day"][JAN3]])
    fake.files["Planner/2027.pdf"] = (new_b, '"b2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN3]
    assert any(p.endswith("ics/2027-01-03.ics") for p in fake.uploads)

    # Ink in only the first planner afterwards still works (its
    # baseline was not clobbered by the second planner's run).
    new_a = tmp_path / "new-a.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    fake.files["Planner/2026.pdf"] = (new_a, '"a2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2]
    assert poller.poll_once() is None


def test_both_changed_same_poll_merged(variant_a, variant_b, tmp_path):
    base_a, idx_a = variant_a
    base_b, idx_b = variant_b
    fake = FakeDavMulti()
    fake.files["Planner/2026.pdf"] = (base_a, '"a1"')
    fake.files["Planner/2027.pdf"] = (base_b, '"b1"')
    poller = make_poller(tmp_path, fake, "Planner/2026.pdf,Planner/2027.pdf")
    poller.poll_once()

    new_a, new_b = tmp_path / "na.pdf", tmp_path / "nb.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    scribble(base_b, new_b, [idx_b["day"][JAN3]])
    fake.files["Planner/2026.pdf"] = (new_a, '"a2"')
    fake.files["Planner/2027.pdf"] = (new_b, '"b2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2, JAN3]


def test_missing_planner_does_not_block_other(variant_a, tmp_path):
    base_a, idx_a = variant_a
    fake = FakeDavMulti()
    fake.files["Planner/2027.pdf"] = (base_a, '"a1"')
    poller = make_poller(tmp_path, fake, "Planner/2026.pdf,Planner/2027.pdf")
    result = poller.poll_once()  # 2026 missing (404), 2027 initializes
    assert result is not None and result.initialized

    new_a = tmp_path / "na.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    fake.files["Planner/2027.pdf"] = (new_a, '"a2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2]


def test_single_to_multi_inherits_baseline(variant_a, variant_b, tmp_path):
    base_a, _idx_a = variant_a
    base_b, _idx_b = variant_b
    fake = FakeDavMulti()
    fake.files["Planner/2027.pdf"] = (base_a, '"a1"')
    poller = make_poller(tmp_path, fake, "Planner/2027.pdf")
    assert poller.poll_once().initialized
    assert poller.state.data["webdav_etag"] == '"a1"'

    # Adding a second planner: the first keeps its baseline/etag
    # (no re-init), only the new one initializes.
    fake.files["Planner/2028.pdf"] = (base_b, '"b1"')
    poller2 = make_poller(tmp_path, fake, "Planner/2027.pdf,Planner/2028.pdf")
    result = poller2.poll_once()
    assert result is not None and result.initialized and result.days == []
    planners = poller2.state.data["planners"]
    assert planners["Planner/2027.pdf"]["webdav_etag"] == '"a1"'
    assert planners["Planner/2028.pdf"]["webdav_etag"] == '"b1"'
    assert poller2.poll_once() is None


def test_folder_discovery_and_deletion(variant_a, variant_b, tmp_path):
    base_a, idx_a = variant_a
    base_b, _idx_b = variant_b
    fake = FakeDavMulti()
    fake.files["Planners/2026.pdf"] = (base_a, '"a1"')
    fake.files["Planners/2027.PDF"] = (base_b, '"b1"')
    fake.files["Planners/notes.txt"] = (base_a, '"t1"')
    fake.files["Planners/sub/2028.pdf"] = (base_b, '"c1"')
    poller = make_poller(tmp_path, fake, "Planners/")
    result = poller.poll_once()
    assert result is not None and result.initialized
    assert set(poller.state.data["planners"]) == {"Planners/2026.pdf", "Planners/2027.PDF"}
    assert poller.poll_once() is None

    # Deleting a planner stops polling it; state/delivered stay.
    del fake.files["Planners/2027.PDF"]
    new_a = tmp_path / "na.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    fake.files["Planners/2026.pdf"] = (new_a, '"a2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2]
    assert "Planners/2027.PDF" in poller.state.data["planners"]

    # A newly dropped-in planner initializes on the next poll.
    fake.files["Planners/2028.pdf"] = (base_b, '"c1"')
    result = poller.poll_once()
    assert result is not None and result.initialized


def test_planner_dir_env(variant_a, tmp_path):
    base_a, _idx = variant_a
    fake = FakeDavMulti()
    fake.files["Planners/2027.pdf"] = (base_a, '"a1"')
    poller = make_poller(tmp_path, fake, "", planner_dir="Planners")
    assert poller.poll_once().initialized
    env = {
        "BPS_WEBDAV_URL": "https://example.invalid/dav",
        "BPS_WEBDAV_USER": "u",
        "BPS_WEBDAV_PASSWORD": "p",
        "BPS_PLANNER_DIR": "Planners",
    }
    assert Config.from_env(env).planner_folders == ["Planners"]


def test_parse_planner_routes():
    routes = parse_planner_routes(
        "customer.pdf:all:me@customer.example; Planner/2027.pdf:me@work.example"
    )
    assert routes["customer.pdf"] == ("all", "me@customer.example")
    assert routes["Planner/2027.pdf"] == ("work", "me@work.example")
    with pytest.raises(ValueError):
        parse_planner_routes("customer.pdf:all:not-an-address")
    with pytest.raises(ValueError):
        parse_planner_routes("customer.pdf:bogus:me@customer.example")


class FakeSmtp:
    def __init__(self, host, port, log):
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
        pass

    def send_message(self, msg):
        self.log.append(msg)


def test_all_route_override_emails_customer(variant_a, tmp_path):
    base_a, idx_a = variant_a
    fake = FakeDavMulti()
    fake.files["Planners/customer.pdf"] = (base_a, '"a1"')
    sent = []
    email = SmtpConfig(
        host="smtp.example",
        port=465,
        username="me@example.com",
        password="p",
        email_to="me@example.com",
        email_to_work="me@work.example",
    )
    poller = make_poller(
        tmp_path,
        fake,
        "Planners/",
        email=email,
        planner_routes="customer.pdf:all:me@customer.example",
        smtp_factory=lambda host, port: FakeSmtp(host, port, sent),
    )
    poller.poll_once()
    new_a = tmp_path / "na.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    fake.files["Planners/customer.pdf"] = (new_a, '"a2"')
    result = poller.poll_once()
    assert result.days[0].routes == ["work"]
    assert [msg["To"] for msg in sent] == ["me@customer.example"]

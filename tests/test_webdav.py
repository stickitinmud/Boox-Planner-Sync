from datetime import date
from pathlib import Path

from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config, Poller
from conftest import scribble

JAN3 = date(2027, 1, 3)


class FakeDav:
    """In-memory WebDAV stand-in."""

    def __init__(self, planner: Path):
        self.planner = planner
        self.current_etag = '"v1"'
        self.uploads: dict[str, bytes] = {}

    def etag(self, path):
        return self.current_etag

    def download(self, path, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.planner.read_bytes())

    def upload(self, src, path):
        self.uploads[path] = Path(src).read_bytes()


def make_poller(tmp_path, fake):
    config = Config(
        webdav_url="https://example.invalid/dav",
        username="u",
        password="p",
        planner_path="Planner/planner.pdf",
        stability_wait=0,
    )
    return Poller(
        config,
        State(tmp_path / "state" / "state.json"),
        tmp_path / "work",
        client=fake,
        sleep=lambda _: None,
    )


def test_poll_cycle_idempotent_and_uploads(variant_a, tmp_path):
    base, idx = variant_a
    fake = FakeDav(base)
    poller = make_poller(tmp_path, fake)

    # First poll initializes the baseline, uploads nothing.
    result = poller.poll_once()
    assert result is not None and result.initialized
    assert fake.uploads == {}

    # Same ETag: no-op.
    assert poller.poll_once() is None

    # BOOX syncs a new version with ink on Jan 3.
    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["day"][JAN3]])
    fake.planner = new
    fake.current_etag = '"v2"'
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN3]
    uploaded = sorted(fake.uploads)
    assert any(p.endswith("extracts/2027/01/2027-01-03.pdf") for p in uploaded)
    assert any(p.endswith("ics/2027-01-03.ics") for p in uploaded)

    # And again: idempotent.
    assert poller.poll_once() is None

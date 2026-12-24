"""Capture/replay fixtures: arm, next poll change saved, replay offline.

The Jan 3 comprehensive device test is the target use: write once,
capture, then rerun that exact change after every code change with
no device/WebDAV/delivery involved.
"""

import json
from datetime import date
from pathlib import Path

from boox_planner_sync.cli import main
from boox_planner_sync.fixture import (
    FixtureError,
    arm_capture,
    armed_capture,
    replay_fixture,
    write_fixture,
)
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config, Poller
from conftest import scribble

JAN3 = date(2027, 1, 3)


class FakeDav:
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


def test_arm_capture_next_change_then_replay_offline(variant_a, tmp_path):
    base, idx = variant_a
    fake = FakeDav(base)
    poller = make_poller(tmp_path, fake)
    assert poller.poll_once().initialized

    fixtures = tmp_path / "fixtures"
    arm_capture(poller.state, "jan3-comprehensive", fixtures)
    # Unchanged poll captures nothing and stays armed.
    assert poller.poll_once() is None
    assert armed_capture(poller.state) is not None
    assert not (fixtures / "jan3-comprehensive").exists()

    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["day"][JAN3]])
    fake.planner = new
    fake.current_etag = '"v2"'
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN3]

    fixture = fixtures / "jan3-comprehensive"
    assert (fixture / "planner.pdf").read_bytes() == new.read_bytes()
    assert (fixture / "baseline.pdf").read_bytes() == base.read_bytes()
    meta = json.loads((fixture / "meta.json").read_text())
    assert meta["planner_path"] == "Planner/planner.pdf"
    assert meta["etag"] == '"v2"'
    # One-shot: disarmed after capture, in memory and on disk.
    assert armed_capture(poller.state) is None
    assert armed_capture(State(tmp_path / "state" / "state.json")) is None
    # State-before predates the Jan 3 emit.
    before = json.loads((fixture / "state-before.json").read_text())
    assert "2027-01-03" not in (before.get("days") or {})
    assert "capture_next_fixture" not in before

    # Replay twice offline: same semantic summary, Jan 3 emitted,
    # fixture itself untouched (state copy lives in the out dir).
    before_bytes = (fixture / "state-before.json").read_bytes()
    summary1, mismatches1 = replay_fixture(fixture, tmp_path / "replay1", record=True)
    assert mismatches1 == []
    assert [d["date"] for d in summary1["days"]] == ["2027-01-03"]
    assert any(o.endswith("ics/2027-01-03.ics") for o in summary1["outputs"])
    summary2, mismatches2 = replay_fixture(fixture, tmp_path / "replay2")
    assert mismatches2 == []
    assert summary2 == summary1
    assert (fixture / "state-before.json").read_bytes() == before_bytes

    # Tampered expectation is reported, not silently passed.
    expected = json.loads((fixture / "expected.json").read_text())
    expected["days"] = []
    (fixture / "expected.json").write_text(json.dumps(expected))
    _, mismatches3 = replay_fixture(fixture, tmp_path / "replay3")
    assert mismatches3 and "days" in mismatches3[0]


def test_capture_from_local_files_and_cli(variant_a, tmp_path, capsys):
    base, idx = variant_a
    state_path = tmp_path / "state" / "state.json"
    # Baseline state via a first process-equivalent poll is covered
    # above; here baseline.pdf alone must drive the replay diff.
    new = tmp_path / "new.pdf"
    scribble(base, new, [idx["day"][JAN3]])
    fixtures = tmp_path / "fixtures"
    rc = main([
        "fixture", "capture", str(new),
        "--name", "jan3-local", "--dir", str(fixtures),
        "--baseline", str(base), "--state", str(state_path),
    ])
    assert rc == 0
    assert "fixture captured" in capsys.readouterr().out
    rc = main([
        "fixture", "replay", str(fixtures / "jan3-local"),
        "--out", str(tmp_path / "out"), "--record",
    ])
    out = capsys.readouterr().out
    assert rc == 0 and "2027-01-03" in out and "expected recorded" in out
    rc = main([
        "fixture", "replay", str(fixtures / "jan3-local"),
        "--out", str(tmp_path / "out2"),
    ])
    assert rc == 0 and "matches expected" in capsys.readouterr().out


def test_cli_arm_status_disarm(tmp_path, capsys):
    state_path = tmp_path / "state" / "state.json"
    assert main(["fixture", "arm", "--name", "next-test",
                 "--dir", str(tmp_path / "fixtures"),
                 "--state", str(state_path)]) == 0
    assert "armed" in capsys.readouterr().out
    assert main(["fixture", "status", "--state", str(state_path)]) == 0
    assert "next-test" in capsys.readouterr().out
    assert main(["fixture", "disarm", "--state", str(state_path)]) == 0
    capsys.readouterr()
    assert main(["fixture", "status", "--state", str(state_path)]) == 0
    assert "no fixture capture armed" in capsys.readouterr().out


def test_write_fixture_refuses_clobber_and_bad_replay(variant_a, tmp_path):
    base, _ = variant_a
    dest = tmp_path / "fixtures" / "x"
    write_fixture(dest, base, state_before={}, planner_name="planner.pdf")
    try:
        write_fixture(dest, base, state_before={}, planner_name="planner.pdf")
        raise AssertionError("expected FixtureError")
    except FixtureError:
        pass
    try:
        replay_fixture(tmp_path / "nope", tmp_path / "out")
        raise AssertionError("expected FixtureError")
    except FixtureError:
        pass

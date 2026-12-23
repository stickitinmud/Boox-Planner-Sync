"""Flood guard: registration/swap never emails historical ink.

Backfill is explicit opt-in only; a per-poll cap aborts (queued,
baseline/ETag unadvanced) instead of flooding; the same date/UID is
delivered once per poll however many planner variants carry it.
"""

from datetime import date

import pytest

from boox_planner_sync.email_delivery import (
    SmtpConfig,
    deliver_days,
    retry_pending_deliveries,
)
from boox_planner_sync.pipeline import DayResult, FloodGuardError, process
from boox_planner_sync.state import State
from boox_planner_sync.webdav import Config, Poller
from conftest import DATES, scribble
from test_multi_planner import FakeDavMulti, make_poller

JAN2, JAN3 = DATES[1], DATES[2]


def test_first_registration_suppresses_historical_ink(variant_a, tmp_path):
    base, idx = variant_a
    inked = tmp_path / "inked.pdf"
    scribble(base, tmp_path / "inked.pdf", [idx["day"][d] for d in DATES])
    result = process(inked, tmp_path / "out", State(tmp_path / "s.json"), ocr_enabled=False)
    assert result.initialized and result.baseline_adopted
    assert result.days == [] and result.pages == [] and result.changed == []


def test_swap_suppresses_historical_ink_then_diffs_new_ink(variant_a, variant_b, tmp_path):
    base_a, _ = variant_a
    base_b, idx_b = variant_b
    out, state_path = tmp_path / "out", tmp_path / "s.json"
    assert process(base_a, out, State(state_path), ocr_enabled=False).initialized

    inked_b = tmp_path / "b-ink.pdf"
    scribble(base_b, inked_b, [idx_b["day"][d] for d in DATES])
    result = process(inked_b, out, State(state_path), ocr_enabled=False)
    assert result.swapped and result.initialized and result.baseline_adopted
    assert result.days == [] and result.pages == []
    assert result.suppressed_historical_days == len(DATES)
    assert result.suppressed_historical_pages == len(DATES)

    # Adopted as baseline: same file is a no-op, new ink emits one day.
    assert process(inked_b, out, State(state_path), ocr_enabled=False).days == []
    more = tmp_path / "b-more.pdf"
    scribble(inked_b, more, [idx_b["notes"][JAN2]], strokes=3)
    result = process(more, out, State(state_path), ocr_enabled=False)
    assert [d.date for d in result.days] == [JAN2]


def test_cap_aborts_and_queues_without_advancing_baseline(variant_a, tmp_path):
    base, idx = variant_a
    out, state_path = tmp_path / "out", tmp_path / "s.json"
    assert process(base, out, State(state_path), ocr_enabled=False).initialized
    inked = tmp_path / "inked.pdf"
    scribble(base, tmp_path / "inked.pdf", [idx["day"][d] for d in DATES[:4]])

    with pytest.raises(FloodGuardError, match="flood guard: 4 day"):
        process(inked, out, State(state_path), ocr_enabled=False, max_days_per_run=2)
    # Baseline unadvanced: retrying hits the same guard (queued).
    with pytest.raises(FloodGuardError):
        process(inked, out, State(state_path), ocr_enabled=False, max_days_per_run=2)
    # Explicitly raising the cap releases exactly those days.
    result = process(inked, out, State(state_path), ocr_enabled=False, max_days_per_run=4)
    assert [d.date for d in result.days] == DATES[:4]


def test_backfill_opt_in_still_capped(variant_a, variant_b, tmp_path):
    base_a, _ = variant_a
    base_b, idx_b = variant_b
    out, state_path = tmp_path / "out", tmp_path / "s.json"
    assert process(base_a, out, State(state_path), ocr_enabled=False).initialized
    inked_b = tmp_path / "b-ink.pdf"
    scribble(base_b, inked_b, [idx_b["day"][d] for d in DATES[:3]])
    with pytest.raises(FloodGuardError):
        process(
            inked_b,
            out,
            State(state_path),
            ocr_enabled=False,
            allow_backfill=True,
            max_days_per_run=2,
        )
    result = process(
        inked_b,
        out,
        State(state_path),
        ocr_enabled=False,
        allow_backfill=True,
        max_days_per_run=3,
    )
    assert [d.date for d in result.days] == DATES[:3]


class _FakeSmtp:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def ehlo(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        self.log.append(msg)


def _smtp_config():
    return SmtpConfig(
        host="smtp.example.com",
        username="me@example.com",
        email_to="me@example.com",
    )


def _day(d, sequence=0):
    return DayResult(
        date=d,
        pages=[],
        kinds=["day"],
        extract_path=None,
        ics_path=None,
        sequence=sequence,
        event_uids=[f"planner-{d.isoformat()}@boox-planner-sync"],
    )


def test_email_same_date_uid_once_per_run():
    sent = []
    days = [_day(JAN2), _day(JAN2, sequence=1), _day(JAN3)]
    n = deliver_days(_smtp_config(), days, smtp_factory=lambda h, p: _FakeSmtp(sent))
    assert n == 2 and len(sent) == 2
    assert sent[0]["X-Planner-UID"] == "planner-2027-01-02@boox-planner-sync"
    assert "[boox-planner-sync]" in sent[0]["Subject"]


def test_pending_queue_collapses_flooded_duplicates(tmp_path):
    state = State(tmp_path / "s.json")
    state.data["pending_deliveries"] = [
        {
            "date": "2027-01-02",
            "kinds": ["day"],
            "sequence": seq,
            "route": "personal",
            "routes": ["personal"],
            "attempts": 1,
        }
        for seq in range(5)
    ]
    sent = []
    n = retry_pending_deliveries(_smtp_config(), state, smtp_factory=lambda h, p: _FakeSmtp(sent))
    assert n == 1 and len(sent) == 1
    assert state.data["pending_deliveries"] == []


def test_poller_duplicate_planners_deliver_once(variant_a, tmp_path):
    base, idx = variant_a
    fake = FakeDavMulti()
    fake.files["Planner/one.pdf"] = (base, '"1"')
    fake.files["Planner/two.pdf"] = (base, '"1"')
    sent = []
    poller = make_poller(
        tmp_path,
        fake,
        "Planner/one.pdf,Planner/two.pdf",
        email=_smtp_config(),
        smtp_factory=lambda h, p: _FakeSmtp(sent),
    )
    assert poller.poll_once().initialized
    inked = tmp_path / "inked.pdf"
    scribble(base, inked, [idx["day"][JAN2]])
    fake.files["Planner/one.pdf"] = (inked, '"2"')
    fake.files["Planner/two.pdf"] = (inked, '"2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2]
    assert len(sent) == 1  # same date/UID/route once per poll


def test_poller_cap_defers_second_planner(variant_a, variant_b, tmp_path):
    base_a, idx_a = variant_a
    base_b, idx_b = variant_b
    fake = FakeDavMulti()
    fake.files["Planner/2026.pdf"] = (base_a, '"a1"')
    fake.files["Planner/2027.pdf"] = (base_b, '"b1"')
    poller = make_poller(tmp_path, fake, "Planner/2026.pdf,Planner/2027.pdf", max_days_per_poll=1)
    assert poller.poll_once().initialized
    na, nb = tmp_path / "na.pdf", tmp_path / "nb.pdf"
    scribble(base_a, na, [idx_a["day"][JAN2]])
    scribble(base_b, nb, [idx_b["day"][JAN3]])
    fake.files["Planner/2026.pdf"] = (na, '"a2"')
    fake.files["Planner/2027.pdf"] = (nb, '"b2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2]
    # Deferred planner kept its ETag: next poll emits it.
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN3]


def test_poller_flood_abort_keeps_etag(variant_a, tmp_path):
    base, idx = variant_a
    fake = FakeDavMulti()
    fake.files["Planner/2027.pdf"] = (base, '"1"')
    poller = make_poller(tmp_path, fake, "Planner/2027.pdf", max_days_per_poll=2)
    assert poller.poll_once().initialized
    inked = tmp_path / "inked.pdf"
    scribble(base, inked, [idx["day"][d] for d in DATES[:4]])
    fake.files["Planner/2027.pdf"] = (inked, '"2"')
    with pytest.raises(FloodGuardError):
        poller.poll_once()
    assert poller.state.data["webdav_etag"] == '"1"'  # queued, not advanced


def test_env_flood_config():
    env = {
        "BPS_WEBDAV_URL": "https://example.invalid/dav",
        "BPS_WEBDAV_USER": "u",
        "BPS_WEBDAV_PASSWORD": "p",
        "BPS_PLANNER_PATH": "Planner/2027.pdf",
    }
    cfg = Config.from_env(env)
    assert cfg.max_days_per_poll == 10 and cfg.allow_backfill is False
    cfg = Config.from_env({**env, "BPS_MAX_DAYS_PER_POLL": "25", "BPS_ALLOW_BACKFILL": "on"})
    assert cfg.max_days_per_poll == 25 and cfg.allow_backfill is True
    with pytest.raises(SystemExit, match="BPS_ALLOW_BACKFILL"):
        Config.from_env({**env, "BPS_ALLOW_BACKFILL": "maybe"})
    with pytest.raises(SystemExit, match="BPS_MAX_DAYS_PER_POLL"):
        Config.from_env({**env, "BPS_MAX_DAYS_PER_POLL": "0"})


def test_poller_registration_with_ink_sends_no_email(variant_a, tmp_path):
    base, idx = variant_a
    inked = tmp_path / "inked.pdf"
    scribble(base, inked, [idx["day"][d] for d in DATES])
    fake = FakeDavMulti()
    fake.files["Planner/2027.pdf"] = (inked, '"1"')
    sent = []
    poller = make_poller(
        tmp_path,
        fake,
        "Planner/2027.pdf",
        email=_smtp_config(),
        smtp_factory=lambda h, p: _FakeSmtp(sent),
    )
    result = poller.poll_once()
    assert result.initialized and result.days == []
    assert sent == [] and fake.uploads == {}
    assert isinstance(poller, Poller) and date(2027, 1, 2) == JAN2


def test_second_pass_99_emails_66_dates_33_duplicates():
    """Regression: 66 dates, 33 of them delivered a second time in
    the same run (99 emails) must collapse to 66."""
    from datetime import timedelta

    start = date(2027, 3, 31)
    days = [_day(start + timedelta(days=i)) for i in range(66)]
    days += [_day(start + timedelta(days=i), sequence=1) for i in range(33)]
    assert len(days) == 99
    sent = []
    n = deliver_days(_smtp_config(), days, smtp_factory=lambda h, p: _FakeSmtp(sent))
    assert n == 66 and len(sent) == 66
    uids = [msg["X-Planner-UID"] for msg in sent]
    assert len(set(uids)) == 66

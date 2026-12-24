"""Outbox ledger: clear delivered server extracts, keep failed/notes."""

from pathlib import Path
from types import SimpleNamespace

from boox_planner_sync.outbox import (
    OutboxConfig,
    add_entry,
    clearable_entries,
    mark_delivered,
    reconcile,
    remove_entry,
    required_adapters,
)

ALL = {"email": True, "email_work": True, "google": True, "graph": True}
DAY = "2027-01-03"


def day_entry(state, routes=("personal",), required=("email:personal", "google"), **kw):
    return add_entry(
        state,
        DAY,
        files=[f"extracts/2027/01/{DAY}.pdf", f"ics/{DAY}.ics"],
        local_files=[Path(f"out/extracts/2027/01/{DAY}.pdf")],
        routes=list(routes),
        required=list(required),
        **kw,
    )


# -- config --------------------------------------------------------------


def test_clear_defaults_on():
    assert OutboxConfig().clear is True
    assert OutboxConfig.from_env({}).clear is True
    for value in ("on", "true", "yes", "1", " ON "):
        assert OutboxConfig.from_env({"BPS_OUTBOX_CLEAR": value}).clear is True


def test_clear_off_values():
    for value in ("off", "false", "no", "0", "none", "disabled"):
        assert OutboxConfig.from_env({"BPS_OUTBOX_CLEAR": value}).clear is False


def test_clear_unknown_value_fails_safe_off(capsys):
    assert OutboxConfig.from_env({"BPS_OUTBOX_CLEAR": "maybe"}).clear is False
    assert "BPS_OUTBOX_CLEAR" in capsys.readouterr().err


# -- required adapters ---------------------------------------------------


def test_required_adapters_by_route():
    assert required_adapters(["personal"], ALL) == ["email:personal", "google"]
    assert required_adapters(["work"], ALL) == ["email:work", "graph"]
    assert required_adapters(["personal", "work"], ALL) == [
        "email:personal",
        "google",
        "email:work",
        "graph",
    ]
    assert required_adapters("both", ALL) == required_adapters(["work", "personal"], ALL)
    assert required_adapters(["none"], ALL) == []
    assert required_adapters([], ALL) == []


def test_required_adapters_only_when_configured():
    assert required_adapters(["personal", "work"], {}) == []
    assert required_adapters(["personal"], {"google": True}) == ["google"]
    # Personal email configured does not imply a work recipient exists.
    assert required_adapters(["work"], {"email": True}) == []
    assert required_adapters(["work"], {"email_work": True}) == ["email:work"]
    assert required_adapters(["personal"], {"email:personal": True}) == ["email:personal"]
    # Config objects: truthy but disabled does not count.
    configured = {"email": SimpleNamespace(enabled=False), "google": object()}
    assert required_adapters(["personal"], configured) == ["google"]


# -- add / mark / clearable / remove -------------------------------------


def test_entry_clearable_only_when_all_required_delivered():
    state = {}
    entry = day_entry(state)
    assert entry["local_files"] == [f"out/extracts/2027/01/{DAY}.pdf"]
    assert entry["delivered"] == {"email:personal": False, "google": False}
    assert clearable_entries(state) == []

    assert mark_delivered(state, DAY, "email:personal") is True
    assert clearable_entries(state) == []  # google still outstanding

    assert mark_delivered(state, DAY, "google") is True
    assert [e["key"] for e in clearable_entries(state)] == [DAY]

    assert remove_entry(state, DAY) is True
    assert clearable_entries(state) == []
    assert remove_entry(state, DAY) is False


def test_no_required_adapters_never_clearable():
    # Nothing configured to deliver it: server copy may be the only copy.
    state = {}
    day_entry(state, required=[])
    assert clearable_entries(state) == []


def test_notes_keep_server_never_clearable():
    state = {}
    day_entry(state, keep_server=True)
    mark_delivered(state, DAY, "email:personal")
    mark_delivered(state, DAY, "google")
    assert clearable_entries(state) == []


def test_keep_server_is_sticky_across_readd():
    state = {}
    day_entry(state, keep_server=True)
    day_entry(state)  # re-emitted without the flag
    mark_delivered(state, DAY, "email")
    mark_delivered(state, DAY, "google")
    assert state["outbox"][DAY]["keep_server"] is True
    assert clearable_entries(state) == []


def test_readd_merges_files_and_preserves_delivered():
    state = {}
    day_entry(state, required=["email:personal"])
    mark_delivered(state, DAY, "email:personal")
    entry = add_entry(
        state,
        DAY,
        files=[f"extracts/2027/01/{DAY}.pdf", f"extracts/2027/01/{DAY}-0900.pdf"],
        local_files=[],
        routes=["personal", "work"],
        required=["email:personal", "email:work"],
    )
    assert entry["files"] == [
        f"extracts/2027/01/{DAY}.pdf",
        f"ics/{DAY}.ics",
        f"extracts/2027/01/{DAY}-0900.pdf",
    ]
    # Already-delivered adapter stays delivered; the new one does not.
    assert entry["delivered"] == {"email:personal": True, "email:work": False}
    assert clearable_entries(state) == []


def test_mark_delivered_unknown_key_and_bare_email():
    state = {}
    assert mark_delivered(state, DAY, "google") is False
    day_entry(state, routes=["work"], required=["email:work", "graph"])
    assert mark_delivered(state, DAY, "email") is True  # only email adapter
    assert state["outbox"][DAY]["delivered"]["email:work"] is True

    state = {}
    day_entry(
        state,
        routes=["personal", "work"],
        required=["email:personal", "email:work"],
    )
    # Bare "email" is the personal send only; work stays outstanding.
    assert mark_delivered(state, DAY, "email") is True
    assert state["outbox"][DAY]["delivered"] == {
        "email:personal": True,
        "email:work": False,
    }
    assert clearable_entries(state) == []


def test_clearable_respects_disabled_config():
    state = {}
    day_entry(state, required=["google"])
    mark_delivered(state, DAY, "google")
    assert clearable_entries(state, OutboxConfig(clear=False)) == []
    assert len(clearable_entries(state, OutboxConfig(clear=True))) == 1


def test_state_object_with_data_dict():
    state = SimpleNamespace(data={})
    day_entry(state, required=["google"])
    mark_delivered(state, DAY, "google")
    assert [e["key"] for e in clearable_entries(state)] == [DAY]
    assert remove_entry(state, DAY) is True
    assert state.data["outbox"] == {}


def test_clearable_sorted_by_key():
    state = {}
    for key in ("2027-01-05", "2027-01-03", "2027-01-04"):
        add_entry(state, key, files=[f"{key}.pdf"], required=["google"])
        mark_delivered(state, key, "google")
    assert [e["key"] for e in clearable_entries(state)] == [
        "2027-01-03",
        "2027-01-04",
        "2027-01-05",
    ]


# -- reconcile ------------------------------------------------------------


def test_reconcile_empty_queues_mark_delivered():
    state = {}
    day_entry(
        state,
        routes=["personal", "work"],
        required=["email:personal", "google", "email:work", "graph"],
    )
    changed = reconcile(state, pending_email=[], pending_google=[], pending_graph=[])
    assert changed == 4
    assert [e["key"] for e in clearable_entries(state)] == [DAY]
    # Idempotent.
    assert reconcile(state, [], [], []) == 0


def test_reconcile_pending_records_block_only_their_adapter():
    state = {}
    day_entry(
        state,
        routes=["personal", "work"],
        required=["email:personal", "google", "email:work", "graph"],
    )
    reconcile(
        state,
        pending_email=[{"date": DAY, "route": "work", "attempts": 1}],
        pending_google=[{"date": DAY, "ics": [], "tasks": []}],
        pending_graph=[],
    )
    assert state["outbox"][DAY]["delivered"] == {
        "email:personal": True,
        "google": False,
        "email:work": False,
        "graph": True,
    }
    assert clearable_entries(state) == []

    # Retries succeed: queues drain, entry becomes clearable.
    reconcile(state, pending_email=[], pending_google=[], pending_graph=[])
    assert [e["key"] for e in clearable_entries(state)] == [DAY]


def test_reconcile_other_days_and_key_records():
    state = {}
    day_entry(state)
    add_entry(state, "page-7", files=["extracts/pages/x.pdf"], required=["google"])
    reconcile(
        state,
        pending_email=[{"date": "2027-01-04", "route": "personal"}],
        pending_google=[{"date": None, "key": "page-7", "ics": []}],
    )
    assert state["outbox"][DAY]["delivered"] == {
        "email:personal": True,
        "google": True,
    }
    assert state["outbox"]["page-7"]["delivered"] == {"google": False}
    assert [e["key"] for e in clearable_entries(state)] == [DAY]


def test_reconcile_none_queue_leaves_flags_untouched():
    state = {}
    day_entry(state)
    # Only the email queue is known; google must not be assumed delivered.
    reconcile(state, pending_email=[])
    assert state["outbox"][DAY]["delivered"] == {
        "email:personal": True,
        "google": False,
    }
    assert reconcile(state) == 0


def test_reconcile_reappearing_pending_unmarks():
    state = {}
    day_entry(state)
    reconcile(state, pending_email=[], pending_google=[])
    assert len(clearable_entries(state)) == 1
    # A later failure queues the day again: no longer clearable.
    changed = reconcile(
        state, pending_email=[{"date": DAY, "route": "personal"}], pending_google=[]
    )
    assert changed == 1
    assert clearable_entries(state) == []


def test_reconcile_notes_entry_stays_unclearable():
    state = {}
    day_entry(state, keep_server=True)
    reconcile(state, pending_email=[], pending_google=[], pending_graph=[])
    assert all(state["outbox"][DAY]["delivered"].values())
    assert clearable_entries(state) == []


def test_poller_clears_delivered_keeps_failed_and_notes(tmp_path):
    from boox_planner_sync.outbox import add_entry, mark_delivered
    from boox_planner_sync.state import State
    from boox_planner_sync.webdav import Config, Poller

    class FakeDav:
        deleted = []

        def delete(self, path):
            self.deleted.append(path)

    state = State(tmp_path / "state.json")
    add_entry(
        state, "2027-01-10", files=["ics/2027-01-10.ics"], routes=["personal"], required=["google"]
    )
    mark_delivered(state, "2027-01-10", "google")
    add_entry(
        state, "2027-01-11", files=["ics/2027-01-11.ics"], routes=["personal"], required=["google"]
    )
    add_entry(
        state,
        "page-5",
        files=["extracts/pages/note-5.pdf"],
        routes=["personal"],
        required=["google"],
        keep_server=True,
    )
    mark_delivered(state, "page-5", "google")
    config = Config(
        webdav_url="https://example.invalid/dav",
        username="u",
        password="p",
        planner_path="Planner/2027.pdf",
        output_path="Planner/Extracts",
    )
    poller = Poller(config, state, tmp_path, client=FakeDav(), sleep=lambda s: None)
    assert poller._clear_outbox() == 1
    assert FakeDav.deleted == ["Planner/Extracts/ics/2027-01-10.ics"]
    # Delivered keep-server entry retires from the ledger (its
    # file above was NOT deleted); only the undelivered entry
    # remains, so the GUI count means pending, not stuck-at-N.
    assert set(state.data["outbox"]) == {"2027-01-11"}

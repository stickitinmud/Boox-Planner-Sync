"""Per-planner Extracts/<stem>/ organization (multi/folder mode)."""

from datetime import date

import pymupdf

from boox_planner_sync.outbox import add_entry, clearable_entries, reconcile
from boox_planner_sync.retention import RetentionConfig, prune_local, prune_webdav
from boox_planner_sync.webdav import output_prefixes, planner_stem
from conftest import scribble
from test_multi_planner import FakeDavMulti, make_poller

JAN2 = date(2027, 1, 2)
JAN3 = date(2027, 1, 3)


def test_stem_and_prefix_collision():
    assert planner_stem("Planners/rm2.lined.default.ampm.2027.pdf") == (
        "rm2.lined.default.ampm.2027"
    )
    assert planner_stem("Planners/my planner (v2).PDF") == "my-planner-v2"
    prefixes = output_prefixes(["A/2027.pdf", "B/2027.pdf", "A/2026.pdf"])
    assert prefixes["A/2026.pdf"] == "2026"
    assert prefixes["A/2027.pdf"].startswith("2027-")
    assert prefixes["B/2027.pdf"].startswith("2027-")
    assert prefixes["A/2027.pdf"] != prefixes["B/2027.pdf"]
    # Stable when the other planner disappears.
    assert output_prefixes(["A/2027.pdf", "B/2027.pdf"])["A/2027.pdf"] == prefixes["A/2027.pdf"]


def test_folder_mode_uploads_under_stem(variant_a, variant_b, tmp_path):
    base_a, idx_a = variant_a
    base_b, idx_b = variant_b
    fake = FakeDavMulti()
    fake.files["Planners/alpha.pdf"] = (base_a, '"a1"')
    fake.files["Planners/beta.pdf"] = (base_b, '"b1"')
    poller = make_poller(tmp_path, fake, "Planners/", output_path="Planners/Extracts")
    assert poller.poll_once().initialized

    # Same date inked in both planners: separate trees, no overwrite.
    new_a, new_b = tmp_path / "na.pdf", tmp_path / "nb.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    scribble(base_b, new_b, [idx_b["day"][JAN2]])
    fake.files["Planners/alpha.pdf"] = (new_a, '"a2"')
    fake.files["Planners/beta.pdf"] = (new_b, '"b2"')
    result = poller.poll_once()
    # Merged reporting dedupes by date (later planner wins); both
    # planners still uploaded/delivered inside their own poll.
    assert [d.date for d in result.days] == [JAN2]
    for stem in ("alpha", "beta"):
        assert f"Planners/Extracts/{stem}/extracts/2027/01/2027-01-02.pdf" in fake.uploads
        assert f"Planners/Extracts/{stem}/ics/2027-01-02.ics" in fake.uploads
    # Same deterministic UID in both (delivery semantics unchanged).
    uids = {
        line
        for stem in ("alpha", "beta")
        for line in fake.uploads[f"Planners/Extracts/{stem}/ics/2027-01-02.ics"]
        .decode()
        .splitlines()
        if line.startswith("UID:")
    }
    assert uids == {"UID:planner-2027-01-02@boox-planner-sync"}
    # Outbox entries are per planner, files carry the stem.
    outbox = poller.state.data["outbox"]
    assert set(outbox) == {"alpha:2027-01-02", "beta:2027-01-02"}
    assert all(
        f.startswith(f"{key.split(':')[0]}/") for key, e in outbox.items() for f in e["files"]
    )
    # Local manifest per planner.
    assert (tmp_path / "work" / "out" / "alpha" / "manifest.json").exists()
    assert (tmp_path / "work" / "out" / "beta" / "manifest.json").exists()


def test_single_planner_flat_layout_unchanged(variant_a, tmp_path):
    base_a, idx_a = variant_a
    fake = FakeDavMulti()
    fake.files["Planner/2027.pdf"] = (base_a, '"a1"')
    poller = make_poller(tmp_path, fake, "Planner/2027.pdf", output_path="Planner/Extracts")
    assert poller.poll_once().initialized
    assert poller.state.data["webdav_etag"] == '"a1"'  # top-level state
    new_a = tmp_path / "na.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN3]])
    fake.files["Planner/2027.pdf"] = (new_a, '"a2"')
    result = poller.poll_once()
    assert result.days[0].output_prefix == ""
    assert "Planner/Extracts/extracts/2027/01/2027-01-03.pdf" in fake.uploads
    assert "Planner/Extracts/ics/2027-01-03.ics" in fake.uploads
    assert set(poller.state.data["outbox"]) == {"2027-01-03"}


def test_folder_ignores_extracts_subtree_and_nonplanner(variant_a, tmp_path):
    base_a, idx_a = variant_a
    memo = tmp_path / "memo.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), "just a memo, no day pages")
    doc.save(memo)
    doc.close()
    fake = FakeDavMulti()
    fake.files["Planners/2027.pdf"] = (base_a, '"a1"')
    fake.files["Planners/memo.pdf"] = (memo, '"m1"')
    fake.files["Planners/Extracts/2027/extracts/2027/01/2027-01-02.pdf"] = (base_a, '"x1"')
    poller = make_poller(tmp_path, fake, "Planners/", output_path="Planners/Extracts")
    result = poller.poll_once()  # memo ignored, no error, planner initializes
    assert result is not None and result.initialized
    planners = poller.state.data["planners"]
    assert planners["Planners/memo.pdf"]["ignored_etag"] == '"m1"'
    assert not any("Extracts/2027/extracts" in p for p in planners)
    assert poller.poll_once() is None  # memo not re-downloaded/re-errored

    new_a = tmp_path / "na.pdf"
    scribble(base_a, new_a, [idx_a["day"][JAN2]])
    fake.files["Planners/2027.pdf"] = (new_a, '"a2"')
    result = poller.poll_once()
    assert [d.date for d in result.days] == [JAN2]
    assert "Planners/Extracts/2027/ics/2027-01-02.ics" in fake.uploads


def test_outbox_reconcile_prefixed_key_waits_for_pending():
    state = {"outbox": {}}
    add_entry(
        state,
        "alpha:2027-01-02",
        files=["alpha/ics/2027-01-02.ics"],
        routes=["personal"],
        required=["email:personal"],
    )
    # Pending email for the bare date: entry must not clear.
    reconcile(state, pending_email=[{"date": "2027-01-02", "route": "personal"}])
    assert clearable_entries(state) == []
    reconcile(state, pending_email=[])
    assert [e["key"] for e in clearable_entries(state)] == ["alpha:2027-01-02"]


def test_retention_prunes_per_planner_trees(tmp_path):
    old = tmp_path / "alpha" / "extracts" / "2020" / "01" / "2020-01-02.pdf"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x")
    keep = tmp_path / "alpha" / "manifest.json"
    keep.write_text("{}")
    removed = prune_local(tmp_path, RetentionConfig(days=30), today=date(2027, 1, 2))
    assert removed == ["alpha/extracts/2020/01/2020-01-02.pdf"]
    assert keep.exists()

    class FakeClient:
        def __init__(self):
            self.deleted = []

        def list_recursive(self, path):
            return [
                {"href": "/dav/Planner/Extracts/beta/ics/2020-01-02.ics", "is_dir": False},
                {"href": "/dav/Planner/Extracts/beta/manifest.json", "is_dir": False},
            ]

        def delete(self, path):
            self.deleted.append(path)

    client = FakeClient()
    removed = prune_webdav(client, "Planner/Extracts", RetentionConfig(days=30), today=JAN2)
    assert removed == ["beta/ics/2020-01-02.ics"]
    assert client.deleted == ["Planner/Extracts/beta/ics/2020-01-02.ics"]

"""Blank touched/erased pages, Feb 23 add+delete netting, provenance dedupe.

Zero ink + no prior emitted entry = no new entry. Revision/cancel
handling (skipped_erasure) only when a prior entry exists.
"""

from datetime import date

import pymupdf

from boox_planner_sync.email_delivery import SmtpConfig, build_message
from boox_planner_sync.pipeline import DayResult, process
from boox_planner_sync.state import State
from conftest import erase, scribble

JAN2 = date(2027, 1, 2)
FEB23 = date(2027, 2, 23)


def _empty_ink(src, dst, page_numbers):
    """Touch pages with an empty Ink carrier: changed, zero ink."""
    doc = pymupdf.open(src)
    for num in page_numbers:
        doc[num].add_ink_annot([[]])
    doc.save(dst)
    doc.close()


def test_blank_touched_day_no_new_entry(variant_a, tmp_path):
    base, idx = variant_a
    new = tmp_path / "new.pdf"
    _empty_ink(base, new, [idx["day"][JAN2]])
    result = process(
        new, tmp_path / "out", State(tmp_path / "state.json"), baseline_pdf=base
    )
    assert result.changed == [idx["day"][JAN2]]
    assert result.days == []
    assert not list((tmp_path / "out").rglob("*.ics"))
    assert not list((tmp_path / "out").rglob("2027-01-02.pdf"))


def test_erasing_adopted_baseline_ink_no_entry(variant_a, tmp_path):
    # Ink present at first registration is adopted, never emitted;
    # erasing it later must not invent a revision/cancel/conflict.
    base, idx = variant_a
    inked = tmp_path / "inked.pdf"
    scribble(base, inked, [idx["day"][JAN2]])
    state_path = tmp_path / "state.json"
    r1 = process(inked, tmp_path / "out", State(state_path))
    assert r1.initialized and r1.days == []

    erased = tmp_path / "erased.pdf"
    erase(inked, erased, [idx["day"][JAN2]])
    r2 = process(erased, tmp_path / "out", State(state_path))
    assert r2.days == []


def test_erasing_prior_entry_is_revision_path_only(variant_a, tmp_path):
    base, idx = variant_a
    state_path = tmp_path / "state.json"
    inked = tmp_path / "inked.pdf"
    scribble(base, inked, [idx["day"][JAN2]])
    r1 = process(inked, tmp_path / "out", State(state_path), baseline_pdf=base)
    assert r1.days[0].sequence == 0

    erased = tmp_path / "erased.pdf"
    erase(inked, erased, [idx["day"][JAN2]])
    r2 = process(erased, tmp_path / "out", State(state_path))
    assert len(r2.days) == 1
    assert r2.days[0].skipped_erasure is True
    assert r2.days[0].sequence == 0  # no new revision emitted
    assert r2.days[0].extract_path is None


def _feb23_planner(path):
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=595)
    page.insert_text((40, 60), FEB23.strftime("%A %-d %B %Y"), fontsize=14)
    page.insert_text((40, 84), "10:00", fontsize=14)
    notes = doc.new_page(width=420, height=595)
    notes.insert_text((40, 60), "Notes", fontsize=14)
    reflect = doc.new_page(width=420, height=595)
    reflect.insert_text((40, 60), "Reflect", fontsize=14)
    for target, y in ((1, 300), (2, 340)):
        doc[0].insert_link(
            {
                "kind": pymupdf.LINK_GOTO,
                "from": pymupdf.Rect(40, y, 160, y + 20),
                "page": target,
                "to": pymupdf.Point(0, 0),
            }
        )
    doc.save(path)
    doc.close()


def test_feb23_add_then_delete_nets_to_no_change(tmp_path):
    # Ink added and deleted again before the poll: signatures net
    # back to baseline, so no entry, no extract, no ICS.
    base = tmp_path / "feb23.pdf"
    _feb23_planner(base)
    inked = tmp_path / "feb23-inked.pdf"
    scribble(base, inked, [0])
    netted = tmp_path / "feb23-netted.pdf"
    erase(inked, netted, [0])

    result = process(
        netted, tmp_path / "out", State(tmp_path / "state.json"), baseline_pdf=base
    )
    assert result.changed == []
    assert result.days == []
    assert result.pages == []
    assert not list((tmp_path / "out").rglob("*.ics"))


def test_email_provenance_line_not_duplicated(tmp_path):
    extract = tmp_path / "2027-01-02.pdf"
    extract.write_bytes(b"%PDF-1.4 fake")
    day_prov = {
        "date": "2027-01-02",
        "source": "printed-date",
        "undated": False,
        "page": 72,
        "kind": "day",
    }
    notes_prov = {**day_prov, "source": "link-target", "page": 802, "kind": "notes"}
    day = DayResult(
        date=JAN2,
        pages=[71, 801],
        kinds=["day", "notes"],
        extract_path=extract,
        ics_path=tmp_path / "2027-01-02.ics",
        sequence=0,
        provenance=dict(day_prov),
        page_provenance=[dict(day_prov), dict(notes_prov)],
    )
    config = SmtpConfig(
        host="smtp.example.com",
        username="planner@example.com",
        password="placeholder",
        email_from="planner@example.com",
        email_to="me@example.com",
    )
    body = build_message(config, day).get_body(("plain",)).get_content()
    lines = [line for line in body.splitlines() if line.startswith("Provenance:")]
    assert lines == [
        "Provenance: date=2027-01-02 source=printed-date page=72 kind=day undated=false",
        "Provenance: date=2027-01-02 source=link-target page=802 kind=notes undated=false",
    ]

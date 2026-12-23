"""Duplicates allowed; a date alone is not a unique identifier.

Distinct outputs wanting the same extract/ICS filename get
Windows-style " (1)", " (2)" suffixes instead of overwriting each
other -- in one pipeline run and among one email's attachments.
A later revision of the same output keeps its original name.
"""

from datetime import date
from pathlib import Path

import pymupdf

from boox_planner_sync.email_delivery import SmtpConfig, build_message
from boox_planner_sync.extract import unique_output_path, windows_unique_name
from boox_planner_sync.ics import build_block_ics
from boox_planner_sync.pipeline import DayResult, process
from boox_planner_sync.state import State

JAN2 = date(2027, 1, 2)


def test_windows_unique_name_sequence():
    taken: set[str] = set()
    assert windows_unique_name("2027-12-31.pdf", taken) == "2027-12-31.pdf"
    assert windows_unique_name("2027-12-31.pdf", taken) == "2027-12-31 (1).pdf"
    assert windows_unique_name("2027-12-31.pdf", taken) == "2027-12-31 (2).pdf"
    assert windows_unique_name("2027-12-31.ics", taken) == "2027-12-31.ics"
    # Dotted planner stems keep all their dots; suffix goes last.
    assert windows_unique_name("a.b.c.2027.pdf", taken) == "a.b.c.2027.pdf"
    assert windows_unique_name("a.b.c.2027.pdf", taken) == "a.b.c.2027 (1).pdf"
    assert windows_unique_name("noext", taken) == "noext"
    assert windows_unique_name("noext", taken) == "noext (1)"


def test_unique_output_path_scoped_to_directory():
    taken: set[Path] = set()
    a = Path("extracts/2027/12/2027-12-31.pdf")
    assert unique_output_path(a, taken) == a
    # Same filename in another directory is not a collision.
    b = Path("ics/2027-12-31.pdf")
    assert unique_output_path(b, taken) == b
    assert unique_output_path(a, taken) == Path("extracts/2027/12/2027-12-31 (1).pdf")
    assert unique_output_path(a, taken) == Path("extracts/2027/12/2027-12-31 (2).pdf")


def test_email_duplicate_attachment_names_suffixed(tmp_path):
    timed = []
    for sub in ("a", "b"):
        path = tmp_path / sub / "2027-01-02-1000.ics"
        path.parent.mkdir()
        path.write_text(build_block_ics(JAN2, 10, 0, 11, 0, sequence=1))
        timed.append(path)
    extract = tmp_path / "2027-01-02.pdf"
    extract.write_bytes(b"%PDF-1.4 fake")
    day = DayResult(
        date=JAN2,
        pages=[1],
        kinds=["day"],
        extract_path=extract,
        ics_path=tmp_path / "2027-01-02.ics",
        sequence=1,
        timed_ics_paths=timed,
    )
    config = SmtpConfig(
        host="smtp.example.com",
        username="planner@example.com",
        password="placeholder",
        email_from="planner@example.com",
        email_to="me@example.com",
    )
    msg = build_message(config, day)
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert names == [
        "2027-01-02.ics",
        "2027-01-02-1000.ics",
        "2027-01-02-1000 (1).ics",
        "2027-01-02.pdf",
    ]
    assert "2027-01-02-1000 (1).ics (timed block invite)" in msg.get_body(
        ("plain",)
    ).get_content()


def _bracket(page, x, y_top, y_bottom):
    page.add_ink_annot([[(x, y_top), (x, y_bottom)]])
    page.add_ink_annot([[(x, y_top), (x + 16, y_top)]])
    page.add_ink_annot([[(x, y_bottom), (x + 16, y_bottom)]])


def test_pipeline_duplicate_bracket_start_gets_suffixed_names(variant_a, tmp_path):
    """Two brackets starting at the same hour: neither timed ICS
    nor session extract overwrites the other."""
    base, idx = variant_a
    extended = tmp_path / "extended.pdf"
    doc = pymupdf.open(base)
    page = doc[idx["day"][JAN2]]
    page.insert_text((40, 132), "12:00", fontsize=14)
    page.insert_text((40, 156), "13:00", fontsize=14)
    doc.save(extended)
    doc.close()

    new = tmp_path / "new.pdf"
    doc = pymupdf.open(extended)
    page = doc[idx["day"][JAN2]]
    _bracket(page, 14, 70, 110)  # 10:00-11:00
    _bracket(page, 20, 70, 134)  # 10:00-12:00, same start
    page.add_ink_annot([[(85, 150), (150, 153), (220, 147)]])
    doc[idx["notes"][JAN2]].add_ink_annot([[(85, 150), (150, 153), (220, 147)]])
    doc.save(new)
    doc.close()

    day = process(
        new,
        tmp_path / "out",
        State(tmp_path / "state" / "state.json"),
        baseline_pdf=extended,
    ).days[0]

    assert [p.name for p in day.timed_ics_paths] == [
        "2027-01-02-1000.ics",
        "2027-01-02-1000 (1).ics",
    ]
    assert [p.name for p in day.session_extract_paths] == [
        "2027-01-02-1000.pdf",
        "2027-01-02-1000 (1).pdf",
    ]
    for path in [*day.timed_ics_paths, *day.session_extract_paths]:
        assert path.exists()
    # Each timed ICS references its own session extract filename.
    assert "2027-01-02-1000.pdf" in day.timed_ics_paths[0].read_text()
    assert "2027-01-02-1000 (1).pdf" in day.timed_ics_paths[1].read_text()
    # Per-bracket routes keyed by the now-unique filenames.
    assert set(day.timed_ics_routes) == {
        "2027-01-02-1000.ics",
        "2027-01-02-1000 (1).ics",
    }

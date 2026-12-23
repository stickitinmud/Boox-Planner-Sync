"""Hot-swap: Sunday-start planner deleted, Monday variant loaded.

The replacement template must be adopted without diffing old vs new
page-by-page (page counts differ). Historical ink already in the new
file is suppressed by default (baseline adoption, flood guard);
emitting it is a backfill and needs explicit allow_backfill=True,
which then emits only ink-carrying pages. A clean new file emits
nothing either way. The
auto-derived planner profile (page count/size, day count, hour range,
week start, zones) is recorded per file in result, manifest and state.
"""

import json
from datetime import date, timedelta

import pymupdf
import pytest

from boox_planner_sync import pipeline as pipeline_module
from boox_planner_sync.pagemap import derive_planner_profile
from boox_planner_sync.pipeline import process
from boox_planner_sync.state import State

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
JAN5 = date(2027, 1, 5)
JAN6 = date(2027, 1, 6)
JAN7 = date(2027, 1, 7)


def _hour_label(hour):
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12} {suffix}"


def build_planner(
    path,
    first_date,
    *,
    n_days=7,
    width=420,
    height=595,
    hours=range(8, 21),
    top_priorities=False,
):
    """Planner whose week/month pages start on *first_date*'s weekday."""
    hours = list(hours)
    dates = [first_date + timedelta(days=i) for i in range(n_days)]
    doc = pymupdf.open()
    idx = {"day": {}, "notes": {}, "reflect": {}}

    idx["cover"] = doc.page_count
    doc.new_page(width=width, height=height).insert_text((40, 40), "2027")

    idx["month"] = doc.page_count
    page = doc.new_page(width=width, height=height)
    for i, line in enumerate(["2027", "Q1", "January"]):
        page.insert_text((40, 40 + i * 24), line)
    start = first_date.weekday()
    for i in range(7):  # weekday column headings, left to right
        page.insert_text((20 + i * 57, 120), WEEKDAYS[(start + i) % 7], fontsize=9)
    page.insert_text((40, 150), "Week 1")
    page.insert_text((40, 180), " ".join(str(d.day) for d in dates[:7]))

    idx["week"] = doc.page_count
    page = doc.new_page(width=width, height=height)
    for i, line in enumerate(["2027", "Q1", "January", "Week 1"]):
        page.insert_text((40, 40 + i * 24), line)
    for i, d in enumerate(dates[:7]):  # day cells in week order, 3-col grid
        page.insert_text(
            (40 + (i % 3) * 130, 170 + (i // 3) * 90),
            f"{d.day}, {WEEKDAYS[d.weekday()]}",
            fontsize=11,
        )

    for d in dates:
        idx["day"][d] = doc.page_count
        page = doc.new_page(width=width, height=height)
        page.insert_text((40, 40), f"{WEEKDAYS[d.weekday()]} {d.day} {d:%B %Y}")
        page.insert_text((40, 70), "Schedule")
        for i, hour in enumerate(hours):
            page.insert_text((40, 100 + i * 24), _hour_label(hour))
        if top_priorities:
            page.insert_text((260, 70), "Top priorities")
            writer = pymupdf.TextWriter(page.rect)
            font = pymupdf.Font("cjk")
            for i in range(8):
                writer.append((260, 100 + i * 16), "□", font=font, fontsize=9)
            writer.write_text(page)
        mini_y = 100 + len(hours) * 24 + 30
        page.insert_text((40, mini_y), f"{d:%B}")
        page.insert_text((40, mini_y + 24), "10 11 12")

        idx["notes"][d] = doc.page_count
        doc.new_page(width=width, height=height).insert_text((40, 40), "Notes")
        idx["reflect"][d] = doc.page_count
        doc.new_page(width=width, height=height).insert_text((40, 40), "Reflect")

    for d in dates:
        for target, y in ((idx["notes"][d], 300), (idx["reflect"][d], 340)):
            doc[idx["day"][d]].insert_link(
                {
                    "kind": pymupdf.LINK_GOTO,
                    "from": pymupdf.Rect(40, y, 160, y + 20),
                    "page": target,
                    "to": pymupdf.Point(0, 0),
                }
            )
    doc.save(path)
    doc.close()
    return idx


def build_sunday(path):
    """Sunday-start test planner: 24 pages, 420x595, 8 AM-8 PM."""
    return build_planner(path, date(2027, 1, 3))  # 2027-01-03 is a Sunday


def build_monday(path):
    """Monday variant: 27 pages, 595x842, 6 AM-10 PM, Top Priorities."""
    return build_planner(
        path,
        date(2027, 1, 4),  # 2027-01-04 is a Monday
        n_days=8,
        width=595,
        height=842,
        hours=range(6, 23),
        top_priorities=True,
    )


def ink(src, dst, pages, points=None):
    points = points or [(150, 200), (190, 208), (240, 196)]
    doc = pymupdf.open(src)
    for num in pages:
        doc[num].add_ink_annot([points])
    doc.save(dst)
    doc.close()
    return dst


def profile_of(path):
    with pymupdf.open(path) as doc:
        return derive_planner_profile(doc)


def test_profile_derived_per_variant(tmp_path):
    sunday = tmp_path / "sunday.pdf"
    sunday_idx = build_sunday(sunday)
    profile = profile_of(sunday)
    assert profile["week_start"] == "sunday"
    assert profile["page_count"] == 24
    assert profile["page_size"] == {"width": 420.0, "height": 595.0}
    assert profile["day_count"] == 7
    assert profile["date_range"] == {"start": "2027-01-03", "end": "2027-01-09"}
    assert profile["sample_day_page"] == sunday_idx["day"][date(2027, 1, 3)] + 1
    assert profile["hour_range"] == {
        "start": "8:00 AM",
        "end": "8:00 PM",
        "start_hour": 8,
        "end_hour": 20,
    }
    assert {"header", "margin", "schedule", "mini-calendar", "notes", "reflect"} <= set(
        profile["zones"]
    )
    assert "top-priorities" not in profile["zones"]
    assert profile["page_kinds"] == {
        "cover": 1,
        "day": 7,
        "month": 1,
        "notes": 7,
        "reflect": 7,
        "week": 1,
    }

    monday = tmp_path / "monday.pdf"
    build_monday(monday)
    profile = profile_of(monday)
    assert profile["week_start"] == "monday"
    assert profile["page_count"] == 27
    assert profile["page_size"] == {"width": 595.0, "height": 842.0}
    assert profile["day_count"] == 8
    assert profile["hour_range"]["start"] == "6:00 AM"
    assert profile["hour_range"]["end"] == "10:00 PM"
    assert "top-priorities" in profile["zones"]


def test_week_start_unknown_without_monday_or_sunday_order(tmp_path, variant_a):
    wednesday = tmp_path / "wednesday.pdf"
    build_planner(wednesday, date(2027, 1, 6))  # week order starts Wednesday
    assert profile_of(wednesday)["week_start"] == "unknown"

    # No week/month pages at all: no weekday order to infer from.
    path, _idx = variant_a
    profile = profile_of(path)
    assert profile["week_start"] == "unknown"
    assert profile["hour_range"]["start"] == "10:00 AM"


def test_sunday_deleted_monday_loaded_backfill_catch_up(tmp_path):
    out, state_path = tmp_path / "out", tmp_path / "state" / "state.json"
    sunday = tmp_path / "sunday.pdf"
    sunday_idx = build_sunday(sunday)
    monday = tmp_path / "monday.pdf"
    monday_idx = build_monday(monday)

    first = process(sunday, out, State(state_path), ocr_enabled=False)
    assert first.initialized and not first.swapped
    assert first.profile["week_start"] == "sunday"

    # Ink in the Sunday planner syncs normally, SEQUENCE 0 for Jan 5.
    sunday_ink = ink(
        sunday,
        tmp_path / "sunday-ink.pdf",
        [sunday_idx["day"][JAN5]],
        points=[(150 + i * 8, 200 + (i % 2) * 8) for i in range(12)],
    )
    synced = process(sunday_ink, out, State(state_path), ocr_enabled=False)
    assert not synced.swapped
    assert [d.date for d in synced.days] == [JAN5]
    assert synced.days[0].sequence == 0
    assert synced.profile["week_start"] == "sunday"

    # Sunday planner deleted; Monday variant loaded already carrying
    # ink (less ink on Jan 5 than the Sunday baseline had). Different
    # page count must not crash, and clean pages must not be emitted
    # as template "changes".
    ink_pages = sorted(
        [
            monday_idx["month"],
            monday_idx["day"][JAN5],
            monday_idx["notes"][JAN5],
            monday_idx["reflect"][JAN7],
        ]
    )
    monday_ink = ink(
        monday, tmp_path / "monday-ink.pdf", ink_pages, points=[(150, 200), (180, 204)]
    )
    # Page-number-keyed record from the Sunday template.
    seeded = json.loads(state_path.read_text())
    seeded["notes_index"] = {"5": [{"note_number": 1}]}
    state_path.write_text(json.dumps(seeded))
    sunday.unlink()
    sunday_ink.unlink()

    result = process(monday_ink, out, State(state_path), ocr_enabled=False, allow_backfill=True)
    assert result.swapped and not result.initialized
    assert result.changed == ink_pages
    assert [d.date for d in result.days] == [JAN5, JAN7]
    jan5, jan7 = result.days
    assert jan5.kinds == ["day", "notes"]
    assert jan5.pages == [monday_idx["day"][JAN5], monday_idx["notes"][JAN5]]
    assert jan5.skipped_erasure is False
    assert jan5.sequence == 1  # same event, updated -- not duplicated
    assert "SEQUENCE:1" in jan5.ics_path.read_text()
    assert jan5.extract_path.exists()
    assert jan7.kinds == ["reflect"]
    assert [(p.page, p.kind) for p in result.pages] == [(monday_idx["month"], "month")]

    assert result.profile["week_start"] == "monday"
    assert result.profile["page_count"] == 27
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["swapped"] is True
    assert manifest["profile"] == result.profile
    assert manifest["changed_pages"] == [p + 1 for p in ink_pages]

    state = json.loads(state_path.read_text())
    assert "notes_index" not in state  # old template's page numbers dropped
    assert state["profile"] == result.profile
    assert state["fingerprint"] == result.profile["fingerprint"]
    assert state["fingerprint"] != first.profile["fingerprint"]
    swap = [e for e in state["history"] if e["event"] == "planner_swapped"]
    assert len(swap) == 1
    assert swap[0]["previous_profile"]["week_start"] == "sunday"
    assert swap[0]["profile"]["week_start"] == "monday"
    assert swap[0]["ink_pages"] == [p + 1 for p in ink_pages]

    # New template adopted as baseline: same file again is a no-op.
    again = process(monday_ink, out, State(state_path), ocr_enabled=False)
    assert not again.swapped
    assert again.changed == [] and again.days == [] and again.pages == []
    assert again.profile["week_start"] == "monday"


def test_clean_monday_swap_emits_nothing_then_syncs_normally(tmp_path):
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    sunday = tmp_path / "sunday.pdf"
    build_sunday(sunday)
    monday = tmp_path / "monday.pdf"
    monday_idx = build_monday(monday)

    assert process(sunday, out, State(state_path), ocr_enabled=False).initialized
    sunday.unlink()

    result = process(monday, out, State(state_path), ocr_enabled=False)
    assert result.swapped
    assert result.changed == [] and result.days == [] and result.pages == []
    assert result.profile["week_start"] == "monday"
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["swapped"] is True and manifest["changed_pages"] == []
    assert json.loads(state_path.read_text())["profile"]["week_start"] == "monday"

    # After adoption, new ink diffs against the Monday baseline.
    monday_ink = ink(monday, tmp_path / "monday-ink.pdf", [monday_idx["day"][JAN6]])
    result = process(monday_ink, out, State(state_path), ocr_enabled=False)
    assert not result.swapped
    assert result.changed == [monday_idx["day"][JAN6]]
    assert [d.date for d in result.days] == [JAN6]


def test_failed_swap_retry_with_same_state_object(tmp_path, monkeypatch):
    """Same page count, failed first attempt: retry still swaps.

    The poller reuses one State object; a failed run must not lose
    the fact that the baseline belongs to the old template.
    """
    out, state_path = tmp_path / "out", tmp_path / "state.json"
    sunday = tmp_path / "sunday.pdf"
    build_sunday(sunday)
    monday = tmp_path / "monday.pdf"
    monday_idx = build_planner(monday, date(2027, 1, 4), width=595, height=842)
    monday_ink = ink(monday, tmp_path / "monday-ink.pdf", [monday_idx["day"][JAN6]])

    state = State(state_path)
    assert process(sunday, out, state, ocr_enabled=False).initialized

    def boom(*_args, **_kwargs):
        raise RuntimeError("extract failed")

    monkeypatch.setattr(pipeline_module, "build_extract", boom)
    with pytest.raises(RuntimeError):
        process(monday_ink, out, state, ocr_enabled=False, allow_backfill=True)
    monkeypatch.undo()

    result = process(monday_ink, out, state, ocr_enabled=False, allow_backfill=True)
    assert result.swapped
    assert result.changed == [monday_idx["day"][JAN6]]
    assert [d.date for d in result.days] == [JAN6]


def test_swap_against_explicit_baseline_pdf(tmp_path):
    sunday = tmp_path / "sunday.pdf"
    build_sunday(sunday)
    monday = tmp_path / "monday.pdf"
    monday_idx = build_monday(monday)
    monday_ink = ink(monday, tmp_path / "monday-ink.pdf", [monday_idx["day"][JAN6]])

    result = process(
        monday_ink,
        tmp_path / "out",
        State(tmp_path / "state.json"),
        baseline_pdf=sunday,
        ocr_enabled=False,
        allow_backfill=True,
    )
    assert result.swapped
    assert result.changed == [monday_idx["day"][JAN6]]
    assert [d.date for d in result.days] == [JAN6]
    assert result.profile["week_start"] == "monday"

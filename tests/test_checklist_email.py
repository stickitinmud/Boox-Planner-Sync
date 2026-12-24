"""Top Priorities checklist section in the work-route email body."""
from datetime import date

from boox_planner_sync.email_delivery import (
    SmtpConfig, build_message, checklist_email_mode, checklist_items,
)
from boox_planner_sync.pipeline import DayResult


def _day(tmp_path, **kw):
    extract = tmp_path / "2026-12-24.pdf"
    extract.write_bytes(b"%PDF-fake")
    work = tmp_path / "2026-12-24-work.pdf"
    work.write_bytes(b"%PDF-fake")
    base = dict(
        date=date(2026, 12, 24), pages=[0], kinds=["day"],
        extract_path=extract, ics_path=None, sequence=1,
        routes=["work"], work_extract_path=work, work_kinds=["day"],
        checkbox_reports=[
            {"slot": 1, "box_source": "printed", "state": "done",
             "mark": "tick", "text": "Call bank"},
            {"slot": 2, "box_source": "printed", "state": "open",
             "mark": "none", "text": "Write report"},
            {"slot": 3, "box_source": "hand-drawn", "state": "done",
             "mark": "x", "text": None},
            {"slot": 4, "box_source": "hand-drawn", "state": "ambiguous",
             "mark": "mark", "text": "Maybe done"},
        ],
        notes_markdown="- meeting note",
        notes_html="<ul><li>meeting note</li></ul>",
    )
    base.update(kw)
    return DayResult(**base)


def _config(**kw):
    base = dict(host="smtp.example.com", username="sean@example.com",
                password="x", email_to="sean@example.com",
                email_to_work="sean@work.example.com")
    base.update(kw)
    return SmtpConfig(**base)


def test_mode_default_work():
    assert checklist_email_mode({}) == "work"
    assert checklist_email_mode({"BPS_CHECKLIST_EMAIL": "on"}) == "on"
    assert checklist_email_mode({"BPS_CHECKLIST_EMAIL": "off"}) == "off"
    assert checklist_email_mode({"BPS_CHECKLIST_EMAIL": "bogus"}) == "work"


def test_work_email_checklist_plain_and_html(tmp_path):
    msg = build_message(_config(), _day(tmp_path), route="work")
    plain = msg.get_body(("plain",)).get_content()
    assert "Top Priorities checklist:" in plain
    assert "- [x] Call bank" in plain
    assert "- [ ] Write report" in plain
    assert "- [x] Top priority 3" in plain  # no OCR text fallback
    assert "- [?] Maybe done (check unclear)" in plain
    # Distinct from, and before, the notes OCR section.
    assert plain.index("Top Priorities checklist") < plain.index("Notes (OCR)")
    html = msg.get_body(("html",)).get_content()
    assert "Top Priorities checklist" in html
    assert html.count('type="checkbox"') == 4
    assert html.count("checked") == 2
    assert "Call bank" in html and "Write report" in html
    assert html.index("Top Priorities checklist") < html.index("Notes (OCR)")


def test_personal_route_excluded_by_default(tmp_path):
    msg = build_message(_config(), _day(tmp_path), route="personal")
    plain = msg.get_body(("plain",)).get_content()
    assert "Top Priorities checklist" not in plain


def test_on_includes_personal_and_off_excludes_work(tmp_path):
    day = _day(tmp_path)
    msg = build_message(_config(checklist_email="on"), day, route="personal")
    assert "- [x] Call bank" in msg.get_body(("plain",)).get_content()
    msg = build_message(_config(checklist_email="off"), day, route="work")
    assert "Top Priorities checklist" not in msg.get_body(
        ("plain",)).get_content()


def test_no_items_no_section(tmp_path):
    day = _day(tmp_path, checkbox_reports=[])
    assert checklist_items(day) == []
    msg = build_message(_config(), day, route="work")
    assert "Top Priorities checklist" not in msg.get_body(
        ("plain",)).get_content()

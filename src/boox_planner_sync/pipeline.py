"""Core pipeline: diff a planner against baseline, emit per-day extracts.

Negative / retroactive revisions: erasing part of a day's ink while
other ink remains reprocesses the day (smaller extract, SEQUENCE bump).
If that changes the route -- e.g. the circled-X work glyph is erased,
leaving the default personal route -- the same deterministic UIDs are
cancelled on the old route and created/updated on the new one, so the
entry moves instead of duplicating. Erasing ALL ink is the one
exception: it never deletes the existing entry (a blank page is not an
explicit delete instruction), and the skip is recorded. A blank
touched/erased day with zero ink and no prior emitted entry creates
no entry at all; revision/cancel handling applies only with a prior.

Hot-swap / first registration: historical ink is NEVER emitted by
default. When the planner template fingerprint changes against an
existing baseline (the old planner was deleted and a different variant
or year loaded), old and new pages are not comparable, so there is no
page-by-page diff: the new file is adopted as the baseline and ink
already in it is suppressed, exactly like a first registration.
Emitting that historical ink is a backfill and requires explicit
opt-in (``allow_backfill=True`` / ``BPS_ALLOW_BACKFILL=on`` /
``process --backfill``). A per-run cap (default 10 distinct days)
additionally aborts any run that would emit more days than that --
baseline/ETag do not advance, so the work stays queued for a later
poll once the operator raises the cap or opts into backfill. This is
the flood guard: a template swap, a long-offline planner, or several
planners registering at once must not email a year of ink.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pymupdf

from .diff import changed_pages, document_signatures
from .addresses import recognize_addresses
from .checklist import (apply_leading_glyph, checkbox_report,
                        classify_slots, leading_plus_or_t, planner_slots,
                        row_ink_indices)
from .envelope import (ImapConfig, append_envelope_draft, envelope_mode,
                       envelope_report, page_envelopes)
from .extract import build_extract, unique_output_path
from .glyphs import (
    configured_glyph_actions,
    glyph_action_records,
    glyph_tag,
    hour_rows_from_map,
    page_glyphs,
    parse_glyph_actions,
    parse_time_labels,
    resolve_glyph_actions,
    routing_glyph_kinds,
    stroke_polylines,
    stroke_rects,
    task_records,
)
from .ics import (
    attach_event_uid,
    block_event_uid,
    build_attach_ics,
    build_block_ics,
    build_cancel_ics,
    build_ics,
    build_note_ics,
    build_range_ics,
    event_summary,
    event_uid,
    route_event_uid,
    work_variant_uid,
)
from .ocr import (OcrFn, ocr_bracket_rows, ocr_disabled, ocr_fn_for_cmd,
                  ocr_ink_rect, ocr_ink_rect_result, ocr_page, ocr_rect, ocr_row)
from .pagemap import PageMap, derive_page_map, derive_planner_profile, planner_fingerprint
from .provenance import (
    Provenance,
    dated,
    page_provenance,
    undated_fallback,
    undated_stroke_or_fallback,
)
from .resend import page_resend_glyphs, resend_glyph_choice, resend_mode, resend_report
from .routing import explicit_glyph_routes, resolve_routes
from .sections import (
    CALENDAR_KINDS,
    detect_date_ranges,
    index_records,
    parse_written_date,
    reflect_records,
)
from .state import State
from .zones import derive_zones


@dataclass
class SessionResult:
    """One bracket-delimited session extract for a day.

    ``start``/``end`` are 24-hour ``HH:MM`` (matching the extract
    filename); ``pages`` are 0-based planner pages, day page first.
    """

    date: date
    start: str
    end: str
    extract_path: Path
    pages: list[int]
    provenance: dict = field(default_factory=dict)
    page_provenance: list[dict] = field(default_factory=list)


@dataclass
class DayResult:
    date: date
    pages: list[int]  # 0-based planner pages included, logical order
    kinds: list[str]
    extract_path: Path | None
    ics_path: Path | None
    sequence: int
    skipped_erasure: bool = False
    ocr_path: Path | None = None
    ocr_lines: list[str] = field(default_factory=list)
    # Notes-section OCR as Markdown + HTML (notes_ocr.py); email body.
    notes_markdown: str = ""
    notes_html: str = ""
    # Reflect-page OCR, kept separate from notes: routing differs
    # (reflect never to work without circled-X on the reflect page).
    reflect_markdown: str = ""
    reflect_html: str = ""
    # Recognition reports (report-only): email glyph sightings,
    # per-checkbox evaluation (printed/hand-drawn), OCR addresses.
    envelope_reports: list[dict] = field(default_factory=list)
    # Resend glyph sightings (report-only by default, resend.py);
    # resend_hours = (hour, minute) starts a fresh sighting asks to
    # resend despite the sent-object log (only acted on when
    # BPS_RESEND_MODE=on; dedupe layer enforces once-per-sighting).
    resend_reports: list[dict] = field(default_factory=list)
    checkbox_reports: list[dict] = field(default_factory=list)
    # OCR readings with confidence (schedule/notes/checklist);
    # low-confidence ones are flagged in the email report.
    ocr_reports: list[dict] = field(default_factory=list)
    email_addresses: list[dict] = field(default_factory=list)
    # [{"glyph": ..., "hour": "1:00 PM", "action": ...}] for the day page
    glyph_actions: list[dict] = field(default_factory=list)
    # Transcription tags per route: {"personal": ["✉ envelope
    # [zone=margin, 1:00 PM]", ...]} -- every registered glyph
    # except the bracket (its slot is in the timed ICS already).
    glyph_tags: dict = field(default_factory=dict)
    timed_ics_paths: list[Path] = field(default_factory=list)
    # Per-bracket routing: timed ICS filename -> routes. A circled-X
    # beside one bracket routes THAT bracket to work only; an
    # unmarked bracket on the same day stays personal.
    timed_ics_routes: dict = field(default_factory=dict)
    # Planner filename carries AMPM: 12-hour display everywhere in
    # summaries/titles/records, never 24-hour (filenames/UIDs keep
    # HHMM identity). See process(planner_name=...).
    ampm: bool = False
    # Per-bracket session extracts (see SessionResult); the flat path
    # list mirrors timed_ics_paths so uploaders can splat it directly.
    sessions: list[SessionResult] = field(default_factory=list)
    session_extract_paths: list[Path] = field(default_factory=list)
    email_drafts_appended: int = 0
    # Record-only Top Priorities tasks for the day (see zones.py)
    tasks: list[dict] = field(default_factory=list)
    reflect_sections: list[dict] = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    # Work/personal routing (routing.py): glyph-controlled per
    # section, default personal; reflect to work only via circled-X
    # on the reflect page itself. work_extract_path holds exactly the
    # work-routed sections, when separable.
    routes: list[str] = field(default_factory=lambda: ["personal"])
    route_reason: str = "default-personal (no circle glyph)"
    work_extract_path: Path | None = None
    work_kinds: list[str] = field(default_factory=list)
    # Retroactive routing: routes this day had on the previous emit,
    # routes removed/added by this revision, and the cancellation
    # records adapters must apply on removed routes (same UIDs).
    # Each cancellation: {route, kind: event|task, uid, item?, summary?,
    # dtstart?, dtend?, is_date?, sequence}.
    previous_routes: list[str] = field(default_factory=list)
    removed_routes: list[str] = field(default_factory=list)
    added_routes: list[str] = field(default_factory=list)
    cancellations: list[dict] = field(default_factory=list)
    cancellation_ics_paths: list[Path] = field(default_factory=list)
    event_uids: list[str] = field(default_factory=list)
    # Route-split copies are distinct calendar objects: per-route
    # all-day UID / ICS file / provenance. The work copy of a split
    # day carries a -work UID (see ics.route_event_uid); single-route
    # days keep the historical UID. ics_path is the personal copy
    # when present, else the work copy (back-compat single path).
    route_event_uids: dict = field(default_factory=dict)
    route_ics_paths: dict = field(default_factory=dict)
    route_provenance: dict = field(default_factory=dict)
    # True per-page provenance for every page in the extract, in
    # extract order (notes-only extract -> notes page, not day page).
    page_provenance: list[dict] = field(default_factory=list)
    erasure_revision: bool = False
    # Flagged conflict needing a human eye, e.g. all ink erased but
    # the entry kept (full-ink rule: erasing ink never deletes, so
    # an intended deletion and an accidental erase look identical).
    conflict: str | None = None
    # Per-section routes: schedule / notes / reflect / tasks (union).
    section_routes: dict = field(default_factory=dict)
    # Per-planner output subfolder (planner stem) in multi/folder
    # mode; "" = historical flat layout (single planner).
    output_prefix: str = ""


@dataclass
class PageResult:
    """A changed non-day page: overview/index/note/cover."""

    page: int  # 0-based
    kind: str
    meta: dict = field(default_factory=dict)
    extract_path: Path | None = None
    range_ics_paths: list[Path] = field(default_factory=list)
    ranges: list[dict] = field(default_factory=list)
    entry_ics_paths: list[Path] = field(default_factory=list)
    entry_events: list[dict] = field(default_factory=list)
    index_records: list[dict] = field(default_factory=list)
    # Indexed/general notes (Sean, 2026-12-25): one aggregate
    # email per poll, async job, full-page OCR + extracts; never
    # merged into a day
    # email. index_title/index_date come from the notes-index entry
    # when readable; undated notes carry no ICS.
    notes_markdown: str = ""
    notes_html: str = ""
    ocr_reports: list[dict] = field(default_factory=list)
    index_title: str | None = None
    index_date: str | None = None
    # Weekly/monthly planning packages (planning.py): week-sized
    # OCR packages scheduled as Monday 8:30 AM reminders.
    planning_weeks: list[dict] = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    routes: list[str] = field(default_factory=lambda: ["personal"])
    route_reason: str = "default-personal (no circle glyph)"
    output_prefix: str = ""


@dataclass
class RunResult:
    changed: list[int] = field(default_factory=list)
    days: list[DayResult] = field(default_factory=list)
    pages: list[PageResult] = field(default_factory=list)
    unmapped_changed: list[int] = field(default_factory=list)
    initialized: bool = False
    # True when the template fingerprint changed against an existing
    # baseline and this run was a hot-swap catch-up (see module docs);
    # ``changed`` then holds exactly the new file's ink-carrying pages.
    swapped: bool = False
    # Auto-derived profile of the planner file just processed
    # (pagemap.derive_planner_profile); also in manifest and state.
    profile: dict = field(default_factory=dict)
    output_prefix: str = ""
    # Baseline adopted without emitting historical ink (first
    # registration or template swap without backfill opt-in).
    baseline_adopted: bool = False
    suppressed_historical_days: int = 0
    suppressed_historical_pages: int = 0


DEFAULT_MAX_DAYS_PER_RUN = 10


class FloodGuardError(RuntimeError):
    """Run would emit more days than the per-poll cap; aborted.

    Nothing is emitted and the baseline does not advance, so the
    change stays queued. Raising the cap / opting into backfill is
    an explicit operator decision, never automatic.
    """

    def __init__(self, days: int, cap: int):
        self.days = days
        self.cap = cap
        super().__init__(
            f"flood guard: {days} day(s) would be emitted in one run, "
            f"over the per-poll cap of {cap}; nothing sent, baseline/ETag "
            "not advanced (queued). If this backfill is intended, set "
            "BPS_ALLOW_BACKFILL=on and raise BPS_MAX_DAYS_PER_POLL, "
            "or run process --backfill --max-days N."
        )


def extract_url(base_url: str | None, extract_rel: Path) -> str | None:
    """Full URL of an extract PDF under a configured base URL.

    The base is a prefix for the output root; the extract's relative
    path (``extracts/YYYY/MM/YYYY-MM-DD.pdf``) is appended to it. A
    base ending in ``/`` gets no second slash, and a query-style
    prefix ending in ``=``, ``?`` or ``&`` (e.g. a share link like
    ``https://cloud.example.com/s/XXXX/download?path=``) gets the
    relative path appended directly, with no inserted slash. An unset
    or blank base means no link.
    """
    if not base_url or not base_url.strip():
        return None
    base = base_url.strip()
    rel = extract_rel.as_posix()
    if base.endswith(("/", "=", "?", "&")):
        return f"{base}{rel}"
    return f"{base}/{rel}"


def _session_record(session: SessionResult, out_dir: Path) -> dict:
    """JSON record for manifest/state; pages 1-based, path relative."""
    return {
        "date": session.date.isoformat(),
        "start": session.start,
        "end": session.end,
        "extract": session.extract_path.relative_to(out_dir).as_posix(),
        "pages": [p + 1 for p in session.pages],
        "provenance": session.provenance,
        "page_provenance": session.page_provenance,
    }


def _parse_display_time(value: object) -> tuple[int, int] | None:
    """'1:00 PM' / '13:00' -> (hour, minute), for legacy state records."""
    text = str(value or "").strip().upper()
    for fmt in ("%I:%M %p", "%H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.hour, parsed.minute
        except ValueError:
            continue
    return None


def _event_record(uid, summary, dtstart, dtend, is_date=False, routes=None) -> dict:
    record = {
        "uid": uid,
        "summary": summary,
        "dtstart": dtstart,
        "dtend": dtend,
        "is_date": bool(is_date),
    }
    if routes:
        record["routes"] = list(routes)
    return record


def _all_day_event(d: date, routes=None) -> dict:
    return _event_record(
        event_uid(d),
        event_summary(d),
        d.strftime("%Y%m%d"),
        (d + timedelta(days=1)).strftime("%Y%m%d"),
        True,
        routes=routes,
    )


def _timed_event(
    d: date, start: tuple[int, int], end: tuple[int, int], uid: str, summary: str, routes=None
) -> dict:
    return _event_record(
        uid,
        summary,
        f"{d:%Y%m%d}T{start[0]:02d}{start[1]:02d}00",
        f"{d:%Y%m%d}T{end[0]:02d}{end[1]:02d}00",
        routes=routes,
    )


def _current_events(d: date, routes: list[str], timed_specs: list[dict]) -> list[dict]:
    """Current event records, one per route copy.

    A route-split day is two distinct calendar objects (personal
    extract vs work extract), so each route gets its own record and
    the work copy its own UID; sharing UID+SEQUENCE across routes
    made clients drop one copy as a duplicate revision. Timed
    events follow the same rule whenever one base UID would land on
    both routes (a bracket routed to both, or duplicate brackets at
    the same start split across routes): the work copy is suffixed.
    Single-route events keep their historical UID.
    """
    events = [
        _event_record(
            route_event_uid(d, route, routes),
            event_summary(d),
            d.strftime("%Y%m%d"),
            (d + timedelta(days=1)).strftime("%Y%m%d"),
            True,
            routes=[route],
        )
        for route in routes
    ]
    span: dict[str, set[str]] = {}
    for spec in timed_specs:
        span.setdefault(spec["uid"], set()).update(spec["routes"])
    for spec in timed_specs:
        for route in spec["routes"]:
            uid = spec["uid"]
            if route == "work" and "personal" in span[uid]:
                uid = work_variant_uid(uid)
            events.append(
                _timed_event(d, spec["start"], spec["end"], uid, spec["summary"], routes=[route])
            )
    return events


def _timed_glyph_routes(glyphs, timed_glyphs, force_work=False):
    """Per-bracket routes: {id(glyph): routes} + schedule override.

    A routing glyph (circled-X / empty circle) drawn beside a
    bracket -- centre within the bracket's hour span -- routes that
    bracket alone. When any bracket is explicitly routed, an
    unmarked bracket defaults personal instead of inheriting a
    sibling's circled-X (the 5 PM "Not Work" leak). With no
    bracket-level glyph at all, returns (None, None): legacy
    day-level schedule routing applies to every bracket.
    """
    if force_work:
        return {id(g): ["work"] for g in timed_glyphs}, ["work"]
    routing = [g for g in glyphs if g.zone != "top-priorities" and explicit_glyph_routes([g.kind])]
    per_glyph: dict[int, list[str]] = {}
    for g in timed_glyphs:
        if g.row is None:
            continue
        end_y = g.end_row.center_y if g.end_row is not None else g.row.center_y + g.row.spacing
        lo = g.row.center_y - 0.6 * g.row.spacing
        hi = end_y - 0.4 * g.row.spacing
        hits = []
        for r in routing:
            extent = r.extent
            cy = (extent.y0 + extent.y1) / 2 if extent is not None else r.center_y
            if lo <= cy <= hi:
                hits.extend(explicit_glyph_routes([r.kind]) or [])
        if hits:
            per_glyph[id(g)] = [r for r in ("personal", "work") if r in set(hits)]
    if not per_glyph:
        return None, None
    for g in timed_glyphs:
        per_glyph.setdefault(id(g), ["personal"])
    schedule = [r for r in ("personal", "work") if any(r in v for v in per_glyph.values())]
    return per_glyph, schedule


def _prior_events(day_state: dict, d: date) -> list[dict]:
    """Events emitted for this day previously.

    New state stores exact records under ``events``. Legacy state
    (pre-retroactive-routing) is reconstructed from glyph/session
    records so an already-routed day can still move: all-day event
    plus one timed event per bracket / attach glyph.
    """
    stored = day_state.get("events")
    if isinstance(stored, list) and stored:
        return [dict(e) for e in stored if isinstance(e, dict) and e.get("uid")]
    if day_state.get("sequence", -1) < 0:
        return []
    events = [_all_day_event(d)]
    seen = {events[0]["uid"]}
    for rec in day_state.get("glyph_actions") or []:
        if not isinstance(rec, dict):
            continue
        start = _parse_display_time(rec.get("hour"))
        if start is None:
            continue
        if rec.get("action") == "block-time":
            end = _parse_display_time(rec.get("end_hour")) or (start[0] + 1, start[1])
            uid = block_event_uid(d, start[0], start[1])
            summary = f"Planner block - {d.isoformat()}"
        elif rec.get("action") == "attach-existing":
            end = (start[0] + 1, start[1])
            uid = attach_event_uid(d, start[0], start[1])
            summary = f"Planner attach-existing - {d.isoformat()}"
        else:
            continue
        if uid not in seen:
            seen.add(uid)
            events.append(_timed_event(d, start, end, uid, summary))
    for rec in day_state.get("sessions") or []:
        if not isinstance(rec, dict):
            continue
        start = _parse_display_time(rec.get("start"))
        end = _parse_display_time(rec.get("end"))
        if start is None:
            continue
        uid = block_event_uid(d, start[0], start[1])
        if uid not in seen:
            seen.add(uid)
            events.append(
                _timed_event(
                    d,
                    start,
                    end or (start[0] + 1, start[1]),
                    uid,
                    f"Planner block - {d.isoformat()}",
                )
            )
    return events


def _cancellations(
    d: date,
    previous_routes: list[str],
    routes: list[str],
    prior_events: list[dict],
    current_events: list[dict],
    prior_tasks: list[dict],
    current_tasks: list[dict],
    sequence: int,
) -> tuple[list[str], list[str], list[dict]]:
    """(removed_routes, added_routes, cancellation records).

    An event/task still present but no longer routed to a previous
    route is cancelled/deleted there (the move). An event/task that
    disappeared entirely (bracket/task erased, other ink remains) is
    cancelled/deleted on every previous route. Same UID throughout.
    """
    removed = [r for r in previous_routes if r not in routes]
    added = [r for r in routes if r not in previous_routes] if previous_routes else []
    current_by_uid = {e["uid"]: e for e in current_events}
    records: list[dict] = []
    seen: set[tuple] = set()
    for event in prior_events:
        # Per-event (per-bracket) routes: a bracket that moved route
        # is cancelled only where it no longer belongs; legacy
        # records without routes inherit the previous day routes.
        prior_event_routes = list(event.get("routes") or previous_routes)
        current = current_by_uid.get(event["uid"])
        if current is None:
            targets = prior_event_routes
        else:
            current_routes = list(current.get("routes") or routes)
            targets = [r for r in prior_event_routes if r not in current_routes]
        for route in targets:
            key = (route, "event", event["uid"])
            if key in seen:
                continue
            seen.add(key)
            records.append({"route": route, "kind": "event", "sequence": sequence, **event})
    current_by_item = {
        t.get("item"): t for t in current_tasks if isinstance(t, dict) and t.get("item") is not None
    }
    for task in prior_tasks:
        if not isinstance(task, dict) or task.get("item") is None:
            continue
        item = task["item"]
        # Per-task routing: a Top Priorities glyph routes that task
        # alone; legacy records inherit the previous day routes.
        prior_task_routes = list(task.get("routes") or previous_routes)
        if item not in current_by_item:
            targets = prior_task_routes
        else:
            current_task_routes = list(current_by_item[item].get("routes") or routes)
            targets = [r for r in prior_task_routes if r not in current_task_routes]
        uid = f"planner-{d.isoformat()}-task-{item}@boox-planner-sync"
        for route in targets:
            key = (route, "task", uid)
            if key in seen:
                continue
            seen.add(key)
            records.append(
                {
                    "route": route,
                    "kind": "task",
                    "uid": uid,
                    "item": item,
                    "date": d.isoformat(),
                    "sequence": sequence,
                }
            )
    return removed, added, records


def _get_page_map(doc: pymupdf.Document, state: State) -> tuple[PageMap, dict]:
    """(page map, planner profile) for *doc*, cached in *state*.

    Both are keyed by the template fingerprint, so a hot-swapped
    variant/year is re-derived from its own printed pages while an
    unchanged template reuses the cache. Storing a map for a new
    fingerprint clears the previous template's profile (state.py);
    the fresh profile is derived and stored here.
    """
    fingerprint = planner_fingerprint(doc)
    page_map = state.cached_page_map(fingerprint)
    if page_map is None:
        page_map = derive_page_map(doc)
        state.store_page_map(page_map)
    profile = state.cached_profile(fingerprint)
    if profile is None:
        profile = derive_planner_profile(doc, page_map)
        state.store_profile(profile)
    return page_map, profile


def _resolve_section_routes(
    schedule_kinds, notes_kinds, reflect_kinds, kinds, force_work=False, schedule_override=None
):
    """(routes, section_routes, work_kinds, reason) for one day.

    Schedule margin glyph routes the event; notes page glyph routes
    the notes section (default: inherit schedule); reflect routes
    personal unless a circled-X is drawn on the reflect page itself
    -- the explicit override. A day-level glyph never sends reflect
    to work, and reflect-personal does not add a personal event copy
    to a work day (it is simply excluded from the work extract).
    """
    schedule = resolve_routes(schedule_kinds, ["day"])
    schedule_routes = list(schedule_override) if schedule_override else schedule["routes"]
    # Mixed per-bracket day: notes do not inherit work from one
    # bracket; they stay personal unless their own glyph says so.
    notes_default = list(schedule_routes) if len(schedule_routes) == 1 else ["personal"]
    notes_routes = explicit_glyph_routes(notes_kinds) or notes_default
    if force_work:
        # Dedicated (e.g. customer) planner: schedule+notes are work
        # without needing a circled-X. Reflect keeps its guardrail:
        # personal unless circled-X on the reflect page itself.
        schedule_routes = ["work"]
        notes_routes = ["work"]
    reflect_routes = explicit_glyph_routes(reflect_kinds) or ["personal"]
    wanted = set(schedule_routes) | set(notes_routes)
    if "work" in reflect_routes:
        wanted.add("work")
    routes = [r for r in ("personal", "work") if r in wanted]
    work_kinds = []
    for kind in kinds:
        if kind == "day" and "work" in schedule_routes:
            work_kinds.append(kind)
        elif kind == "notes" and "work" in notes_routes:
            work_kinds.append(kind)
        elif kind in ("reflect", "journal") and "work" in reflect_routes:
            work_kinds.append(kind)
    reason = "planner route override: all -> work" if force_work else schedule["reason"]
    if schedule_override and not force_work:
        reason += "; per-bracket routing: " + "+".join(schedule_routes)
    if explicit_glyph_routes(notes_kinds):
        reason += f"; notes glyph -> {'+'.join(notes_routes)}"
    if "work" in reflect_routes:
        reason += "; reflect glyph on reflect page -> work (explicit override)"
    elif "work" in routes and any(k in ("reflect", "journal") for k in kinds):
        reason += "; work extract excludes reflect/journal pages"
    section_routes = {
        "schedule": schedule_routes,
        "notes": notes_routes,
        "reflect": reflect_routes,
    }
    return routes, section_routes, work_kinds, reason


def _apply_task_routes(tasks: list[dict], schedule_routes: list[str]) -> list[dict]:
    """Stamp each task's routes: its own Top Priorities glyph wins,
    otherwise it inherits the schedule route."""
    for task in tasks:
        explicit = explicit_glyph_routes(task.get("glyphs") or [])
        inherit = list(schedule_routes) if len(schedule_routes) == 1 else ["personal"]
        task["routes"] = explicit or inherit
    return tasks


def _page_routing_kinds(doc, day_pages, kind: str) -> list[str]:
    """Routing glyph kinds drawn on the day's *kind* page (notes/reflect)."""
    for info in day_pages:
        if info.kind == kind:
            page = doc[info.page]
            return routing_glyph_kinds(stroke_rects(page), stroke_polylines(page))
    return []


def _page_has_ink(page, sig=None) -> bool:
    """True when a page carries actual ink, not merely an annotation.

    A touched-but-blank page (empty Ink annotation, annotation
    metadata/content change, ink added and erased leaving an empty
    carrier) has zero ink vertices and must not create an entry.
    BOOX ink is Stamp annotations with no /Vertices, so a Stamp
    carrier counts even when its appearance stream yields no
    recovered points. Shape annotations (Square/Circle/Polygon/
    PolyLine/Line, e.g. a boxed date range) likewise carry their
    geometry in the rect, not vertices. Empty Ink and Text carriers
    do not count.
    """
    if sig is not None and sig.ink_points > 0:
        return True
    if any(stroke_polylines(page)):
        return True
    shape_types = {"Stamp", "Square", "Circle", "Polygon", "PolyLine", "Line"}
    return any((annot.type or (None, ""))[1] in shape_types for annot in page.annots() or [])


def _baseline_day_info(
    base_doc, page_map, baseline_sigs, actions_map, force_work=False, fallback_rows=None
) -> dict:
    """Previous route/events/tasks per date from an explicit baseline PDF.

    Only used when state has no record for a day (e.g. process called
    with --baseline on a fresh state): without it a glyph erased
    against that baseline could create the new route but never cancel
    the old one. Days with no ink in the baseline are omitted -- no
    event was ever emitted for them.
    """
    info: dict[str, dict] = {}
    dates = sorted({info_.date for info_ in page_map.pages.values() if info_.date})
    for d in dates:
        day_pages = page_map.by_date(d)
        ink = sum(baseline_sigs[p.page].ink_points for p in day_pages)
        if ink <= 0:
            continue
        kinds = [p.kind for p in day_pages if baseline_sigs[p.page].ink_points > 0]
        glyphs, tasks = [], []
        day_page = next((p for p in day_pages if p.kind == "day"), None)
        if day_page is not None:
            page = base_doc[day_page.page]
            rows = parse_time_labels(page, fallback=fallback_rows)
            glyphs = page_glyphs(page, rows)
            tasks = task_records(stroke_rects(page), glyphs, derive_zones(page, "day"), actions_map)
        timed_glyphs = [
            g
            for g in glyphs
            if g.row is not None
            and (
                (g.end_row is not None and actions_map.get(g.kind) == "block-time")
                or actions_map.get(g.kind) == "attach-existing"
            )
        ]
        per_glyph, schedule_override = _timed_glyph_routes(glyphs, timed_glyphs, force_work)
        routes, section_routes, _work_kinds, _reason = _resolve_section_routes(
            [g.kind for g in glyphs if g.zone != "top-priorities"],
            _page_routing_kinds(base_doc, day_pages, "notes"),
            _page_routing_kinds(base_doc, day_pages, "reflect"),
            kinds,
            force_work=force_work,
            schedule_override=schedule_override,
        )
        _apply_task_routes(tasks, section_routes["schedule"])
        timed_specs = []
        for g in glyphs:
            if g.row is None:
                continue
            glyph_routes = (per_glyph or {}).get(id(g), section_routes["schedule"])
            if g.end_row is not None and actions_map.get(g.kind) == "block-time":
                timed_specs.append(
                    {
                        "uid": block_event_uid(d, g.row.hour, g.row.minute),
                        "summary": f"Planner block - {d.isoformat()}",
                        "start": (g.row.hour, g.row.minute),
                        "end": (g.end_row.hour, g.end_row.minute),
                        "routes": list(glyph_routes),
                    }
                )
            elif actions_map.get(g.kind) == "attach-existing":
                timed_specs.append(
                    {
                        "uid": attach_event_uid(d, g.row.hour, g.row.minute),
                        "summary": f"Planner attach-existing - {d.isoformat()}",
                        "start": (g.row.hour, g.row.minute),
                        "end": (g.row.hour + 1, g.row.minute),
                        "routes": list(glyph_routes),
                    }
                )
        events = _current_events(d, routes, timed_specs)
        info[d.isoformat()] = {
            "routes": routes,
            "section_routes": section_routes,
            "events": events,
            "tasks": tasks,
            "ink_points": ink,
            "sequence": 0,
        }
    return info


def process(
    new_pdf: Path,
    out_dir: Path,
    state: State,
    baseline_pdf: Path | None = None,
    extract_base_url: str | None = None,
    ocr_fn: OcrFn | None = None,
    ocr_cmd: str | None = None,
    ocr_enabled: bool | None = None,
    glyph_ocr: str | None = None,
    glyph_actions: str | dict | None = None,
    imap_config: ImapConfig | None = None,
    imap_factory=None,
    today: date | None = None,
    force_work: bool = False,
    output_prefix: str | None = None,
    planner_name: str | None = None,
    allow_backfill: bool = False,
    max_days_per_run: int = DEFAULT_MAX_DAYS_PER_RUN,
    defer_note_ocr: bool = False,
) -> RunResult:
    """Process *new_pdf* against the stored baseline (or *baseline_pdf*).

    Writes extracts to ``out_dir/extracts/YYYY/MM/`` and ICS files to
    ``out_dir/ics/``, plus a ``manifest.json`` describing the run.
    With *output_prefix* (the planner stem, multi/folder mode) every
    output -- extracts, ICS, OCR, manifest -- goes under
    ``out_dir/<output_prefix>/...`` instead, so several planners
    sharing one output folder never overwrite each other; UIDs and
    SEQUENCE handling are unchanged.
    Hour blocks gated by the configured margin glyph (default plus)
    are OCR'd to ``out_dir/ocr/YYYY/MM/<date>.txt`` and into the ICS
    description; rows without the glyph are never OCR'd. Every margin
    glyph on the day page is recorded per day (manifest, state and
    DayResult) with its mapped action (``BPS_GLYPH_ACTIONS`` /
    *glyph_actions*; defaults plus=ocr-create, minus=attach-existing,
    triangle=flag-followup). Only ocr-create acts today; the other
    actions are records only. Bracketed rows are OCR'd best-effort:
    first line titles the timed block event, rest go in its
    description, failure keeps the generic summary. OCR is skipped
    entirely -- no engine calls, no crop renders, generic block
    titles, no OCR txt -- when *ocr_enabled* is False or the
    environment switches it off (``BPS_OCR=off`` or
    ``BPS_OCR_CMD=off``/``none``); glyphs, extracts, timed/session
    ICS and envelope drafts (with an empty body) still happen.
    An explicit *glyph_ocr* /
    ``BPS_GLYPH_OCR`` overrides which glyph gates OCR, as before.
    A bracket is also a session boundary: when a day has block-time
    bracket(s) and this sync touched that day's notes/reflect pages
    (still carrying ink), each bracket additionally gets a flattened
    session extract at ``extracts/YYYY/MM/YYYY-MM-DD-HHMM.pdf``
    (HHMM = bracket start) holding the day schedule page plus the
    touched notes/reflect pages. With multiple brackets the same
    touched pages are attached to every bracket's extract - the sync
    cannot tell which session a notes page belongs to. The day
    extract, all-day ICS and timed bracket ICS are unchanged.
    Sessions are exposed as ``DayResult.sessions`` /
    ``session_extract_paths`` and recorded in the manifest and state
    as ``{date, start, end, extract, pages}``.
    Hot-swap: if the template fingerprint differs from the baseline's
    (stored state, or *baseline_pdf* when given) the new planner is a
    different variant/year and its pages are not diffed against the
    old file page-by-page -- a page-count change is expected, not an
    error. By default the new template is adopted as baseline and
    ink already in it is suppressed (historical ink is never emailed
    on registration/swap); only explicit *allow_backfill* emits it
    as a catch-up. Either way a run emitting more than
    *max_days_per_run* distinct days aborts with FloodGuardError
    before emitting anything, leaving the baseline unadvanced.
    ``RunResult.swapped`` flags the run, and the new file's
    auto-derived profile (``RunResult.profile``) is recorded in the
    manifest and state on every run.
    Advances state only on success.
    """
    if max_days_per_run < 1:
        raise ValueError("max_days_per_run must be >= 1")
    today = today or date.today()
    ocr_off = ocr_enabled is False or ocr_disabled(cmd=ocr_cmd)
    _given_ocr_fn = ocr_fn
    if ocr_off:
        ocr_fn = None  # never invoked; every OCR site checks ocr_off
    elif ocr_fn is None and ocr_cmd is not None:
        ocr_fn = ocr_fn_for_cmd(ocr_cmd)
    # Explicit BPS_NOTES_OCR=on is an opt-in to notes-section +
    # Top Priorities OCR into the email; it overrides a global
    # BPS_OCR=off for those two sections only (bracket/plus OCR
    # stays off). Without it, BPS_OCR=off silently ate the notes.
    from .notes_ocr import notes_ocr_mode as _notes_mode_early
    notes_ocr_on = _notes_mode_early() == "on"
    if not ocr_off:
        notes_ocr_fn = ocr_fn
    elif notes_ocr_on:
        notes_ocr_fn = _given_ocr_fn or ocr_fn_for_cmd(
            ocr_cmd, force=True)
    else:
        notes_ocr_fn = None
    actions_map = (
        parse_glyph_actions(glyph_actions)
        if glyph_actions is not None
        else configured_glyph_actions()
    )
    explicit_ocr = glyph_ocr if glyph_ocr is not None else (os.environ.get("BPS_GLYPH_OCR") or None)
    actions_map, ocr_glyph = resolve_glyph_actions(actions_map, explicit_ocr)
    out_dir = Path(out_dir)
    prefix = (output_prefix or "").strip("/")
    if prefix and ("/" in prefix or prefix in (".", "..")):
        raise ValueError("output_prefix must be a single folder name")
    root = Path(prefix) if prefix else Path(".")
    # Duplicates are allowed and a date alone is not a unique
    # identifier: distinct outputs in this run wanting the same
    # extract/ICS filename get Windows-style " (1)", " (2)"
    # suffixes instead of overwriting each other. Revisions in a
    # later run overwrite their own previous output as before.
    taken_outputs: set[Path] = set()

    def claim(rel: Path) -> Path:
        return unique_output_path(rel, taken_outputs)

    # Hard rule: a planner filename containing AMPM/ampm is a
    # 12-hour planner -- summaries/titles/records use 12-hour
    # display, never 24-hour. (ICS SUMMARYs already do; session
    # records switch below. Filenames/UIDs keep HHMM identity.)
    ampm = "ampm" in f"{planner_name or Path(new_pdf).name} {prefix}".lower()
    doc = pymupdf.open(new_pdf)
    try:
        # Capture the previous profile before _get_page_map adopts
        # the new template into state (for the swap history record).
        previous_profile = state.profile
        page_map, profile = _get_page_map(doc, state)
        fallback_rows = hour_rows_from_map(profile.get("hour_rows"))
        new_sigs = document_signatures(doc)

        baseline_sigs = state.baseline_signatures()
        baseline_day_info: dict = {}
        # The baseline's own fingerprint, not the adopted page map's:
        # after a failed swap run the in-memory map already describes
        # the new template, but the baseline still belongs to the old.
        baseline_fingerprint = state.baseline_fingerprint
        if baseline_pdf is not None:
            with pymupdf.open(baseline_pdf) as base_doc:
                baseline_sigs = document_signatures(base_doc)
                baseline_fingerprint = planner_fingerprint(base_doc)
                if baseline_fingerprint == page_map.fingerprint:
                    baseline_day_info = _baseline_day_info(
                        base_doc,
                        page_map,
                        baseline_sigs,
                        actions_map,
                        force_work=force_work,
                        fallback_rows=fallback_rows,
                    )
        if baseline_sigs is None:
            # First run: adopt current file as baseline, emit nothing.
            result = RunResult(
                initialized=True,
                profile=profile,
                output_prefix=prefix,
                baseline_adopted=True,
            )
            state.store_baseline(new_sigs, page_map.fingerprint)
            state.record(
                {
                    "event": "initialized",
                    "at": _now(),
                    "fingerprint": page_map.fingerprint,
                    "profile": profile,
                }
            )
            _write_manifest(out_dir, result)
            state.save()
            return result

        # A fingerprint change against an existing baseline means the
        # planner file was replaced by another variant/year: its pages
        # do not correspond to the baseline's, so diffing page-by-page
        # would emit the whole template (or crash on a page-count
        # change). A page-count mismatch alone is treated the same --
        # with a matching fingerprint it cannot happen, so it means
        # the stored baseline belongs to some other file.
        swapped = (
            baseline_fingerprint is not None and baseline_fingerprint != page_map.fingerprint
        ) or len(baseline_sigs) != len(new_sigs)
        ink_pages: set[int] = set()
        if swapped:
            # Ink already in the new file is historical. Default:
            # adopt as baseline, emit none of it (flood guard).
            # Explicit allow_backfill only: catch-up emits exactly
            # the ink-carrying pages. Ink is annotation ink (the
            # BOOX model); flattened ink cannot be told from the
            # printed template without a same-template baseline.
            ink_pages = {
                i for i, sig in enumerate(new_sigs) if _page_has_ink(doc[i], sig)
            }
            if not allow_backfill:
                suppressed_dates = {
                    page_map.pages[i].date
                    for i in ink_pages
                    if i in page_map.pages and page_map.pages[i].date is not None
                }
                result = RunResult(
                    changed=[],
                    swapped=True,
                    initialized=True,
                    profile=profile,
                    output_prefix=prefix,
                    baseline_adopted=True,
                    suppressed_historical_days=len(suppressed_dates),
                    suppressed_historical_pages=len(ink_pages),
                )
                state.data.pop("notes_index", None)
                state.store_baseline(new_sigs, page_map.fingerprint)
                state.record(
                    {
                        "event": "planner_swapped_baseline",
                        "at": _now(),
                        "previous_fingerprint": baseline_fingerprint,
                        "fingerprint": page_map.fingerprint,
                        "profile": profile,
                        "suppressed_historical_days": len(suppressed_dates),
                        "suppressed_historical_pages": len(ink_pages),
                        "backfill": False,
                    }
                )
                _write_manifest(out_dir, result)
                state.save()
                return result
            changed = sorted(ink_pages)
        else:
            changed = changed_pages(baseline_sigs, new_sigs)
        result = RunResult(changed=changed, swapped=swapped, profile=profile, output_prefix=prefix)

        by_date: dict[date, list[int]] = {}
        page_changed: list[int] = []
        for idx in changed:
            info = page_map.pages.get(idx)
            if info is None or info.kind == "other":
                result.unmapped_changed.append(idx)
                page_changed.append(idx)  # undated fallback extract, flagged
            elif info.date is None:
                page_changed.append(idx)
            else:
                by_date.setdefault(info.date, []).append(idx)

        # Flood guard, before emitting anything or mutating day
        # state: too many distinct days in one run aborts the whole
        # run. Baseline/ETag stay put, so it retries (queued) until
        # the operator explicitly raises the cap / opts into
        # backfill. Non-day pages count too: a notes-index flood is
        # still a flood. Blank touched/erased pages with no prior
        # entry emit nothing (see day loop), so they do not count.
        def _blank_no_prior_day(d: date) -> bool:
            if state.peek_day(d.isoformat()).get("sequence", -1) >= 0:
                return False
            if d.isoformat() in baseline_day_info:
                return False
            return not any(
                _page_has_ink(doc[p.page], new_sigs[p.page]) for p in page_map.by_date(d)
            )

        emit_units = sum(1 for d in by_date if not _blank_no_prior_day(d)) + sum(
            1 for idx in page_changed if _page_has_ink(doc[idx], new_sigs[idx])
        )
        if emit_units > max_days_per_run:
            raise FloodGuardError(emit_units, max_days_per_run)
        if swapped:
            # Page-number-keyed records describe the old template's
            # pages; date-keyed state (days, ranges) carries over.
            state.data.pop("notes_index", None)
            state.record(
                {
                    "event": "planner_swapped",
                    "at": _now(),
                    "previous_fingerprint": baseline_fingerprint,
                    "fingerprint": page_map.fingerprint,
                    "previous_profile": (
                        previous_profile
                        if baseline_pdf is None
                        and previous_profile is not None
                        and previous_profile.get("fingerprint") == baseline_fingerprint
                        else None
                    ),
                    "profile": profile,
                    "ink_pages": [p + 1 for p in changed],
                    "backfill": True,
                }
            )

        for d in sorted(by_date):
            # Extract contains ALL of the day's mapped pages that carry ink
            # now (day+notes+reflect), not only the ones changed this run,
            # so the calendar attachment always shows the full day.
            day_pages = page_map.by_date(d)
            ink_now = sum(new_sigs[p.page].ink_points for p in day_pages)
            # On a swap the baseline pages are a different template:
            # their ink totals (and the erasure guard below) must not
            # suppress catch-up ink already in the new file. The
            # per-day SEQUENCE still carries over, so the calendar
            # event is updated, not duplicated.
            ink_before = 0 if swapped else sum(baseline_sigs[p.page].ink_points for p in day_pages)
            day_state = state.day(d.isoformat())

            gained = swapped or any(
                new_sigs[p.page].ink_points > baseline_sigs[p.page].ink_points for p in day_pages
            )
            # Negative revision: ink decreased but some remains. That
            # is an edit (possibly a routing glyph erased), not a
            # delete: fall through and reprocess, cancelling the old
            # route below if routing changed. Only erasing ALL ink
            # keeps the existing entry untouched.
            erasure_revision = not gained and ink_now < max(ink_before, day_state["ink_points"])
            has_ink_now = any(_page_has_ink(doc[p.page], new_sigs[p.page]) for p in day_pages)
            if not has_ink_now:
                # Blank touched/erased day: zero ink creates no new
                # entry. A revision/cancel path exists only when a
                # prior entry was actually emitted (state SEQUENCE,
                # or an explicit baseline assumed emitted); ink that
                # was merely adopted as baseline was never emitted,
                # so erasing it is a silent no-op, not a conflict.
                prior_entry = (
                    day_state.get("sequence", -1) >= 0 or d.isoformat() in baseline_day_info
                )
                if not prior_entry:
                    state.record(
                        {
                            "event": "blank_touched_ignored",
                            "date": d.isoformat(),
                            "pages": [p + 1 for p in by_date[d]],
                            "at": _now(),
                        }
                    )
                    continue
                # All ink erased: never delete the existing entry.
                prior_source = (
                    day_state
                    if day_state.get("sequence", -1) >= 0
                    else baseline_day_info.get(d.isoformat(), {})
                )
                result.days.append(
                    DayResult(
                        date=d,
                        pages=[],
                        kinds=[],
                        extract_path=None,
                        ics_path=None,
                        sequence=day_state["sequence"],
                        skipped_erasure=True,
                        routes=list(prior_source.get("routes") or ["personal"]),
                        previous_routes=list(prior_source.get("routes") or []),
                        event_uids=[e["uid"] for e in _prior_events(prior_source, d)],
                        erasure_revision=True,
                        conflict=(
                            "all-ink-erased-entry-kept: full-ink rule keeps the "
                            "existing entry; delete it manually if intended"
                        ),
                        output_prefix=prefix,
                    )
                )
                state.record(
                    {
                        "event": "skipped_erasure",
                        "date": d.isoformat(),
                        "conflict": "all-ink-erased-entry-kept",
                        "at": _now(),
                    }
                )
                continue

            if swapped:
                # Exactly the day's ink-carrying pages in the new
                # file, including ink with no vertices (rect/stamp).
                include = [p for p in day_pages if p.page in ink_pages]
            else:
                # Only ink-carrying pages: a blank touched sibling
                # page is not extract material. has_ink_now above
                # guarantees this is non-empty.
                include = [
                    p for p in day_pages if _page_has_ink(doc[p.page], new_sigs[p.page])
                ]
            kinds = [p.kind for p in include]
            page_numbers = [p.page for p in include]

            extract_rel = claim(root / "extracts" / f"{d:%Y}" / f"{d:%m}" / f"{d}.pdf")
            extract_path = build_extract(doc, page_numbers, out_dir / extract_rel)

            # Margin glyphs on the schedule day page: record every
            # glyph's mapped action; only the ocr-create glyph gates
            # OCR. Best-effort: unavailable OCR yields no txt, never
            # a failed run.
            ocr_lines: list[str] = []
            notes_md = notes_html = ""
            reflect_md = reflect_html = ""
            ocr_path: Path | None = None
            glyph_records: list[dict] = []
            envelope_reports: list[dict] = []
            resend_reports: list[dict] = []
            _resend_glyphs = []
            checkbox_reports: list[dict] = []
            ocr_reports: list[dict] = []
            email_addresses: list[dict] = []
            tasks: list[dict] = []
            glyphs = []
            blocks = []  # (glyph, ocr_lines) per block-time glyph, any kind
            attach_glyphs = []
            draft_glyphs = []
            day_page = next((p for p in day_pages if p.kind == "day"), None)
            if day_page is not None:
                page = doc[day_page.page]
                rows = parse_time_labels(page, fallback=fallback_rows)
                glyphs = page_glyphs(page, rows)
                day_zones = derive_zones(page, "day")
                # Envelopes claim their strokes first: their outline/flap
                # strokes would otherwise read as minus/square/triangle.
                # Printed checkbox rects excluded: a tick/X in a Top
                # Priorities box is never an email glyph.
                draft_glyphs = page_envelopes(
                    page, rows,
                    exclude_rects=[t.checkbox_rect for t in day_zones.tasks])
                for _g in draft_glyphs:
                    if _g.extent is not None:
                        _g.zone = day_zones.zone_of_rect(_g.extent)
                if draft_glyphs:
                    claimed = [r for g in draft_glyphs for r in g.rects]
                    glyphs = [
                        g
                        for g in glyphs
                        if not any(r.intersects(c) for r in g.rects for c in claimed)
                    ] + draft_glyphs
                # Resend glyph (report-only default): claim its
                # strokes so a return-arrow shaft is not also a minus.
                if resend_mode() != "off":
                    _resend = page_resend_glyphs(
                        page, rows, choice=resend_glyph_choice(),
                        exclude_rects=[t.checkbox_rect for t in day_zones.tasks])
                    if _resend:
                        for _g in _resend:
                            if _g.extent is not None:
                                _g.zone = day_zones.zone_of_rect(_g.extent)
                        _resend_glyphs = _resend
                        resend_reports = resend_report(
                            _resend, mode=resend_mode(), date_iso=d.isoformat())
                        claimed = [r for g in _resend for r in g.rects]
                        glyphs = [
                            g for g in glyphs
                            if not any(r.intersects(c) for r in g.rects
                                       for c in claimed)
                        ]
                glyph_records = glyph_action_records(glyphs, actions_map)
                tasks = task_records(
                    stroke_rects(page), glyphs, day_zones, actions_map
                )
                # Checkbox evaluation report (printed + hand-drawn),
                # independent of the checklist sync gate.
                _rects, _lines = stroke_rects(page), stroke_polylines(page)
                _slots = planner_slots(d, page, day_page.page + 1, day_zones,
                                       rects=_rects, polylines=_lines)
                _states = classify_slots(_slots, _rects, polylines=_lines)
                checkbox_reports = checkbox_report(
                    _slots, _states, _rects, _lines)
                # Item text OCR per checkbox row, for the work-email
                # checklist section (and manifest). Best-effort.
                if checkbox_reports and notes_ocr_fn is not None:
                    _by_uid = {sl.task_uid: sl for sl in _slots}
                    for _rec in checkbox_reports:
                        _slot = _by_uid.get(_rec.get("task_uid"))
                        if _slot is not None:
                            try:
                                _leading, _union = leading_plus_or_t(
                                    _slot, _rects, _lines)
                                _exclude = _slot.checkbox
                                if _union is not None:
                                    _exclude = pymupdf.Rect(
                                        min(_slot.checkbox.x0, _union.x0),
                                        min(_slot.checkbox.y0, _union.y0),
                                        _union.x1 + 1,
                                        max(_slot.checkbox.y1, _union.y1))
                                _res = ocr_ink_rect_result(
                                    page, _slot.row, notes_ocr_fn,
                                    exclude=_exclude,
                                    only=[_rects[i] for i in
                                          row_ink_indices(
                                              _slot, _rects, _lines,
                                              _slots)])
                                _rec["text"] = apply_leading_glyph(
                                    ((_res.text if _res else None)
                                     or "").strip(),
                                    _leading) or None
                                if _res is not None:
                                    _rec["ocr_confidence"] = _res.confidence
                                    ocr_reports.append(_res.report(
                                        f"top-priorities slot "
                                        f"{_rec.get('slot')}"))
                            except Exception:
                                _rec["text"] = None
                # Action-keyed, kind-agnostic: any glyph mapped to
                # attach-existing / email-draft behaves the same.
                attach_glyphs = [
                    g
                    for g in glyphs
                    if g.row is not None and actions_map.get(g.kind) == "attach-existing"
                ]
                draft_glyphs = [
                    g
                    for g in glyphs
                    if g.row is not None and actions_map.get(g.kind) == "email-draft"
                ]
                blocks = [
                    (
                        g,
                        []
                        if ocr_off
                        else ocr_bracket_rows(page, rows, g.row, g.end_row, ocr_fn=ocr_fn),
                    )
                    for g in glyphs
                    if g.end_row is not None and actions_map.get(g.kind) == "block-time"
                ]
                if ocr_glyph is not None and not ocr_off:
                    entries = ocr_page(
                        page, glyph_kind=ocr_glyph, ocr_fn=ocr_fn, rows=rows, glyphs=glyphs
                    )
                    ocr_lines = [e.line for e in entries if e.line]
                    from .ocr import is_low_confidence as _low
                    ocr_reports += [
                        {"context": f"schedule {e.row.display}",
                         "text": e.text, "confidence": e.confidence,
                         "raw_confidence": e.raw_confidence,
                         "alternatives": e.alternatives,
                         "tokens": e.tokens,
                         "weakest_token": e.weakest_token,
                         "low_confidence": _low(e.confidence,
                                                e.weakest_token)}
                        for e in entries if e.text
                        and (e.confidence is not None
                             or e.weakest_token)]
                if notes_ocr_fn is not None or not ocr_off:
                    from .notes_ocr import notes_markdown as _notes_md
                    from .notes_ocr import notes_ocr_mode as _notes_mode
                    if _notes_mode() != "off":
                        notes_md, notes_html = _notes_md(
                            page, derive_zones(page, "day"),
                            ocr_fn=notes_ocr_fn, reports=ocr_reports)
                        # Reflect page OCR as its own section (never
                        # merged into notes; email gates it by route).
                        from .notes_ocr import reflect_markdown as _refl_md
                        for _rp in include:
                            if _rp.kind in ("reflect", "journal"):
                                _rmd, _rhtml = _refl_md(
                                    doc[_rp.page], ocr_fn=notes_ocr_fn,
                                    reports=ocr_reports)
                                if _rmd:
                                    reflect_md = (
                                        reflect_md + "\n" + _rmd
                                    ).strip()
                                    reflect_html += _rhtml
            # Email addresses from OCR text (report-only, never sent
            # to): two-line wraps joined, domain fuzzy-corrected.
            email_addresses = recognize_addresses(
                list(ocr_lines) + notes_md.splitlines())
            if draft_glyphs and envelope_mode() != "off":
                nearby = {}
                if day_page is not None and not ocr_off:
                    for g in draft_glyphs:
                        try:
                            nearby[id(g)] = ocr_row(doc[day_page.page], g.row,
                                                    ocr_fn) or None
                        except Exception:
                            nearby[id(g)] = None
                envelope_reports = envelope_report(
                    draft_glyphs, nearby, mode=envelope_mode())

            # True per-page provenance: the extract's provenance is
            # the pages actually in it. A notes-only extract is
            # provenanced to the notes page (link-target), never
            # claimed as the schedule day page it does not contain.
            page_prov_objs = [page_provenance(p, today) for p in include]
            page_provs = [prov.record() for prov in page_prov_objs]
            day_prov = page_prov_objs[0] if page_prov_objs else dated(d, "printed-date")
            # Glyph/task records live on the schedule page itself.
            schedule_prov = dated(
                d, "printed-date", page=day_page.page if day_page else None, kind="day"
            )
            for rec in glyph_records + tasks:
                rec.setdefault("date", d.isoformat())
                rec.setdefault("provenance", schedule_prov.record())
            timed_glyphs = [g for g, _lines in blocks] + list(attach_glyphs)
            per_glyph, schedule_override = _timed_glyph_routes(glyphs, timed_glyphs, force_work)
            _routes, section_routes, _work_kinds, _reason = _resolve_section_routes(
                [g.kind for g in glyphs if g.zone != "top-priorities"] if day_page else [],
                _page_routing_kinds(doc, day_pages, "notes"),
                _page_routing_kinds(doc, day_pages, "reflect"),
                kinds,
                force_work=force_work,
                schedule_override=schedule_override,
            )

            def _glyph_routes(g, _per=per_glyph, _sched=section_routes["schedule"]):
                return (_per or {}).get(id(g), _sched)

            # Glyph transcription tags per route. A glyph inside a
            # bracket span follows that bracket's route(s), so a
            # personal appointment's glyphs never leak into the work
            # copy (and vice versa); other schedule glyphs follow
            # the schedule section, Top Priorities glyphs the tasks
            # section. Brackets themselves never tag.
            def _tag_routes(g, _section=section_routes, _all=_routes,
                            _timed=timed_glyphs):
                if g.zone == "top-priorities":
                    return _section.get("tasks") or _all
                if g.row is not None:
                    minute = g.row.hour * 60 + g.row.minute
                    containing = [
                        t for t in _timed
                        if t.row is not None
                        and t.row.hour * 60 + t.row.minute <= minute
                        < ((t.end_row.hour * 60 + t.end_row.minute)
                           if t.end_row is not None
                           else t.row.hour * 60 + t.row.minute + 60)
                    ]
                    if containing:
                        routes = []
                        for t in containing:
                            for r in _glyph_routes(t):
                                if r not in routes:
                                    routes.append(r)
                        return routes
                return _section["schedule"]

            def _tag_record(g):
                record = {"glyph": g.kind, "zone": g.zone}
                if g.row is not None:
                    record["hour"] = g.row.display
                if g.item_index is not None:
                    record["item"] = g.item_index
                if g.item_end_index is not None and g.line_span > 1:
                    record["item_end"] = g.item_end_index
                return record

            _tagged = [
                (g, glyph_tag(_tag_record(g)), _tag_routes(g))
                for g in [*glyphs, *_resend_glyphs]
            ]
            _tagged = [(g, tag, r) for g, tag, r in _tagged if tag is not None]
            glyph_tags = {
                route: [tag for _g, tag, routes in _tagged if route in routes]
                for route in _routes
            }
            all_glyph_tags = [tag for _g, tag, _r in _tagged]
            if ocr_lines or all_glyph_tags:
                ocr_path = out_dir / claim(root / "ocr" / f"{d:%Y}" / f"{d:%m}" / f"{d}.txt")
                ocr_path.parent.mkdir(parents=True, exist_ok=True)
                _ocr_text = list(ocr_lines)
                if all_glyph_tags:
                    _ocr_text += ([""] if _ocr_text else []) + ["Glyphs:", *all_glyph_tags]
                ocr_path.write_text("\n".join(_ocr_text) + "\n")

            _apply_task_routes(tasks, section_routes["schedule"])
            section_routes["tasks"] = sorted(
                {r for t in tasks for r in t.get("routes", [])},
                key=lambda r: ("personal", "work").index(r),
            )
            routing = {
                "routes": _routes,
                "reason": _reason,
                "work_safe_kinds": _work_kinds,
            }
            # Retroactive routing: compare against the previous emit
            # (state, or the explicit baseline PDF on a fresh state)
            # BEFORE overwriting day_state below.
            prior = (
                day_state
                if day_state.get("sequence", -1) >= 0
                else baseline_day_info.get(d.isoformat(), {})
            )
            previous_routes = list(prior.get("routes") or [])
            prior_events = _prior_events(prior, d) if prior else []
            prior_tasks = list(prior.get("tasks") or [])
            timed_specs = [
                {
                    "uid": block_event_uid(d, g.row.hour, g.row.minute),
                    "summary": bracket_lines[0]
                    if bracket_lines
                    else f"Planner block - {d.isoformat()}",
                    "start": (g.row.hour, g.row.minute),
                    "end": (g.end_row.hour, g.end_row.minute),
                    "routes": list(_glyph_routes(g)),
                }
                for g, bracket_lines in blocks
            ] + [
                {
                    "uid": attach_event_uid(d, g.row.hour, g.row.minute),
                    "summary": f"Planner attach-existing - {d.isoformat()}",
                    "start": (g.row.hour, g.row.minute),
                    "end": (g.row.hour + 1, g.row.minute),
                    "routes": list(_glyph_routes(g)),
                }
                for g in attach_glyphs
            ]
            if _resend_glyphs:
                # Hierarchy: glyph inside a nested appointment also
                # counts for every outer appointment containing it.
                resend_reports = resend_report(
                    _resend_glyphs, mode=resend_mode(),
                    date_iso=d.isoformat(), blocks=timed_specs)
            current_events = _current_events(d, _routes, timed_specs)
            # Timed UID actually emitted per glyph+route (work copy
            # suffixed when the base UID spans both routes).
            _timed_span: dict[str, set[str]] = {}
            for _spec in timed_specs:
                _timed_span.setdefault(_spec["uid"], set()).update(_spec["routes"])

            def _timed_uid(base_uid: str, route: str, _span=_timed_span) -> str:
                if route == "work" and "personal" in _span.get(base_uid, set()):
                    return work_variant_uid(base_uid)
                return base_uid

            # Per-route provenance: personal copy = full extract,
            # work copy = work-safe pages only (notes-only work copy
            # is provenanced to the notes page).
            route_prov_objs = {}
            for _route in _routes:
                if _route == "work":
                    _objs = [
                        prov
                        for info, prov in zip(include, page_prov_objs, strict=True)
                        if info.kind in _work_kinds
                    ]
                else:
                    _objs = page_prov_objs
                route_prov_objs[_route] = _objs[0] if _objs else day_prov
            removed_routes, added_routes, cancellations = _cancellations(
                d,
                previous_routes,
                routing["routes"],
                prior_events,
                current_events,
                prior_tasks,
                tasks,
                day_state["sequence"] + 1,
            )
            if removed_routes:
                moved = "+".join(previous_routes) + "->" + "+".join(routing["routes"])
                routing = {**routing, "reason": routing["reason"] + f"; route moved {moved}"}
            work_extract_path = None
            if "work" in routing["routes"] and routing["work_safe_kinds"]:
                safe_pages = [p.page for p in include if p.kind in routing["work_safe_kinds"]]
                # Mixed day: mask personal-routed bracket rows out of
                # the work extract -- the whole day page would leak
                # the unmarked bracket's writing to work.
                masks: dict[int, list] = {}
                if day_page is not None and per_glyph:
                    zones = derive_zones(doc[day_page.page], "day")
                    priorities = next((z for z in zones.zones if z.name == "top-priorities"), None)
                    col_x1 = priorities.rect.x0 if priorities is not None else 170.0
                    for g in timed_glyphs:
                        if "work" not in _glyph_routes(g):
                            end_y = (
                                g.end_row.center_y
                                if g.end_row is not None
                                else g.row.center_y + g.row.spacing
                            )
                            masks.setdefault(day_page.page, []).append(
                                pymupdf.Rect(
                                    0,
                                    g.row.center_y - 0.6 * g.row.spacing,
                                    col_x1,
                                    end_y - 0.4 * g.row.spacing,
                                )
                            )
                if safe_pages == page_numbers and not masks:
                    work_extract_path = extract_path
                elif safe_pages:
                    work_rel = claim(root / "extracts" / f"{d:%Y}" / f"{d:%m}" / f"{d}-work.pdf")
                    work_extract_path = build_extract(
                        doc, safe_pages, out_dir / work_rel, redactions=masks or None
                    )
            day_state["routes"] = routing["routes"]
            day_state["route_reason"] = routing["reason"]
            day_state["sequence"] += 1
            day_state["ink_points"] = ink_now
            day_state["extract"] = str(extract_rel)
            day_state["glyph_actions"] = glyph_records
            day_state["glyph_tags"] = glyph_tags
            day_state["tasks"] = tasks
            day_state["events"] = current_events
            day_state["section_routes"] = section_routes
            day_state["previous_routes"] = previous_routes
            day_state["removed_routes"] = removed_routes
            day_state["cancellations"] = cancellations
            reflect_secs: list[dict] = []
            reflect_prov = day_prov
            for _p in day_pages:
                if _p.kind == "reflect" and (
                    new_sigs[_p.page].ink_points > 0 or _p.page in ink_pages
                ):
                    reflect_secs = reflect_records(doc[_p.page])
                    reflect_prov = page_provenance(_p, today)
            day_state["reflect_sections"] = reflect_secs
            for rec in reflect_secs:
                rec.setdefault("date", d.isoformat())
                rec.setdefault("provenance", reflect_prov.record())
            day_state["provenance"] = day_prov.record()
            day_state["page_provenance"] = page_provs
            day_state["route_provenance"] = {
                route: prov.record() for route, prov in route_prov_objs.items()
            }
            day_state["route_event_uids"] = {
                route: route_event_uid(d, route, _routes) for route in _routes
            }
            url = extract_url(extract_base_url, extract_rel)
            # One all-day ICS per route copy: split copies differ in
            # UID, kinds, extract and provenance, so they cannot
            # share one file (adapters/email pick their route's).
            route_ics_paths: dict[str, Path] = {}
            for route in _routes:
                if route == "work":
                    route_kinds = list(_work_kinds) or kinds
                    route_extract_name = (
                        work_extract_path.name if work_extract_path else extract_rel.name
                    )
                    route_url = url if work_extract_path == extract_path else None
                    route_ocr: list[str] = []
                    ics_name = f"{d}-work.ics" if "personal" in _routes else f"{d}.ics"
                else:
                    route_kinds = kinds
                    route_extract_name = extract_rel.name
                    route_url = url
                    route_ocr = ocr_lines
                    ics_name = f"{d}.ics"
                route_path = out_dir / claim(root / "ics" / ics_name)
                route_path.parent.mkdir(parents=True, exist_ok=True)
                route_path.write_text(
                    build_ics(
                        d,
                        day_state["sequence"],
                        route_extract_name,
                        route_kinds,
                        extract_url=route_url,
                        ocr_lines=route_ocr,
                        provenance=route_prov_objs[route],
                        uid=route_event_uid(d, route, _routes),
                        glyph_lines=glyph_tags.get(route),
                    )
                )
                route_ics_paths[route] = route_path
            ics_path = route_ics_paths.get("personal") or route_ics_paths[_routes[0]]
            timed_ics_paths = []
            timed_ics_routes: dict[str, list[str]] = {}
            # Session extract names are claimed up front (duplicate
            # brackets at the same start time get " (1)" etc.) so the
            # timed ICS below references the actual session filename.
            session_rels = [
                claim(
                    root
                    / "extracts"
                    / f"{d:%Y}"
                    / f"{d:%m}"
                    / f"{d}-{g.row.hour:02d}{g.row.minute:02d}.pdf"
                )
                for g, _lines in blocks
            ]
            for (g, bracket_lines), session_rel in zip(blocks, session_rels, strict=True):
                base_uid = block_event_uid(d, g.row.hour, g.row.minute)
                for route in _glyph_routes(g):
                    uid = _timed_uid(base_uid, route)
                    suffix = "-work" if uid != base_uid else ""
                    tp = out_dir / claim(
                        root / "ics" / f"{d}-{g.row.hour:02d}{g.row.minute:02d}{suffix}.ics"
                    )
                    tp.write_text(
                        build_block_ics(
                            d,
                            g.row.hour,
                            g.row.minute,
                            g.end_row.hour,
                            g.end_row.minute,
                            sequence=day_state["sequence"],
                            title=bracket_lines[0] if bracket_lines else None,
                            description_lines=bracket_lines[1:],
                            provenance=schedule_prov,
                            extract_name=session_rel.name,
                            extract_url=extract_url(extract_base_url, session_rel),
                            uid=uid,
                            glyph_lines=[
                                tag for _tg, tag, routes in _tagged
                                if route in routes and _tg.row is not None
                                and g.row.hour * 60 + g.row.minute
                                <= _tg.row.hour * 60 + _tg.row.minute
                                < g.end_row.hour * 60 + g.end_row.minute
                            ],
                        )
                    )
                    timed_ics_paths.append(tp)
                    timed_ics_routes[tp.name] = [route]
            for g in attach_glyphs:
                base_uid = attach_event_uid(d, g.row.hour, g.row.minute)
                for route in _glyph_routes(g):
                    uid = _timed_uid(base_uid, route)
                    suffix = "-work" if uid != base_uid else ""
                    tp = out_dir / claim(
                        root / "ics" / f"{d}-{g.row.hour:02d}{g.row.minute:02d}-attach{suffix}.ics"
                    )
                    tp.write_text(
                        build_attach_ics(
                            d,
                            g.row,
                            sequence=day_state["sequence"],
                            extract_name=extract_rel.name,
                            extract_url=url,
                            provenance=schedule_prov,
                            uid=uid,
                            glyph_lines=[
                                tag for _tg, tag, routes in _tagged
                                if route in routes and _tg.row is not None
                                and (_tg.row.hour, _tg.row.minute)
                                == (g.row.hour, g.row.minute)
                            ],
                        )
                    )
                    timed_ics_paths.append(tp)
                    timed_ics_routes[tp.name] = [route]
            cancellation_ics_paths = []
            for route in sorted({c["route"] for c in cancellations}):
                route_events = [
                    c for c in cancellations if c["route"] == route and c["kind"] == "event"
                ]
                if not route_events:
                    continue
                cp = out_dir / claim(root / "ics" / f"{d}-cancel-{route}.ics")
                cp.write_text(build_cancel_ics(route_events, day_state["sequence"]))
                cancellation_ics_paths.append(cp)
            # Envelope glyph: REPORT-ONLY by default (Sean 2026-12-24,
            # not activated). Draft APPEND only in BPS_ENVELOPE_MODE=
            # draft with BPS_IMAP_* configured; never sent either way.
            email_drafts_appended = 0
            if draft_glyphs and envelope_mode() == "draft":
                cfg = imap_config if imap_config is not None else ImapConfig.from_env()
                if cfg.enabled:
                    page = doc[day_page.page]
                    for g in draft_glyphs:
                        if ocr_off:
                            text = ""
                        else:
                            try:
                                text = ocr_row(page, g.row, ocr_fn)
                            except Exception:
                                text = ""
                        if append_envelope_draft(
                            cfg,
                            [text] if text else [],
                            planner_date=d,
                            row=g.row,
                            imap_factory=imap_factory,
                        ):
                            email_drafts_appended += 1

            # Session grouping: bracket(s) + notes/reflect touched in
            # this same sync -> one extract per bracket, day page plus
            # the touched notes/reflect pages (same pages for every
            # bracket). Brackets are read from the current day page, so
            # a bracket drawn in an earlier sync still bounds a session
            # whose notes arrive later; a bracket with no notes/reflect
            # touched this sync emits no session extract.
            sessions: list[SessionResult] = []
            touched_aux = [
                p.page
                for p in day_pages
                if p.kind in ("notes", "reflect")
                and p.page in by_date[d]
                and (new_sigs[p.page].ink_points > 0 or p.page in ink_pages)
            ]
            if blocks and touched_aux and day_page is not None:
                session_pages = [day_page.page, *touched_aux]
                for (g, _bracket_lines), session_rel in zip(blocks, session_rels, strict=True):
                    start = g.row.display if ampm else f"{g.row.hour:02d}:{g.row.minute:02d}"
                    sessions.append(
                        SessionResult(
                            date=d,
                            start=start,
                            end=(
                                g.end_row.display
                                if ampm
                                else f"{g.end_row.hour:02d}:{g.end_row.minute:02d}"
                            ),
                            extract_path=build_extract(doc, session_pages, out_dir / session_rel),
                            pages=list(session_pages),
                            provenance=schedule_prov.record(),
                            page_provenance=[
                                page_provenance(info, today).record()
                                for info in day_pages
                                if info.page in session_pages
                            ],
                        )
                    )
            session_records = [_session_record(s, out_dir) for s in sessions]
            if session_records:
                # Latest emitted set wins; a later sync emitting no
                # session leaves the previous extracts on record
                # (kept until a later session set replaces it).
                day_state["sessions"] = session_records

            result.days.append(
                DayResult(
                    date=d,
                    pages=page_numbers,
                    kinds=kinds,
                    extract_path=extract_path,
                    ics_path=ics_path,
                    sequence=day_state["sequence"],
                    ocr_path=ocr_path,
                    ocr_lines=ocr_lines,
                    notes_markdown=notes_md,
                    notes_html=notes_html,
                    reflect_markdown=reflect_md,
                    reflect_html=reflect_html,
                    envelope_reports=envelope_reports,
                    resend_reports=resend_reports,
                    checkbox_reports=checkbox_reports,
                    ocr_reports=ocr_reports,
                    email_addresses=email_addresses,
                    glyph_actions=glyph_records,
                    glyph_tags=glyph_tags,
                    timed_ics_paths=timed_ics_paths,
                    timed_ics_routes=timed_ics_routes,
                    ampm=ampm,
                    sessions=sessions,
                    session_extract_paths=[s.extract_path for s in sessions],
                    email_drafts_appended=email_drafts_appended,
                    tasks=tasks,
                    reflect_sections=reflect_secs,
                    provenance=day_prov.record(),
                    routes=routing["routes"],
                    route_reason=routing["reason"],
                    work_extract_path=work_extract_path,
                    work_kinds=routing["work_safe_kinds"],
                    previous_routes=previous_routes,
                    removed_routes=removed_routes,
                    added_routes=added_routes,
                    cancellations=cancellations,
                    cancellation_ics_paths=cancellation_ics_paths,
                    event_uids=[e["uid"] for e in current_events],
                    route_event_uids=dict(day_state["route_event_uids"]),
                    route_ics_paths=dict(route_ics_paths),
                    route_provenance=dict(day_state["route_provenance"]),
                    page_provenance=list(page_provs),
                    erasure_revision=erasure_revision,
                    section_routes=section_routes,
                    output_prefix=prefix,
                )
            )
            state.record(
                {
                    "event": "extract",
                    "date": d.isoformat(),
                    "uid": event_uid(d),
                    "route_event_uids": dict(day_state["route_event_uids"]),
                    "route_provenance": dict(day_state["route_provenance"]),
                    "sequence": day_state["sequence"],
                    "pages": [p + 1 for p in page_numbers],
                    "ocr_lines": ocr_lines,
                    "envelope_reports": envelope_reports,
                    "resend_reports": resend_reports,
                    "checkbox_reports": checkbox_reports,
                    "ocr_reports": ocr_reports,
                    "email_addresses": email_addresses,
                    "glyph_actions": glyph_records,
                    "glyph_tags": glyph_tags,
                    "tasks": tasks,
                    "reflect_sections": reflect_secs,
                    "sessions": session_records,
                    "routes": routing["routes"],
                    "route_reason": routing["reason"],
                    "previous_routes": previous_routes,
                    "removed_routes": removed_routes,
                    "added_routes": added_routes,
                    "cancellations": cancellations,
                    "erasure_revision": erasure_revision,
                    "section_routes": section_routes,
                    "provenance": day_prov.record(),
                    "page_provenance": page_provs,
                    "at": _now(),
                }
            )

        # Non-day pages: overviews (boxed range -> multi-day ICS),
        # notes index, numbered notes, cover/other. Provenance rule:
        # range pages date from enclosed cells; everything else here
        # cannot be tied to a page date, so fallback today, flagged
        # undated in manifest/state and extract filename.
        for idx in page_changed:
            info = page_map.pages.get(idx)
            kind = info.kind if info else "other"
            meta = dict(info.meta) if info else {}
            if not _page_has_ink(doc[idx], new_sigs[idx]):
                continue  # blank touched/erased: no new entry, keep prior outputs
            detected = detect_date_ranges(doc[idx], page_map, ocr_fn=notes_ocr_fn) if kind in CALENDAR_KINDS else []
            # Indexed notes: a written date beside an index entry
            # (read via OCR when enabled) dates that entry; undated
            # entries stay undated with today only as flagged
            # fallback provenance, never as their date.
            idx_records: list[dict] = []
            if kind == "notes-index":
                entry_ocr = None
                if not ocr_off:
                    entry_ocr = ocr_fn or ocr_fn_for_cmd(ocr_cmd)
                idx_records = index_records(doc[idx], idx, ocr_fn=entry_ocr)
            note_date = None
            note_date_source = "written-date"
            index_title = None
            index_date = None
            if kind == "note":
                note_date = parse_written_date("\n".join(doc[idx].get_text().splitlines()[:5]))
                if note_date is None:
                    for records in (state.data.get("notes_index") or {}).values():
                        for rec in records or []:
                            if rec.get("note_page") == idx + 1 or (
                                meta.get("note_number") is not None
                                and rec.get("note_number") == meta.get("note_number")
                            ):
                                index_title = rec.get("title") or index_title
                                if rec.get("date"):
                                    index_date = rec["date"]
                                    note_date = date.fromisoformat(rec["date"])
                                    note_date_source = "index-entry-date"
                if note_date is None and not ocr_off:
                    heading = ocr_rect(
                        doc[idx],
                        pymupdf.Rect(0, 0, doc[idx].rect.width, 140),
                        ocr_fn=ocr_fn,
                    )
                    note_date = parse_written_date(heading)
            dated_entries = [r for r in idx_records if r.get("date")]
            if detected:
                prov = dated(detected[0].start, "date-range-cells", page=idx, kind=kind)
                extract_rel = claim(
                    root / "extracts" / "pages" / f"{detected[0].start}-{kind}-{idx + 1:04d}.pdf"
                )
            elif dated_entries and len(dated_entries) == len(idx_records):
                entry_date = date.fromisoformat(dated_entries[0]["date"])
                prov = dated(entry_date, "index-entry-date", page=idx, kind=kind)
                extract_rel = claim(
                    root / "extracts" / "pages" / f"{entry_date}-{kind}-{idx + 1:04d}.pdf"
                )
            elif note_date is not None:
                prov = dated(note_date, note_date_source, page=idx, kind=kind)
                extract_rel = claim(
                    root / "extracts" / "pages" / f"{note_date}-{kind}-{idx + 1:04d}.pdf"
                )
            elif info is not None and info.date is not None:
                prov = page_provenance(info, today)
                extract_rel = claim(
                    root / "extracts" / "pages" / f"{info.date}-{kind}-{idx + 1:04d}.pdf"
                )
            else:
                # Indexed notes: stroke timestamp beats sync date,
                # labelled; still undated, never a page date.
                if kind in ("note", "notes-index"):
                    prov = undated_stroke_or_fallback(doc[idx], today, page_index=idx, kind=kind)
                else:
                    prov = undated_fallback(today, page=idx, kind=kind)
                extract_rel = claim(
                    root
                    / "extracts"
                    / "undated"
                    / f"{prov.date}-{kind}-{idx + 1:04d}-undated.pdf"
                )
            extract_path = build_extract(doc, [idx], out_dir / extract_rel)
            ranges: list[dict] = []
            range_paths: list[Path] = []
            if detected:
                range_state = state.data.setdefault("ranges", {})
                for rng in detected:
                    key = f"{rng.start.isoformat()}_{rng.end.isoformat()}"
                    seq = range_state.get(key, {}).get("sequence", -1) + 1
                    rng_prov = dated(rng.start, "date-range-cells", page=idx, kind=kind)
                    range_state[key] = {
                        "sequence": seq,
                        "page": idx + 1,
                        "page_kind": kind,
                        "provenance": rng_prov.record(),
                    }
                    ics_rel = claim(root / "ics" / f"range-{key}.ics")
                    ics_path = out_dir / ics_rel
                    ics_path.parent.mkdir(parents=True, exist_ok=True)
                    ics_path.write_text(
                        build_range_ics(
                            rng.start, rng.end, seq, extract_rel.name, kind,
                            provenance=rng_prov, title=rng.title
                        )
                    )
                    range_paths.append(ics_path)
                    ranges.append(
                        {
                            **rng.record(idx, kind),
                            "sequence": seq,
                            "date": rng.start.isoformat(),
                            "provenance": rng_prov.record(),
                        }
                    )
            entry_paths: list[Path] = []
            entry_events: list[dict] = []
            for rec in idx_records:
                if rec.get("date"):
                    entry_date = date.fromisoformat(rec["date"])
                    entry_prov = dated(entry_date, "index-entry-date", page=idx, kind=kind)
                    rec["provenance"] = entry_prov.record()
                    # Dated entry -> all-day appointment on that date.
                    entry_state = state.data.setdefault("note_entries", {})
                    key = f"{rec['note_number']}:{rec['date']}"
                    seq = entry_state.get(key, {}).get("sequence", -1) + 1
                    entry_state[key] = {"sequence": seq, "page": idx + 1}
                    ics_rel = claim(root / "ics" / f"note-{rec['note_number']}-{rec['date']}.ics")
                    entry_path = out_dir / ics_rel
                    entry_path.parent.mkdir(parents=True, exist_ok=True)
                    entry_path.write_text(
                        build_note_ics(
                            entry_date,
                            rec["note_number"],
                            seq,
                            extract_rel.name,
                            title=rec.get("title"),
                            provenance=entry_prov,
                        )
                    )
                    entry_paths.append(entry_path)
                    entry_events.append(
                        {
                            "note_number": rec["note_number"],
                            "date": rec["date"],
                            "sequence": seq,
                            "provenance": entry_prov.record(),
                        }
                    )
                else:
                    # Undated: the entry itself has no date. Its
                    # provenance prefers the stroke timestamp over
                    # the sync date, labelled either way.
                    rec["date"] = None
                    if rec.get("stroke_date"):
                        rec["provenance"] = Provenance(
                            date=date.fromisoformat(rec["stroke_date"]),
                            source="stroke-timestamp",
                            page=idx,
                            kind=kind,
                            undated=True,
                        ).record()
                    else:
                        rec["provenance"] = undated_fallback(
                            today, page=idx, kind=kind
                        ).record()
            if idx_records:
                state.data.setdefault("notes_index", {})[str(idx + 1)] = idx_records
            # Full-page OCR for indexed/general notes + index page:
            # same segmentation/chunking as day notes. Gated like
            # notes OCR (explicit BPS_NOTES_OCR=on overrides global
            # off); email layer applies the route gate.
            page_notes_md = page_notes_html = ""
            page_ocr_reports: list[dict] = []
            if kind in ("note", "notes-index") and not defer_note_ocr:
                # Poller defers this to the async notes job so long
                # full-page OCR never blocks the day job.
                from .notes_ocr import full_page_markdown as _full_md
                from .notes_ocr import notes_ocr_mode as _pmode
                if _pmode() != "off" and (notes_ocr_fn is not None or not ocr_off):
                    page_notes_md, page_notes_html = _full_md(
                        doc[idx], ocr_fn=notes_ocr_fn,
                        reports=page_ocr_reports, context=kind)
            # Dated index entry: the note page email carries the
            # all-day ICS too (undated notes never get an ICS).
            if (kind == "note" and index_date
                    and meta.get("note_number") is not None
                    and not entry_paths):
                entry_date = date.fromisoformat(index_date)
                entry_state = state.data.setdefault("note_entries", {})
                key = f"{meta['note_number']}:{index_date}"
                seq = entry_state.get(key, {}).get("sequence", 0)
                if key not in entry_state:
                    entry_state[key] = {"sequence": seq, "page": idx + 1}
                ics_rel = claim(root / "ics" / f"note-{meta['note_number']}-{index_date}.ics")
                entry_path = out_dir / ics_rel
                entry_path.parent.mkdir(parents=True, exist_ok=True)
                entry_path.write_text(build_note_ics(
                    entry_date, meta["note_number"], seq,
                    extract_rel.name, title=index_title,
                    provenance=dated(entry_date, "index-entry-date",
                                     page=idx, kind=kind)))
                entry_paths.append(entry_path)
                entry_events.append({
                    "note_number": meta["note_number"],
                    "date": index_date, "sequence": seq,
                    "provenance": dated(entry_date, "index-entry-date",
                                        page=idx, kind=kind).record()})
            page_routing = resolve_routes(
                routing_glyph_kinds(stroke_rects(doc[idx]), stroke_polylines(doc[idx])),
                [kind],
            )
            # Weekly/monthly planning ink (Sean, 2026-12-25): OCR
            # per day cell, week-sized packages, Monday 8:30 AM
            # reminder scheduled in state (past/current week sends
            # next poll; poller checks due every poll). Baseline/
            # flood guard above already suppress historical ink.
            planning_weeks: list[dict] = []
            if kind in ("week", "month"):
                from .planning import read_planning_page, schedule_reminders
                planning_weeks = read_planning_page(
                    doc[idx], kind, page_map=page_map,
                    ocr_fn=notes_ocr_fn)
                if planning_weeks:
                    schedule_reminders(
                        state, planning_weeks,
                        extract_path=extract_path,
                        routes=page_routing["routes"],
                        source_page=idx + 1,
                        output_prefix=prefix,
                        store_dir=out_dir / "planning-reminders",
                        range_ics_paths=range_paths)
            result.pages.append(
                PageResult(
                    page=idx,
                    kind=kind,
                    meta=meta,
                    extract_path=extract_path,
                    range_ics_paths=range_paths,
                    ranges=ranges,
                    entry_ics_paths=entry_paths,
                    entry_events=entry_events,
                    index_records=idx_records,
                    notes_markdown=page_notes_md,
                    notes_html=page_notes_html,
                    ocr_reports=page_ocr_reports,
                    index_title=index_title,
                    index_date=index_date,
                    planning_weeks=planning_weeks,
                    provenance=prov.record(),
                    routes=page_routing["routes"],
                    route_reason=page_routing["reason"],
                    output_prefix=prefix,
                )
            )
            state.record(
                {
                    "event": "page",
                    "page": idx + 1,
                    "kind": kind,
                    "meta": meta,
                    "date": prov.date.isoformat(),
                    "provenance": prov.record(),
                    "extract": extract_rel.as_posix(),
                    "ranges": ranges,
                    "entry_events": entry_events,
                    "index_records": idx_records,
                    "at": _now(),
                }
            )

        state.store_baseline(new_sigs, page_map.fingerprint)
        _write_manifest(out_dir, result)
        state.save()
        return result
    finally:
        doc.close()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write_manifest(out_dir: Path, result: RunResult) -> None:
    manifest = {
        "at": _now(),
        "output_prefix": result.output_prefix,
        "initialized": result.initialized,
        "swapped": result.swapped,
        "baseline_adopted": result.baseline_adopted,
        "suppressed_historical_days": result.suppressed_historical_days,
        "suppressed_historical_pages": result.suppressed_historical_pages,
        "profile": result.profile,
        "changed_pages": [p + 1 for p in result.changed],
        "unmapped_changed_pages": [p + 1 for p in result.unmapped_changed],
        "days": [
            {
                "date": d.date.isoformat(),
                "pages": [p + 1 for p in d.pages],
                "kinds": d.kinds,
                "sequence": d.sequence,
                "skipped_erasure": d.skipped_erasure,
                "conflict": d.conflict,
                "ocr_lines": d.ocr_lines,
                "envelope_reports": d.envelope_reports,
                "resend_reports": d.resend_reports,
                "checkbox_reports": d.checkbox_reports,
                "ocr_reports": d.ocr_reports,
                "email_addresses": d.email_addresses,
                "glyph_actions": d.glyph_actions,
                "tasks": d.tasks,
                "reflect_sections": d.reflect_sections,
                "timed_ics": [p.name for p in d.timed_ics_paths],
                "timed_ics_routes": d.timed_ics_routes,
                "ampm": d.ampm,
                "sessions": [_session_record(s, out_dir) for s in d.sessions],
                "email_drafts_appended": d.email_drafts_appended,
                "routes": d.routes,
                "route_reason": d.route_reason,
                "previous_routes": d.previous_routes,
                "removed_routes": d.removed_routes,
                "added_routes": d.added_routes,
                "cancellations": d.cancellations,
                "cancellation_ics": [p.name for p in d.cancellation_ics_paths],
                "event_uids": d.event_uids,
                "route_event_uids": d.route_event_uids,
                "route_ics": {r: p.name for r, p in d.route_ics_paths.items()},
                "route_provenance": d.route_provenance,
                "page_provenance": d.page_provenance,
                "erasure_revision": d.erasure_revision,
                "section_routes": d.section_routes,
                "work_extract": d.work_extract_path.name if d.work_extract_path else None,
                "provenance": d.provenance,
                "extract": d.extract_path.name if d.extract_path else None,
            }
            for d in result.days
        ],
        "pages": [
            {
                "page": p.page + 1,
                "kind": p.kind,
                "meta": p.meta,
                "ranges": p.ranges,
                "range_ics": [x.name for x in p.range_ics_paths],
                "entry_events": p.entry_events,
                "entry_ics": [x.name for x in p.entry_ics_paths],
                "index_records": p.index_records,
                "index_title": p.index_title,
                "index_date": p.index_date,
                "notes_ocr": bool(p.notes_markdown),
                "provenance": p.provenance,
                "extract": p.extract_path.name if p.extract_path else None,
            }
            for p in result.pages
        ],
    }
    manifest_dir = out_dir / result.output_prefix if result.output_prefix else out_dir
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "manifest.json").write_text(json.dumps(manifest, indent=1))

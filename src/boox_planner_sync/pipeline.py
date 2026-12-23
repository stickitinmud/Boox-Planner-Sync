"""Core pipeline: diff a planner against baseline, emit per-day extracts.

One-way by design: erasing ink never deletes or shrinks a calendar entry.
If a day's only change is ink removal, the existing extract/event are kept
as-is and the skip is recorded in the manifest/history.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import pymupdf

from .diff import changed_pages, document_signatures
from .envelope import ImapConfig, append_envelope_draft, page_envelopes
from .extract import build_extract
from .glyphs import (
    configured_glyph_actions,
    glyph_action_records,
    page_glyphs,
    parse_glyph_actions,
    parse_time_labels,
    resolve_glyph_actions,
    stroke_rects,
    task_records,
)
from .ics import build_attach_ics, build_block_ics, build_ics, build_range_ics, event_uid
from .ocr import OcrFn, default_ocr, ocr_bracket_rows, ocr_disabled, ocr_page, ocr_row
from .pagemap import PageMap, derive_page_map, planner_fingerprint
from .provenance import dated, page_provenance, undated_fallback
from .routing import resolve_routes
from .sections import CALENDAR_KINDS, detect_date_ranges, index_records, reflect_records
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
    # [{"glyph": ..., "hour": "1:00 PM", "action": ...}] for the day page
    glyph_actions: list[dict] = field(default_factory=list)
    timed_ics_paths: list[Path] = field(default_factory=list)
    # Per-bracket session extracts (see SessionResult); the flat path
    # list mirrors timed_ics_paths so uploaders can splat it directly.
    sessions: list[SessionResult] = field(default_factory=list)
    session_extract_paths: list[Path] = field(default_factory=list)
    email_drafts_appended: int = 0
    # Record-only Top Priorities tasks for the day (see zones.py)
    tasks: list[dict] = field(default_factory=list)
    reflect_sections: list[dict] = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    # Work/personal routing (routing.py): glyph-controlled, default
    # personal, reflect/journal never to work. work_extract_path is
    # the reflect-free extract safe for a work mailbox, when separable.
    routes: list[str] = field(default_factory=lambda: ["personal"])
    route_reason: str = "default-personal (no circle glyph)"
    work_extract_path: Path | None = None
    work_kinds: list[str] = field(default_factory=list)


@dataclass
class PageResult:
    """A changed non-day page: overview/index/note/cover."""

    page: int  # 0-based
    kind: str
    meta: dict = field(default_factory=dict)
    extract_path: Path | None = None
    range_ics_paths: list[Path] = field(default_factory=list)
    ranges: list[dict] = field(default_factory=list)
    index_records: list[dict] = field(default_factory=list)
    provenance: dict = field(default_factory=dict)


@dataclass
class RunResult:
    changed: list[int] = field(default_factory=list)
    days: list[DayResult] = field(default_factory=list)
    pages: list[PageResult] = field(default_factory=list)
    unmapped_changed: list[int] = field(default_factory=list)
    initialized: bool = False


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
    }


def _get_page_map(doc: pymupdf.Document, state: State) -> PageMap:
    fingerprint = planner_fingerprint(doc)
    cached = state.cached_page_map(fingerprint)
    if cached is not None:
        return cached
    page_map = derive_page_map(doc)
    state.store_page_map(page_map)
    return page_map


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
) -> RunResult:
    """Process *new_pdf* against the stored baseline (or *baseline_pdf*).

    Writes extracts to ``out_dir/extracts/YYYY/MM/`` and ICS files to
    ``out_dir/ics/``, plus a ``manifest.json`` describing the run.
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
    Advances state only on success.
    """
    today = today or date.today()
    ocr_off = ocr_enabled is False or ocr_disabled(cmd=ocr_cmd)
    if ocr_off:
        ocr_fn = None  # never invoked; every OCR site checks ocr_off
    elif ocr_fn is None and ocr_cmd is not None:
        ocr_fn = lambda png: default_ocr(png, cmd=ocr_cmd)  # noqa: E731
    actions_map = (
        parse_glyph_actions(glyph_actions)
        if glyph_actions is not None
        else configured_glyph_actions()
    )
    explicit_ocr = glyph_ocr if glyph_ocr is not None else (os.environ.get("BPS_GLYPH_OCR") or None)
    actions_map, ocr_glyph = resolve_glyph_actions(actions_map, explicit_ocr)
    out_dir = Path(out_dir)
    doc = pymupdf.open(new_pdf)
    try:
        page_map = _get_page_map(doc, state)
        new_sigs = document_signatures(doc)

        baseline_sigs = state.baseline_signatures()
        if baseline_pdf is not None:
            with pymupdf.open(baseline_pdf) as base_doc:
                baseline_sigs = document_signatures(base_doc)
        if baseline_sigs is None:
            # First run: adopt current file as baseline, emit nothing.
            state.store_baseline(new_sigs)
            state.record({"event": "initialized", "at": _now()})
            state.save()
            return RunResult(initialized=True)

        changed = changed_pages(baseline_sigs, new_sigs)
        result = RunResult(changed=changed)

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

        for d in sorted(by_date):
            # Extract contains ALL of the day's mapped pages that carry ink
            # now (day+notes+reflect), not only the ones changed this run,
            # so the calendar attachment always shows the full day.
            day_pages = page_map.by_date(d)
            ink_now = sum(new_sigs[p.page].ink_points for p in day_pages)
            ink_before = sum(baseline_sigs[p.page].ink_points for p in day_pages)
            day_state = state.day(d.isoformat())

            gained = any(
                new_sigs[p.page].ink_points > baseline_sigs[p.page].ink_points for p in day_pages
            )
            if not gained and ink_now < max(ink_before, day_state["ink_points"]):
                # Pure erasure: one-way sync keeps the existing entry.
                result.days.append(
                    DayResult(
                        date=d,
                        pages=[],
                        kinds=[],
                        extract_path=None,
                        ics_path=None,
                        sequence=day_state["sequence"],
                        skipped_erasure=True,
                    )
                )
                state.record({"event": "skipped_erasure", "date": d.isoformat(), "at": _now()})
                continue

            include = [p for p in day_pages if new_sigs[p.page].ink_points > 0] or [
                p for p in day_pages if p.page in by_date[d]
            ]
            kinds = [p.kind for p in include]
            page_numbers = [p.page for p in include]

            extract_rel = Path("extracts") / f"{d:%Y}" / f"{d:%m}" / f"{d}.pdf"
            extract_path = build_extract(doc, page_numbers, out_dir / extract_rel)

            # Margin glyphs on the schedule day page: record every
            # glyph's mapped action; only the ocr-create glyph gates
            # OCR. Best-effort: unavailable OCR yields no txt, never
            # a failed run.
            ocr_lines: list[str] = []
            ocr_path: Path | None = None
            glyph_records: list[dict] = []
            tasks: list[dict] = []
            glyphs = []
            blocks = []  # (glyph, ocr_lines) per block-time glyph, any kind
            attach_glyphs = []
            draft_glyphs = []
            day_page = next((p for p in day_pages if p.kind == "day"), None)
            if day_page is not None:
                page = doc[day_page.page]
                rows = parse_time_labels(page)
                glyphs = page_glyphs(page, rows)
                # Envelopes claim their strokes first: their outline/flap
                # strokes would otherwise read as minus/square/triangle.
                draft_glyphs = page_envelopes(page, rows)
                if draft_glyphs:
                    claimed = [r for g in draft_glyphs for r in g.rects]
                    glyphs = [
                        g
                        for g in glyphs
                        if not any(r.intersects(c) for r in g.rects for c in claimed)
                    ] + draft_glyphs
                glyph_records = glyph_action_records(glyphs, actions_map)
                tasks = task_records(
                    stroke_rects(page), glyphs, derive_zones(page, "day"), actions_map
                )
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
            if ocr_lines:
                ocr_path = out_dir / "ocr" / f"{d:%Y}" / f"{d:%m}" / f"{d}.txt"
                ocr_path.parent.mkdir(parents=True, exist_ok=True)
                ocr_path.write_text("\n".join(ocr_lines) + "\n")

            day_prov = dated(
                d, "printed-date", page=day_page.page if day_page else None, kind="day"
            )
            page_provs = [page_provenance(p, today).record() for p in include]
            for rec in glyph_records + tasks:
                rec.setdefault("date", d.isoformat())
                rec.setdefault("provenance", day_prov.record())
            routing = resolve_routes([g.kind for g in glyphs] if day_page else [], kinds)
            work_extract_path = None
            if "work" in routing["routes"] and routing["work_safe_kinds"]:
                safe_pages = [p.page for p in include if p.kind in routing["work_safe_kinds"]]
                if safe_pages == page_numbers:
                    work_extract_path = extract_path
                elif safe_pages:
                    work_rel = Path("extracts") / f"{d:%Y}" / f"{d:%m}" / f"{d}-work.pdf"
                    work_extract_path = build_extract(doc, safe_pages, out_dir / work_rel)
            day_state["routes"] = routing["routes"]
            day_state["route_reason"] = routing["reason"]
            day_state["sequence"] += 1
            day_state["ink_points"] = ink_now
            day_state["extract"] = str(extract_rel)
            day_state["glyph_actions"] = glyph_records
            day_state["tasks"] = tasks
            reflect_secs: list[dict] = []
            for _p in day_pages:
                if _p.kind == "reflect" and new_sigs[_p.page].ink_points > 0:
                    reflect_secs = reflect_records(doc[_p.page])
            day_state["reflect_sections"] = reflect_secs
            for rec in reflect_secs:
                rec.setdefault("date", d.isoformat())
                rec.setdefault("provenance", day_prov.record())
            day_state["provenance"] = day_prov.record()
            day_state["page_provenance"] = page_provs
            url = extract_url(extract_base_url, extract_rel)
            ics_text = build_ics(
                d,
                day_state["sequence"],
                extract_rel.name,
                kinds,
                extract_url=url,
                ocr_lines=ocr_lines,
                provenance=day_prov,
            )
            ics_path = out_dir / "ics" / f"{d}.ics"
            ics_path.parent.mkdir(parents=True, exist_ok=True)
            ics_path.write_text(ics_text)
            timed_ics_paths = []
            for g, bracket_lines in blocks:
                tp = out_dir / "ics" / f"{d}-{g.row.hour:02d}{g.row.minute:02d}.ics"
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
                        provenance=day_prov,
                    )
                )
                timed_ics_paths.append(tp)
            for g in attach_glyphs:
                tp = out_dir / "ics" / f"{d}-{g.row.hour:02d}{g.row.minute:02d}-attach.ics"
                tp.write_text(
                    build_attach_ics(
                        d,
                        g.row,
                        sequence=day_state["sequence"],
                        extract_name=extract_rel.name,
                        extract_url=url,
                        provenance=day_prov,
                    )
                )
                timed_ics_paths.append(tp)
            # Envelope glyph: OCR that hour's block into an email DRAFT
            # (IMAP APPEND, off unless BPS_IMAP_* configured, never sent).
            email_drafts_appended = 0
            if draft_glyphs:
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
                and new_sigs[p.page].ink_points > 0
            ]
            if blocks and touched_aux and day_page is not None:
                session_pages = [day_page.page, *touched_aux]
                for g, _bracket_lines in blocks:
                    start = f"{g.row.hour:02d}:{g.row.minute:02d}"
                    session_rel = (
                        Path("extracts")
                        / f"{d:%Y}"
                        / f"{d:%m}"
                        / f"{d}-{g.row.hour:02d}{g.row.minute:02d}.pdf"
                    )
                    sessions.append(
                        SessionResult(
                            date=d,
                            start=start,
                            end=f"{g.end_row.hour:02d}:{g.end_row.minute:02d}",
                            extract_path=build_extract(doc, session_pages, out_dir / session_rel),
                            pages=list(session_pages),
                            provenance=day_prov.record(),
                        )
                    )
            session_records = [_session_record(s, out_dir) for s in sessions]
            if session_records:
                # Latest emitted set wins; a later sync emitting no
                # session leaves the previous extracts on record
                # (one-way: nothing is deleted or shrunk).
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
                    glyph_actions=glyph_records,
                    timed_ics_paths=timed_ics_paths,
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
                )
            )
            state.record(
                {
                    "event": "extract",
                    "date": d.isoformat(),
                    "uid": event_uid(d),
                    "sequence": day_state["sequence"],
                    "pages": [p + 1 for p in page_numbers],
                    "ocr_lines": ocr_lines,
                    "glyph_actions": glyph_records,
                    "tasks": tasks,
                    "reflect_sections": reflect_secs,
                    "sessions": session_records,
                    "routes": routing["routes"],
                    "route_reason": routing["reason"],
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
            if not stroke_rects(doc[idx]):
                continue  # pure erasure, one-way: keep prior outputs
            detected = detect_date_ranges(doc[idx], page_map) if kind in CALENDAR_KINDS else []
            if detected:
                prov = dated(detected[0].start, "date-range-cells", page=idx, kind=kind)
                extract_rel = (
                    Path("extracts") / "pages" / f"{detected[0].start}-{kind}-{idx + 1:04d}.pdf"
                )
            else:
                prov = (
                    page_provenance(info, today)
                    if info
                    else undated_fallback(today, page=idx, kind=kind)
                )
                extract_rel = (
                    Path("extracts") / "undated" / f"{today}-{kind}-{idx + 1:04d}-undated.pdf"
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
                    ics_rel = Path("ics") / f"range-{key}.ics"
                    ics_path = out_dir / ics_rel
                    ics_path.parent.mkdir(parents=True, exist_ok=True)
                    ics_path.write_text(
                        build_range_ics(
                            rng.start, rng.end, seq, extract_rel.name, kind, provenance=rng_prov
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
            idx_records = index_records(doc[idx], idx) if kind == "notes-index" else []
            for rec in idx_records:
                rec.setdefault("date", prov.date.isoformat())
                rec.setdefault("provenance", prov.record())
            if idx_records:
                state.data.setdefault("notes_index", {})[str(idx + 1)] = idx_records
            result.pages.append(
                PageResult(
                    page=idx,
                    kind=kind,
                    meta=meta,
                    extract_path=extract_path,
                    range_ics_paths=range_paths,
                    ranges=ranges,
                    index_records=idx_records,
                    provenance=prov.record(),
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
                    "index_records": idx_records,
                    "at": _now(),
                }
            )

        state.store_baseline(new_sigs)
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
        "changed_pages": [p + 1 for p in result.changed],
        "unmapped_changed_pages": [p + 1 for p in result.unmapped_changed],
        "days": [
            {
                "date": d.date.isoformat(),
                "pages": [p + 1 for p in d.pages],
                "kinds": d.kinds,
                "sequence": d.sequence,
                "skipped_erasure": d.skipped_erasure,
                "ocr_lines": d.ocr_lines,
                "glyph_actions": d.glyph_actions,
                "tasks": d.tasks,
                "reflect_sections": d.reflect_sections,
                "timed_ics": [p.name for p in d.timed_ics_paths],
                "sessions": [_session_record(s, out_dir) for s in d.sessions],
                "email_drafts_appended": d.email_drafts_appended,
                "routes": d.routes,
                "route_reason": d.route_reason,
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
                "index_records": p.index_records,
                "provenance": p.provenance,
                "extract": p.extract_path.name if p.extract_path else None,
            }
            for p in result.pages
        ],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1))

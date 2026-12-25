"""Checklist wiring: read ink -> state -> CalDAV/Google -> mirrors.

Matched points of truth (OQ-2): server list cloned from Google,
fuzzy OCR->Google adoption at adjustable threshold (FR-26),
mismatches queued for GUI decision (FR-11), never auto-merged.
rm2md safety rule (MIT): only add/complete; deleted never recreated
(sole exception: Saturday Google clearing, FR-12).
Flood guard: first enablement adopts baseline (existing ink recorded
without delivery) unless backfill explicitly allowed; per-poll cap.
"""

from __future__ import annotations

import base64
import hashlib
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pymupdf

from .checklist import (ChecklistConfig, apply_leading_glyph,
                        checkbox_report, classify_slots, is_own_annotation,
                        leading_plus_or_t, normalize_task_title,
                        planner_slots, plus_on_checkbox, row_ink_indices,
                        todo_slots)
from .glyphs import stroke_polylines, stroke_rects
from .ocr import ocr_ink_rect_result, render_ink_png
from .pagemap import derive_page_map
from . import stats as _stats
from .tasklist import (diagnose_title_match, donelog_line,
                       plausible_floor, render_mirror, task_record)
from .zones import derive_zones

UTC = timezone.utc
# Bump when sync/heal logic changes in a way that must re-run
# once even on a no-change poll (Pull+Poll with no new ink):
# duplicate suppression + whitespace-insensitive Google healing
# (2026-12-24). The poller stores it in checklist state.
CHECKLIST_HEAL_VERSION = 2
_GENERIC_TITLE = re.compile(r"^Planner task \d{4}-\d{2}-\d{2} item \d+$")


def is_generic_task(task) -> bool:
    return (task.get("title_source") == "generic-fallback"
            or bool(_GENERIC_TITLE.match(task.get("title") or "")))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def checklist_state(state) -> dict:
    return state.data.setdefault("checklist", {
        "tasks": {}, "mismatches": [], "carryover": {},
        "baseline_adopted": False, "donelogged": [], "google_order": [],
    })


def slot_provenance(slot) -> dict:
    """Human provenance for a checklist slot: where the ink is.

    Threaded into mismatch records so the GUI card can show the
    original (planner date, page, section, slot) instead of a
    bare OCR string Sean cannot place (2026-12-24: "Let's ."
    score 0.364, no idea which page it came from)."""
    prov = dict(getattr(slot, "provenance", None) or {})
    section = {
        "planner-top-priorities": "Top Priorities",
        "todo-pdf": "To-do PDF",
    }.get(getattr(slot, "source", None), getattr(slot, "source", None))
    return {
        "date": prov.get("date"),
        "page": prov.get("page"),
        "slot": prov.get("slot", prov.get("row")),
        "section": section,
        "source": getattr(slot, "source", None),
        "box_source": prov.get("box_source")
        or getattr(slot, "box_source", None),
        "file_stem": prov.get("file_stem"),
    }


# Mismatch thumbnails live in state.json; cap them hard so a
# queue of undecided items cannot bloat state.
_THUMB_MAX_BYTES = 60_000


def _ink_thumbnail_b64(page, rect) -> str | None:
    """Small ink-only PNG of the slot row, base64, or None.

    Captured at read time because the staging planner PDF is
    overwritten next poll and the extract is flattened -- this
    crop is the only durable picture of the original ink."""
    try:
        png = render_ink_png(page, rect, dpi=150)
        if len(png) > _THUMB_MAX_BYTES:
            png = render_ink_png(page, rect, dpi=100)
        if not png or len(png) > _THUMB_MAX_BYTES:
            return None
        return base64.b64encode(png).decode("ascii")
    except Exception:
        return None


def _page_ink(page):
    rects, lines = [], []
    all_rects, all_lines = stroke_rects(page), stroke_polylines(page)
    for annot, rect, line in zip(page.annots() or [], all_rects, all_lines):
        if is_own_annotation(annot):
            continue  # never read own confirmation/carry-over marks
        rects.append(rect)
        lines.append(line)
    return rects, lines


def read_planner_checklist(doc, config: ChecklistConfig, ocr_fn=None,
                           changed_pages=None) -> list[dict]:
    """Observations from Top Priorities slots on day pages."""
    page_map = derive_page_map(doc)
    observations = []
    for info in page_map.pages.values():
        if info.kind != "day" or info.date is None:
            continue
        if changed_pages is not None and info.page not in changed_pages:
            continue
        page = doc[info.page]
        zones = derive_zones(page, "day")
        rects, lines = _page_ink(page)
        slots = planner_slots(info.date, page, info.page + 1, zones,
                              rects=rects, polylines=lines)
        if not slots:
            continue
        states = classify_slots(slots, rects, config.box_margin,
                                config.done_min_ink, lines)
        marks = {r["task_uid"]: r["mark"]
                 for r in checkbox_report(slots, states, rects, lines)}
        for slot in slots:
            st = states[slot.task_uid]
            if st == "empty":
                continue
            leading, union = leading_plus_or_t(slot, rects, lines)
            exclude = slot.checkbox
            if union is not None:
                exclude = pymupdf.Rect(
                    min(slot.checkbox.x0, union.x0),
                    min(slot.checkbox.y0, union.y0),
                    union.x1 + 1, max(slot.checkbox.y1, union.y1))
            res = (ocr_ink_rect_result(
                       page, slot.row, ocr_fn, exclude=exclude,
                       only=[rects[i] for i in row_ink_indices(
                           slot, rects, lines, slots)])
                   if st != "ambiguous" else None)
            text = res.text if res else None
            text = apply_leading_glyph(text, leading)
            observations.append({"slot": slot, "state": st, "ocr_text": text,
                                 "box_source": slot.box_source,
                                 "force_add": plus_on_checkbox(slot, rects),
                                 "ocr_confidence": res.confidence if res else None,
                                 "ocr_alternatives": res.alternatives if res else [],
                                 "ocr_tokens": res.tokens if res else [],
                                 "ocr_weakest_token": (res.weakest_token
                                                       if res else None),
                                 "leading": leading,
                                 "provenance": slot_provenance(slot),
                                 "ink_thumbnail_b64": (
                                     _ink_thumbnail_b64(page, slot.row)
                                     if (text or "").strip() else None),
                                 "mark": marks.get(slot.task_uid)})
    return observations


def read_todo_checklist(doc, file_stem: str, config, ocr_fn=None) -> list[dict]:
    observations = []
    for i, page in enumerate(doc):
        slots = todo_slots(page, i + 1, file_stem)
        rects, lines = _page_ink(page)
        states = classify_slots(slots, rects, config.box_margin,
                                config.done_min_ink, lines)
        for slot in slots:
            st = states[slot.task_uid]
            if st == "empty":
                continue
            res = ocr_ink_rect_result(
                page, slot.row, ocr_fn, exclude=slot.checkbox,
                only=[rects[i] for i in row_ink_indices(
                    slot, rects, lines, slots)])
            observations.append({
                "slot": slot, "state": st,
                "ocr_text": res.text if res else None,
                "provenance": slot_provenance(slot),
                "ink_thumbnail_b64": (
                    _ink_thumbnail_b64(page, slot.row)
                    if res and (res.text or "").strip() else None)})
    return observations


def apply_observations(state, observations, config, google_titles=(),
                       now=None, allow_backfill=False) -> dict:
    """Merge observations into state. Returns summary counts.
    First run: baseline adoption, no delivery flag on tasks."""
    cs = checklist_state(state)
    now = now or _now()
    baseline = not cs.get("baseline_adopted") and not allow_backfill
    summary = {"new": 0, "updated": 0, "done": 0, "ambiguous": 0,
               "mismatches": 0, "baseline": baseline,
               "skipped_no_text": 0, "skipped_duplicate": 0,
               "mismatch_diagnoses": {}, "auto_created_no_match": 0,
               "auto_dismissed_mismatches": 0}

    def _diagnosed(category):
        summary["mismatch_diagnoses"][category] = \
            summary["mismatch_diagnoses"].get(category, 0) + 1
        counts = cs.setdefault("mismatch_diagnosis_counts", {})
        counts[category] = counts.get(category, 0) + 1
        _stats.record_mismatch_diagnosis(category)

    # Heal: queued entries with no plausible candidate (best
    # score under the plausibility floor, e.g. Jan 13 "Let's ."
    # at 0.364) never needed a human decision -- the task was
    # already created from OCR. Auto-dismiss, persist the
    # dismissal key so the same reading never re-queues.
    floor = plausible_floor(config.fuzzy_threshold)
    kept = []
    for m in cs.get("mismatches") or []:
        score = m.get("best_score") if isinstance(m, dict) else None
        diag = m.get("diagnosis") if isinstance(m, dict) else None
        if isinstance(m, dict) and (
                (isinstance(score, (int, float)) and score < floor)
                or (isinstance(diag, dict)
                    and diag.get("action") == "auto-create-new")):
            dismissed = cs.setdefault("dismissed_mismatches", [])
            key = mismatch_key(m.get("task_uid"), m.get("ocr_text"))
            if key not in {d.get("key") for d in dismissed
                           if isinstance(d, dict)}:
                dismissed.append({"key": key, "choice": "auto-dismiss",
                                  "at": now})
            summary["auto_dismissed_mismatches"] += 1
            _diagnosed("correct-no-existing-match")
        else:
            kept.append(m)
    cs["mismatches"] = kept
    # Slot-bleed/phantom signal: a hand-drawn box whose reading
    # duplicates an adjacent printed slot on the same page.
    _by_text = {}
    for o in observations:
        prov = o["slot"].provenance
        _by_text.setdefault(
            (prov.get("date"), normalize_task_title(o.get("ocr_text"))),
            []).append(o)

    def _slot_bleed(obs):
        slot = obs["slot"]
        if slot.box_source != "hand-drawn":
            return False
        prov = slot.provenance
        for other in _by_text.get(
                (prov.get("date"),
                 normalize_task_title(obs.get("ocr_text"))), []):
            if other is obs:
                continue
            oprov = other["slot"].provenance
            if (other["slot"].box_source == "printed"
                    and isinstance(prov.get("slot"), int)
                    and isinstance(oprov.get("slot"), int)
                    and abs(prov["slot"] - oprov["slot"]) <= 1):
                return True
        return False
    # Flood guard: a whole-planner scan surfacing dozens of new
    # tasks at once is historical ink, not today's writing.
    # Adopt as baseline (no delivery) unless backfill opted in.
    if not baseline and not allow_backfill:
        fresh = [o for o in observations
                 if o["slot"].task_uid not in cs["tasks"]
                 and (o.get("ocr_text") or "").strip()]
        if len(fresh) > 30:
            baseline = summary["baseline"] = True
    seen_keys = set()
    for obs in observations:
        slot, st = obs["slot"], obs["state"]
        uid = slot.task_uid
        # tpN and tphN for same date+slot are one task.
        prov0 = slot.provenance
        key = (slot.source, prov0.get("date"), prov0.get("slot"))
        if slot.source == "planner-top-priorities" and key in seen_keys:
            summary["skipped_duplicate"] += 1
            continue
        seen_keys.add(key)
        if st == "ambiguous":
            summary["ambiguous"] += 1
            continue
        existing = cs["tasks"].get(uid)
        if existing and existing.get("deleted"):
            continue  # rm2md rule: deleted never recreated
        ocr_text = obs.get("ocr_text")
        force = bool(obs.get("force_add"))
        if existing is None and (ocr_text or "").strip() and not force:
            # No tuple tasks (2026-12-24): a plain title
            # that already exists open -- any date, whitespace-
            # insensitively ("123" == "1 2 3"), in state or in
            # Google -- is not submitted again. A plus drawn ON
            # the checkbox force-adds it anyway.
            key_title = normalize_task_title(ocr_text)
            known = {normalize_task_title(t.get("title"))
                     for t in cs["tasks"].values()
                     if not t.get("deleted") and not t.get("cleared")
                     and t.get("state") != "done"
                     and not is_generic_task(t)}
            known |= {normalize_task_title(t) for t in google_titles}
            if key_title and key_title in known:
                _diagnosed("duplicate-tuple-exists")
                summary["skipped_duplicate"] += 1
                continue
        if existing is None:
            title, source = ocr_text, "ocr"
            if ocr_text and google_titles:
                diag = diagnose_title_match(
                    ocr_text, google_titles, config.fuzzy_threshold,
                    ocr_confidence=obs.get("ocr_confidence"),
                    slot_bleed=_slot_bleed(obs))
                _diagnosed(diag["category"])
                if diag["action"] == "auto-adopt":
                    title, source = diag["best_candidate"], "google-fuzzy"
                elif diag["action"] == "auto-create-new":
                    # No plausible candidate: new task, no queue,
                    # Sean is not bothered (Jan 13 "Let's .").
                    summary["auto_created_no_match"] += 1
                elif diag["action"] == "suppress-duplicate":
                    if not force:
                        summary["skipped_duplicate"] += 1
                        continue
                    # Plus on checkbox: deliberate tuple, create
                    # it, never queue the duplicate decision.
                elif mismatch_key(uid, ocr_text) not in {
                        d.get("key")
                        for d in cs.get("dismissed_mismatches") or []
                        if isinstance(d, dict)} and not any(
                        isinstance(m, dict)
                        and m.get("task_uid") == uid
                        for m in cs.get("mismatches") or []):
                    # Plausible/ambiguous/bleed only. Candidates
                    # are the scored plausible ones, never an
                    # arbitrary slice of the Google list.
                    cs["mismatches"].append({
                        "task_uid": uid, "ocr_text": ocr_text,
                        "best_score": diag["best_score"],
                        "candidates": [c["title"]
                                       for c in diag["candidates"]],
                        "candidate_scores": diag["candidates"],
                        "diagnosis": diag,
                        "reason": diag["category"], "at": now,
                        "provenance": obs.get("provenance")
                        or slot_provenance(slot),
                        "ink_thumbnail_b64":
                            obs.get("ink_thumbnail_b64")})
                    summary["mismatches"] += 1
            if not (title or "").strip():
                # No OCR text = no task. Generic "Planner task
                # <date> item N" titles flooded Google Tasks
                # (2026-12-24) because checklist OCR was never
                # wired in; a task Sean cannot read is worse
                # than none. Retried next poll once OCR reads it.
                summary["skipped_no_text"] += 1
                continue
            rec = task_record(task_uid=uid, title=title, state=st,
                              source=slot.source, provenance=slot.provenance,
                              now=now, title_source=source, ocr_text=ocr_text)
            rec["baseline"] = baseline
            rec["force_add"] = force
            cs["tasks"][uid] = rec
            summary["new"] += 1
        else:
            if force:
                existing["force_add"] = True
            # Heal a legacy generic title once OCR reads the row.
            # Also heal targeted misreads without title churn: a
            # whitespace/punctuation variant of the same title
            # ("1 23" -> "123", "t 123 ." -> "t 123"), or a leading
            # plus/t now detected beside the box that OCR first
            # read as a digit ("4 123" -> "+123", 2026-12-24).
            # A genuinely different OCR reading does not rename.
            if ocr_text and (existing.get("title_source") == "generic-fallback"
                             or _GENERIC_TITLE.match(existing.get("title") or "")
                             or (existing.get("title_source") in (None, "ocr")
                                 and (normalize_task_title(ocr_text)
                                      == normalize_task_title(
                                          existing.get("title"))
                                      or obs.get("leading") in ("plus", "t")))):
                existing["title"] = ocr_text.strip()
                existing["title_source"] = "ocr"
                existing["ocr_text"] = ocr_text
                existing["baseline"] = baseline and existing.get("baseline", False)
            # One-way: done never reverts on erasure (FR-4).
            if st == "done" and existing.get("state") != "done":
                existing["state"] = "done"
                existing["completed_at"] = existing.get("completed_at") or now
                summary["done"] += 1
            summary["updated"] += 1
    cs["baseline_adopted"] = True
    return summary


def duplicate_suppressed_uids(tasks) -> dict:
    """{uid: keeper_uid} for plain open tasks that duplicate an
    earlier plain open task, whitespace-insensitively, any date.

    Creation-time suppression cannot catch tasks already in state
    from before it existed (2026-12-24 screenshot: "1 23" Jan 15
    and Jan 16 alongside "123" Jan 14 -- pre-Pull polls created
    them, then every sync re-upserted them forever). Keeper is
    the earliest provenance date, then first-seen. Force-add
    (plus on checkbox) tasks are deliberate duplicates: never
    suppressed, and they do not make the plain original a
    duplicate."""
    keepers: dict[str, dict] = {}
    suppressed: dict[str, str] = {}
    ordered = sorted(
        tasks,
        key=lambda t: ((t.get("provenance") or {}).get("date") or "",
                       t.get("first_seen") or "",
                       t.get("task_uid") or ""))
    for task in ordered:
        if (task.get("deleted") or task.get("cleared")
                or task.get("state") == "done"
                or task.get("force_add")
                or is_generic_task(task)
                or not (task.get("title") or "").strip()):
            continue
        key = normalize_task_title(task.get("title"))
        if not key:
            continue
        keeper = keepers.get(key)
        if keeper is None:
            keepers[key] = task
        elif keeper.get("task_uid") != task.get("task_uid"):
            suppressed[task["task_uid"]] = keeper["task_uid"]
    return suppressed


def _google_sync_sig(task) -> str:
    """Signature of everything the Google upsert would PATCH.

    Sync used to re-PATCH every open task on every changed poll
    (and the stats card honestly said so). An unchanged task
    with a known Google id needs no PATCH: title/state/due are
    already there. External duplicate healing is the one thing
    a skipped PATCH would miss, so the heal pass forces.
    CalDAV is NOT skipped: its GET is the manual-completion
    readback (OQ-8), skipping would lose done marks.
    """
    prov = task.get("provenance") or {}
    return hashlib.sha256("|".join([
        task.get("title") or "", task.get("state") or "",
        prov.get("date") or "",
        "force" if task.get("force_add") else "",
        "preserve" if task.get("_preserve_duplicates") else "",
    ]).encode()).hexdigest()


def sync_tasks(state, config, caldav_client=None, google_client=None,
               force: bool = False) -> dict:
    """Push non-baseline tasks to CalDAV + Google; read back manual
    completion (OQ-8). Failures recorded, never raise to poller.

    Unchanged Google tasks are skipped by signature unless
    *force* (heal pass: duplicate healing must re-upsert).
    """
    cs = checklist_state(state)
    result = {"caldav": 0, "google": 0, "errors": [], "manual_done": 0,
              "suppressed_duplicates": 0, "google_skipped": 0}
    google_titles = []
    if google_client is not None:
        try:
            items = google_client.list_checklist_tasks()
            google_titles = [i.get("title", "") for i in items
                             if i.get("status") != "completed"]
            cs["google_order"] = [i.get("title", "") for i in items]
        except Exception as exc:
            result["errors"].append(f"google list: {exc}")
    canonical = {((t.get("provenance") or {}).get("date"),
                 (t.get("provenance") or {}).get("slot"))
                 for t in cs["tasks"].values() if "-tp" in t.get("task_uid", "")
                 and "-tph" not in t.get("task_uid", "")}
    force_keys = {(normalize_task_title(t.get("title")),
                   (t.get("provenance") or {}).get("date"))
                  for t in cs["tasks"].values() if t.get("force_add")}
    suppressed = duplicate_suppressed_uids(cs["tasks"].values())
    for task in cs["tasks"].values():
        if task.get("baseline") or task.get("deleted") or is_generic_task(task):
            continue  # never (re)deliver unreadable generic titles
        keeper_uid = suppressed.get(task.get("task_uid"))
        if keeper_uid:
            # Plain duplicate of an earlier open task (see
            # duplicate_suppressed_uids): stop delivering it and
            # delete its Google copy when it has its own -- never
            # the keeper's shared/healed id.
            task["suppressed_duplicate_of"] = keeper_uid
            result["suppressed_duplicates"] += 1
            keeper = cs["tasks"].get(keeper_uid) or {}
            if google_client is not None and \
                    task.get("google_task_id") != keeper.get("google_task_id"):
                try:
                    google_client.delete_checklist_task(
                        task["task_uid"], title=task.get("title"),
                        google_task_id=task.get("google_task_id"),
                        due=(task.get("provenance") or {}).get("date"))
                    task["google_task_id"] = None
                except Exception as exc:
                    result["errors"].append(
                        f"google delete duplicate {task['task_uid']}: {exc}")
            if caldav_client is not None and hasattr(
                    caldav_client, "delete_checklist_task"):
                try:
                    caldav_client.delete_checklist_task(task["task_uid"])
                except Exception as exc:
                    result["errors"].append(
                        f"caldav delete duplicate {task['task_uid']}: {exc}")
            continue
        task.pop("suppressed_duplicate_of", None)
        # A forced duplicate shares title+due with its original;
        # the original's Google upsert must not heal it away.
        task["_preserve_duplicates"] = (
            normalize_task_title(task.get("title")),
            (task.get("provenance") or {}).get("date")) in force_keys
        prov = task.get("provenance") or {}
        if "-tph" in task.get("task_uid", "") and \
                (prov.get("date"), prov.get("slot")) in canonical:
            continue  # tpN twin exists: tphN is the duplicate
        if caldav_client is not None:
            try:
                before = task.get("state")
                updated = caldav_client.upsert_checklist_task(task)
                if updated.get("state") == "done" and before != "done":
                    task["state"] = "done"
                    task["completed_at"] = updated.get("completed_at") or _now()
                    result["manual_done"] += 1
                result["caldav"] += 1
            except Exception as exc:
                result["errors"].append(f"caldav {task['task_uid']}: {exc}")
        if google_client is not None:
            sig = _google_sync_sig(task)
            if (not force and task.get("google_task_id")
                    and task.get("_google_synced_sig") == sig):
                result["google_skipped"] += 1
                continue
            try:
                task["google_task_id"] = google_client.upsert_checklist_task(task)
                task["_google_synced_sig"] = sig
                result["google"] += 1
            except Exception as exc:
                result["errors"].append(f"google {task['task_uid']}: {exc}")
    return result


def write_mirrors(state, config, dav_client, work_dir: Path) -> dict:
    """Text mirror + append-only done-log via WebDAV upload."""
    cs = checklist_state(state)
    result = {"mirror": False, "donelog": 0, "errors": []}
    done = [t for t in cs["tasks"].values() if t.get("state") == "done"]
    order = None
    if cs.get("google_order"):
        by_title = {t["title"]: t["task_uid"] for t in cs["tasks"].values()}
        order = [by_title[t] for t in cs["google_order"] if t in by_title]
    text = render_mirror(cs["tasks"], datetime.now(UTC), done=done, order=order)
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write(text)
            tmp = Path(fh.name)
        dav_client.upload(tmp, config.text_path)
        tmp.unlink(missing_ok=True)
        result["mirror"] = True
    except Exception as exc:
        result["errors"].append(f"mirror: {exc}")
    # Done-log: append lines for completions not yet logged (idempotent).
    logged = set(cs.get("donelogged") or [])
    new_lines = []
    for task in done:
        key = hashlib.sha256(
            f"{task['task_uid']}|{task.get('completed_at')}".encode()).hexdigest()
        if key not in logged:
            new_lines.append(donelog_line(task))
            logged.add(key)
    if new_lines:
        try:
            existing = ""
            dest = Path(work_dir) / "checklist-done-existing.txt"
            try:
                dav_client.download(config.donelog_path, dest)
                existing = dest.read_text(errors="replace")
            except Exception:
                existing = ""
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
                fh.write(existing + "".join(new_lines))
                tmp = Path(fh.name)
            dav_client.upload(tmp, config.donelog_path)
            tmp.unlink(missing_ok=True)
            cs["donelogged"] = sorted(logged)
            result["donelog"] = len(new_lines)
        except Exception as exc:
            result["errors"].append(f"donelog: {exc}")
    return result


def mismatch_key(task_uid: str, ocr_text) -> str:
    """Dismissal identity: same slot + same OCR reading.

    Keyed on both so a dismissed item does not reappear next
    poll, but a materially different reading of the same slot
    can queue again."""
    return f"{task_uid}|{normalize_task_title(ocr_text)}"


def resolve_mismatch(state, task_uid: str, choice: str) -> bool:
    """GUI decision: prioritize-server|prioritize-google|per-item title.
    choice is 'server', 'google:<title>', or 'dismiss'.

    Searches the top-level checklist and every per-planner scope:
    the GUI aggregates mismatches across scopes, so resolving
    only top-level left multi-planner items undecidable --
    Sean pressed Dismiss on the Jan 13 item and nothing
    happened, no feedback (2026-12-24). A mismatch whose task
    record is gone still resolves (dismissal must always work).
    The decision persists as a dismissal key (uid + OCR text)
    so the same reading never re-queues next poll."""
    root = getattr(state, "_root", None) or state.data
    scopes = [state.data]
    planners = root.get("planners")
    if isinstance(planners, dict):
        scopes += [s for s in planners.values() if isinstance(s, dict)]
    for scope in scopes:
        cs = scope.get("checklist")
        if not isinstance(cs, dict):
            continue
        task = (cs.get("tasks") or {}).get(task_uid)
        entries = [m for m in cs.get("mismatches") or []
                   if isinstance(m, dict)
                   and m.get("task_uid") == task_uid]
        if task is None and not entries:
            continue
        if task is not None and choice.startswith("google:"):
            task["title"] = choice[len("google:"):]
            task["title_source"] = "google-fuzzy"
        cs["mismatches"] = [m for m in cs.get("mismatches") or []
                            if not (isinstance(m, dict)
                                    and m.get("task_uid") == task_uid)]
        dismissed = cs.setdefault("dismissed_mismatches", [])
        known = {d.get("key") for d in dismissed if isinstance(d, dict)}
        texts = [m.get("ocr_text") for m in entries] or [
            (task or {}).get("ocr_text") or (task or {}).get("title")]
        for text in texts:
            key = mismatch_key(task_uid, text)
            if key not in known:
                dismissed.append({"key": key, "choice": choice,
                                  "at": _now()})
        cs.setdefault("decisions", []).append(
            {"task_uid": task_uid, "choice": choice, "at": _now()})
        return True
    return False


def saturday_clearing(state, google_client=None, now=None) -> dict:
    """FR-12: delete done from Google, retain server-side, idempotent."""
    cs = checklist_state(state)
    result = {"deleted_google": 0, "errors": []}
    for task in cs["tasks"].values():
        if task.get("state") != "done" or task.get("cleared"):
            continue
        if google_client is not None:
            try:
                try:
                    deleted = google_client.delete_checklist_task(
                        task["task_uid"], title=task.get("title"),
                        google_task_id=task.get("google_task_id"))
                except TypeError:
                    deleted = google_client.delete_checklist_task(task["task_uid"])
                if deleted:
                    result["deleted_google"] += 1
            except Exception as exc:
                result["errors"].append(f"clear {task['task_uid']}: {exc}")
                continue
        task["cleared"] = True
        task["cleared_at"] = now or _now()
    return result


def confirmation_annotation_id(task_uid: str, action: str) -> str:
    digest = hashlib.sha256(task_uid.encode()).hexdigest()[:12]
    return f"bps-confirm-{action}-{digest}"


def add_confirmation_mark(page, rect, task_uid: str, action: str = "synced"):
    """Stamp a small check annotation after verified delivery.
    Gated: caller must check config.confirm_marks + merge-test sign-off.
    Deterministic ID; pipeline ignores own marks (is_own_annotation)."""
    annot = page.add_freetext_annot(
        pymupdf.Rect(rect.x1 + 2, rect.y0, rect.x1 + 14, rect.y1),
        "✓", fontsize=8, text_color=(0, 0.5, 0))
    annot.set_info(title=confirmation_annotation_id(task_uid, action),
                   content=confirmation_annotation_id(task_uid, action))
    annot.update()
    return annot

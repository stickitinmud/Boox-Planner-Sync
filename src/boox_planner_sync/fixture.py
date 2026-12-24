"""Capture / replay test fixtures: rerun a real poll change offline.

Sean's ask (2026-12-24): stop re-doing device tests by hand. Arm a
capture, write on the BOOX once, and the next poll that sees a change
saves everything needed to replay that exact change later -- no
device, no WebDAV, no email/calendar delivery:

    boox-planner-sync fixture arm --name jan3-comprehensive
    # ... write on the device, let the poller run ...
    boox-planner-sync fixture replay fixtures/jan3-comprehensive
    boox-planner-sync fixture replay fixtures/jan3-comprehensive --record

A fixture directory holds:

- ``planner.pdf``      the changed planner exactly as downloaded
- ``baseline.pdf``     the previous staging copy, when one existed
                       (the poller overwrites staging each poll, so
                       the pre-download file is the prior version)
- ``state-before.json`` deep copy of the poller state *before* the
                       change was processed (baseline signatures,
                       SEQUENCEs, sent-object log, ...)
- ``meta.json``        planner path/name, etag, capture date (the
                       ``today`` replay must use), output prefix,
                       flood-guard settings, file hashes
- ``expected.json``    optional semantic summary written by
                       ``replay --record``; later replays compare
                       against it and exit non-zero on a mismatch

Replay runs only :func:`boox_planner_sync.pipeline.process` against a
throwaway copy of ``state-before.json``. It never touches WebDAV,
SMTP, Google, Graph or CalDAV, and never mutates the fixture, so the
same capture can be replayed after every code change. OCR is off by
default in replay (deterministic, no engine dependency); pass
``--ocr`` to allow the configured engine.

Fixtures contain real handwriting and real state: they are local
test data, gitignored (``fixtures/``), and must never be committed
or shared. Capture is one-shot: arming saves the *next* changed
planner only, then disarms, even if processing that change fails.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
from datetime import date, datetime
from pathlib import Path

from .pipeline import DEFAULT_MAX_DAYS_PER_RUN, RunResult, process
from .state import State

FIXTURE_VERSION = 1
ARM_KEY = "capture_next_fixture"
DEFAULT_FIXTURE_DIR = Path("fixtures")


class FixtureError(RuntimeError):
    pass


def _safe_name(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-.")
    if not slug or slug in (".", ".."):
        raise FixtureError(f"bad fixture name: {name!r}")
    return slug


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def arm_capture(
    state: State,
    name: str,
    fixture_dir: Path | str = DEFAULT_FIXTURE_DIR,
) -> dict:
    """Arm one-shot capture of the next changed planner poll.

    Stored in the root state so any planner (folder mode included)
    can satisfy it; the first changed planner wins and disarms.
    """
    arm = {
        "name": _safe_name(name),
        "dir": str(Path(fixture_dir)),
        "armed_at": datetime.now().isoformat(timespec="seconds"),
    }
    state._root[ARM_KEY] = arm
    state.save()
    return arm


def armed_capture(state: State) -> dict | None:
    arm = state._root.get(ARM_KEY)
    return arm if isinstance(arm, dict) and arm.get("name") else None


def disarm_capture(state: State) -> None:
    state._root.pop(ARM_KEY, None)
    state.save()


def write_fixture(
    dest: Path,
    planner_pdf: Path,
    *,
    state_before: dict,
    planner_name: str,
    baseline_pdf: Path | None = None,
    planner_path: str | None = None,
    etag: str | None = None,
    output_prefix: str | None = None,
    force_work: bool = False,
    allow_backfill: bool = False,
    max_days_per_run: int = DEFAULT_MAX_DAYS_PER_RUN,
    today: date | None = None,
    overwrite: bool = False,
) -> Path:
    """Write one fixture directory. Refuses to clobber unless asked."""
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()) and not overwrite:
        raise FixtureError(
            f"fixture already exists: {dest} (pass --overwrite to replace it)"
        )
    if not Path(planner_pdf).exists():
        raise FixtureError(f"planner PDF not found: {planner_pdf}")
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(planner_pdf, dest / "planner.pdf")
    files = {"planner.pdf": _sha256(dest / "planner.pdf")}
    if baseline_pdf is not None and Path(baseline_pdf).exists():
        shutil.copyfile(baseline_pdf, dest / "baseline.pdf")
        files["baseline.pdf"] = _sha256(dest / "baseline.pdf")
    # The arm itself is not part of the replayed world.
    snapshot = copy.deepcopy(state_before)
    snapshot.pop(ARM_KEY, None)
    (dest / "state-before.json").write_text(json.dumps(snapshot, indent=1))
    meta = {
        "fixture_version": FIXTURE_VERSION,
        "name": dest.name,
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "today": (today or date.today()).isoformat(),
        "planner_name": planner_name,
        "planner_path": planner_path,
        "etag": etag,
        "output_prefix": output_prefix or "",
        "force_work": bool(force_work),
        "allow_backfill": bool(allow_backfill),
        "max_days_per_run": int(max_days_per_run),
        "has_baseline_pdf": "baseline.pdf" in files,
        "sha256": files,
        "note": "local test data: real handwriting + state; never commit/share",
    }
    (dest / "meta.json").write_text(json.dumps(meta, indent=1))
    return dest


def capture_from_poll(
    state: State,
    *,
    planner_path: str,
    staging_pdf: Path,
    baseline_pdf: Path | None,
    etag: str | None,
    output_prefix: str | None,
    force_work: bool,
    allow_backfill: bool,
    max_days_per_run: int,
) -> Path | None:
    """Poller hook: if armed, snapshot this change and disarm.

    Called after download, before process(), with the pre-download
    staging file as baseline. Disarms (and persists) even when the
    write fails partway is *not* wanted -- a failed capture stays
    armed for the next change; a successful one disarms before
    process() runs, so a processing failure cannot recapture and
    overwrite the evidence on the retry poll.
    """
    arm = armed_capture(state)
    if arm is None:
        return None
    dest = Path(arm.get("dir") or DEFAULT_FIXTURE_DIR) / _safe_name(arm["name"])
    write_fixture(
        dest,
        staging_pdf,
        state_before=state._root,
        planner_name=planner_path.rsplit("/", 1)[-1],
        baseline_pdf=baseline_pdf,
        planner_path=planner_path,
        etag=etag,
        output_prefix=output_prefix,
        force_work=force_work,
        allow_backfill=allow_backfill,
        max_days_per_run=max_days_per_run,
        overwrite=True,
    )
    disarm_capture(state)
    return dest


def summarize(result: RunResult, out_dir: Path) -> dict:
    """Deterministic semantic summary (no timestamps / PDF bytes).

    Extract PDFs and ICS DTSTAMPs are not byte-stable across runs,
    so expected.json compares what the run *meant*: changed pages,
    days, kinds, routes, SEQUENCEs, timed blocks, output filenames.
    """
    outputs = sorted(
        str(p.relative_to(out_dir))
        for p in Path(out_dir).rglob("*")
        if p.is_file() and p.name != "manifest.json"
    )
    return {
        "changed_pages": [p + 1 for p in result.changed],
        "initialized": result.initialized,
        "swapped": result.swapped,
        "baseline_adopted": result.baseline_adopted,
        "suppressed_historical_days": result.suppressed_historical_days,
        "suppressed_historical_pages": result.suppressed_historical_pages,
        "unmapped_changed_pages": [p + 1 for p in result.unmapped_changed],
        "days": [
            {
                "date": day.date.isoformat(),
                "pages": [p + 1 for p in day.pages],
                "kinds": list(day.kinds),
                "routes": list(day.routes),
                "sequence": day.sequence,
                "skipped_erasure": day.skipped_erasure,
                "timed_ics": sorted(p.name for p in day.timed_ics_paths),
                "event_uids": sorted(day.event_uids),
                "conflict": day.conflict,
            }
            for day in result.days
        ],
        "pages": [
            {
                "page": page.page + 1,
                "kind": page.kind,
                "routes": list(page.routes),
                "ranges": page.ranges,
            }
            for page in result.pages
        ],
        "outputs": outputs,
    }


def replay_fixture(
    fixture_dir: Path,
    out_dir: Path,
    *,
    ocr: bool = False,
    record: bool = False,
) -> tuple[dict, list[str]]:
    """Replay a fixture offline. Returns (summary, mismatches).

    State is copied into ``out_dir`` first; the fixture is read-only
    unless *record* writes ``expected.json`` into it.
    """
    fixture_dir = Path(fixture_dir)
    meta_path = fixture_dir / "meta.json"
    planner = fixture_dir / "planner.pdf"
    if not meta_path.exists() or not planner.exists():
        raise FixtureError(
            f"not a fixture directory (need meta.json + planner.pdf): {fixture_dir}"
        )
    meta = json.loads(meta_path.read_text())
    for name, digest in (meta.get("sha256") or {}).items():
        path = fixture_dir / name
        if not path.exists() or _sha256(path) != digest:
            raise FixtureError(f"fixture file missing or altered: {name}")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / "state-replay.json"
    before = fixture_dir / "state-before.json"
    if before.exists():
        shutil.copyfile(before, state_path)
    else:
        state_path.write_text("{}")
    baseline = fixture_dir / "baseline.pdf"
    # Only hand process() the baseline PDF when the snapshot has no
    # baseline signatures of its own; otherwise state is the truth
    # the live poll diffed against, and baseline.pdf is evidence.
    snapshot = json.loads(state_path.read_text() or "{}")
    has_state_baseline = bool(
        snapshot.get("baseline_signatures")
        or any(
            isinstance(scope, dict) and scope.get("baseline_signatures")
            for scope in (snapshot.get("planners") or {}).values()
        )
    )
    # Multi-planner state scopes baselines per planner path; replay
    # must process through the same scope the poll used.
    state = State(state_path)
    planner_path = meta.get("planner_path")
    if planner_path and (snapshot.get("planners") or {}).get(planner_path) is not None:
        state = state.for_planner(planner_path)
    result = process(
        planner,
        out_dir,
        state,
        baseline_pdf=baseline if baseline.exists() and not has_state_baseline else None,
        ocr_enabled=bool(ocr),
        today=date.fromisoformat(meta["today"]) if meta.get("today") else None,
        force_work=bool(meta.get("force_work")),
        output_prefix=meta.get("output_prefix") or None,
        planner_name=meta.get("planner_name"),
        allow_backfill=bool(meta.get("allow_backfill")),
        max_days_per_run=int(meta.get("max_days_per_run") or DEFAULT_MAX_DAYS_PER_RUN),
    )
    summary = summarize(result, out_dir)
    mismatches: list[str] = []
    expected_path = fixture_dir / "expected.json"
    if record:
        expected_path.write_text(json.dumps(summary, indent=1, sort_keys=True))
    elif expected_path.exists():
        expected = json.loads(expected_path.read_text())
        if expected != summary:
            for key in sorted(set(expected) | set(summary)):
                if expected.get(key) != summary.get(key):
                    mismatches.append(
                        f"{key}: expected {expected.get(key)!r}, got {summary.get(key)!r}"
                    )
    return summary, mismatches

"""Async processor job for indexed/general notes (Sean, 2026-12-25).

Full-page OCR of many indexed note pages (a 3-hour meeting) is
slow; it must not block the day job (ICS / Top Priorities /
reflect / More), which runs relatively quickly. So the poller:

1. processes the day material and delivers it as usual,
2. snapshots ONLY the touched indexed pages (with ink
   annotations) into a job folder -- extracts are flattened, so
   OCR needs the strokes, and the staging planner may be
   overwritten by the next poll,
3. after its final state save, spawns this job as a detached
   subprocess (``boox-planner-sync notes-job <job.json>``) and
   returns. The poll is a systemd oneshot; a thread would die
   with it, a detached process survives.

The job OCRs every snapshotted page (line segmentation +
long-line chunking), sends ONE aggregate email per route with
all OCR sections and all extract PDFs, marks the outbox entries
delivered, and removes its job folder. Failure queues the
aggregate in pending_deliveries (retry next poll) and keeps the
job folder for inspection. No secrets in the job file: email/OCR
config comes from the environment/.env in the subprocess.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pymupdf


def _page_record(page, outbox_key: str) -> dict:
    return {
        "page": page.page, "kind": page.kind,
        "meta": dict(getattr(page, "meta", None) or {}),
        "extract_path": str(page.extract_path) if page.extract_path else None,
        "entry_ics_paths": [str(x) for x in page.entry_ics_paths or []],
        "index_records": list(page.index_records or []),
        "index_title": page.index_title,
        "index_date": page.index_date,
        "provenance": getattr(page, "provenance", None) or {},
        "routes": list(page.routes or ["personal"]),
        "output_prefix": getattr(page, "output_prefix", "") or "",
        "outbox_key": outbox_key,
    }


def create_job(planner_pdf: Path, pages, state_path: Path,
               job_root: Path, output_prefix: str = "") -> Path | None:
    """Snapshot touched indexed pages + write job.json. None if no pages."""
    note_pages = [p for p in pages if p.kind in ("note", "notes-index")]
    if not note_pages:
        return None
    job_dir = Path(job_root) / f"notes-job-{int(time.time() * 1000)}"
    job_dir.mkdir(parents=True, exist_ok=True)
    source = job_dir / "source.pdf"
    with pymupdf.open(planner_pdf) as doc:
        doc.select([p.page for p in note_pages])
        doc.save(source)
    records = []
    for i, page in enumerate(note_pages):
        key = f"page-{page.page + 1}"
        rec = _page_record(
            page, f"{output_prefix}:{key}" if output_prefix else key)
        rec["source_page"] = i  # index into snapshot source.pdf
        records.append(rec)
    job = {"pages": records, "state_path": str(state_path),
           "source_pdf": str(source)}
    job_path = job_dir / "job.json"
    job_path.write_text(json.dumps(job, indent=1))
    return job_path


def spawn_job(job_path: Path) -> subprocess.Popen:
    """Detached subprocess; survives the oneshot poll exiting."""
    log = open(Path(job_path).parent / "job.log", "ab")
    return subprocess.Popen(
        [sys.executable, "-m", "boox_planner_sync.cli",
         "notes-job", str(job_path)],
        stdout=log, stderr=log, stdin=subprocess.DEVNULL,
        start_new_session=True, close_fds=True)


def run_job(job_path: Path, ocr_fn=None, smtp_factory=None,
            email_config=None) -> dict:
    """OCR snapshotted pages, send ONE aggregate email per route."""
    from .email_delivery import SmtpConfig, deliver_pages_detailed
    from .notes_ocr import full_page_markdown, notes_ocr_mode
    from .ocr import ocr_disabled, ocr_fn_for_cmd
    from .outbox import mark_delivered
    from .pipeline import PageResult
    from .state import State

    job_path = Path(job_path)
    job = json.loads(job_path.read_text())
    config = email_config or SmtpConfig.from_env()
    pages = []
    with pymupdf.open(job["source_pdf"]) as doc:
        for rec in job["pages"]:
            page = PageResult(
                page=rec["page"], kind=rec["kind"], meta=rec.get("meta") or {},
                extract_path=Path(rec["extract_path"])
                if rec.get("extract_path") else None,
                entry_ics_paths=[Path(x) for x in rec.get("entry_ics_paths") or []],
                index_records=rec.get("index_records") or [],
                index_title=rec.get("index_title"),
                index_date=rec.get("index_date"),
                provenance=rec.get("provenance") or {},
                routes=rec.get("routes") or ["personal"],
                output_prefix=rec.get("output_prefix") or "")
            if notes_ocr_mode() != "off" and not ocr_disabled():
                fn = ocr_fn or ocr_fn_for_cmd(None)
                reports: list = []
                md, html = full_page_markdown(
                    doc[rec["source_page"]], ocr_fn=fn,
                    reports=reports, context=rec["kind"])
                page.notes_markdown, page.notes_html = md, html
                page.ocr_reports = reports
            pages.append(page)
    state = State(Path(job["state_path"]))
    detail = deliver_pages_detailed(
        config, pages, smtp_factory=smtp_factory, state=state)
    for rec in job["pages"]:
        for route, ok in (detail.get("notes") or {}).items():
            if ok and route in (rec.get("routes") or ["personal"]):
                mark_delivered(state, rec["outbox_key"], f"email:{route}")
    state.save()
    if detail.get("notes") and all(detail["notes"].values()):
        shutil.rmtree(job_path.parent, ignore_errors=True)
    return detail

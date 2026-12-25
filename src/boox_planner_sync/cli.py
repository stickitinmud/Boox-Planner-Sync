"""Command line interface.

Local mode (no server needed):
    boox-planner-sync process NEW.pdf --baseline OLD.pdf --out out/ --state state/state.json
    boox-planner-sync map PLANNER.pdf
    boox-planner-sync ocr-test PLANNER.pdf --page 73   # glyph/OCR calibration

Poller mode (WebDAV, config via env vars, see .env.example):
    boox-planner-sync poll --once
    boox-planner-sync poll
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pymupdf

from . import __version__
from .glyphs import configured_ocr_glyph, glyph_dump, page_glyphs, parse_time_labels
from .ocr import ocr_disabled, ocr_page
from .pagemap import derive_page_map
from .pipeline import DEFAULT_MAX_DAYS_PER_RUN, FloodGuardError, process
from .state import State
from .webdav import Config, Poller, status_line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="boox-planner-sync")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_map = sub.add_parser("map", help="derive and print the page map / meta TOC")
    p_map.add_argument("planner", help="local PDF path, or WebDAV path with --webdav")
    p_map.add_argument("--toc", action="store_true", help="print full meta table of contents JSON")
    p_map.add_argument("--summary", action="store_true", help="print TOC summary only")
    p_map.add_argument(
        "--webdav", action="store_true",
        help="download planner from configured WebDAV (.env) first",
    )

    p_proc = sub.add_parser("process", help="diff a planner PDF, emit extracts+ICS")
    p_proc.add_argument("new_pdf")
    p_proc.add_argument("--baseline", help="baseline planner PDF (first run)")
    p_proc.add_argument("--out", default="out")
    p_proc.add_argument("--state", default="state/state.json")
    p_proc.add_argument("--extract-base-url")
    p_proc.add_argument(
        "--backfill", action="store_true",
        help="explicit opt-in: emit historical ink on swap/registration diff",
    )
    p_proc.add_argument(
        "--max-days", type=int, default=DEFAULT_MAX_DAYS_PER_RUN,
        help=f"flood-guard cap on days emitted in one run (default {DEFAULT_MAX_DAYS_PER_RUN})",
    )

    p_ocr = sub.add_parser("ocr-test", help="show margin glyphs + OCR for one page (calibration)")
    p_ocr.add_argument("planner")
    p_ocr.add_argument("--page", type=int, required=True, help="1-based page number")

    p_learn = sub.add_parser(
        "ocr-learn",
        help="teach personal lexicon/calibration from a correction")
    p_learn.add_argument("--raw", required=True,
                         help="what OCR read, e.g. '0ver the hill'")
    p_learn.add_argument("--corrected", required=True,
                         help="what was actually written")
    p_learn.add_argument("--confidence", type=float, default=None,
                         help="engine confidence 0..1, if known")
    p_learn.add_argument("--context", default="")
    p_learn.add_argument("--file", default=None,
                         help="lexicon file (default BPS_OCR_LEXICON_FILE "
                              "or state/ocr-lexicon.json)")
    p_cal = sub.add_parser(
        "ocr-calibration",
        help="personal lexicon size + confidence calibration report")
    p_cal.add_argument("--file", default=None)
    p_dump = sub.add_parser("glyph-dump", help="dump every stroke rect + claiming detector")
    p_dump.add_argument("planner")
    p_dump.add_argument("--page", type=int, required=True, help="1-based page number")

    p_poll = sub.add_parser("poll", help="WebDAV poller (env config)")
    p_poll.add_argument("--once", action="store_true")
    p_poll.add_argument("--state", default="state/state.json")
    p_poll.add_argument("--work-dir", default="state/work")
    p_poll.add_argument(
        "--backfill", action="store_true",
        help="explicit opt-in for this run: emit historical ink (see BPS_ALLOW_BACKFILL)",
    )
    p_poll.add_argument(
        "--max-days", type=int, default=None,
        help="flood-guard cap for this run (default BPS_MAX_DAYS_PER_POLL or 10)",
    )

    p_gauth = sub.add_parser(
        "google-auth", help="OAuth installed-app flow -> token file for Google adapter"
    )
    p_gauth.add_argument("client_json", help="Desktop-app OAuth client JSON from Google Cloud")
    p_gauth.add_argument(
        "--token-file",
        default=None,
        help="default: BPS_GOOGLE_TOKEN_FILE or ~/.config/boox-planner-sync/google-token.json",
    )
    p_gauth.add_argument("--port", type=int, default=8765, help="loopback redirect port")
    p_gauth.add_argument(
        "--manual", action="store_true", help="open URL on phone, paste redirect URL back"
    )

    p_msauth = sub.add_parser(
        "graph-auth", help="Microsoft device-code OAuth -> token file for Graph adapter"
    )
    p_msauth.add_argument(
        "--client-id",
        default=None,
        help="Azure app registration client ID (default: BPS_GRAPH_CLIENT_ID)",
    )
    p_msauth.add_argument(
        "--tenant",
        default=None,
        help="tenant ID/domain (default: BPS_GRAPH_TENANT or organizations)",
    )
    p_msauth.add_argument(
        "--token-file",
        default=None,
        help="default: BPS_GRAPH_TOKEN_FILE or ~/.config/boox-planner-sync/graph-token.json",
    )
    sub.add_parser("graph-status", help="resolve Graph calendar/tasks target (env config)")

    sub.add_parser("caldav-status", help="check CalDAV task-list collection (env config)")
    p_cs = sub.add_parser("checklist-status", help="read-only running checklist report")
    p_cs.add_argument("--state", default="state/state.json")
    p_v = sub.add_parser("verify", help="cross-check extract PDF vs ICS vs OCR")
    p_v.add_argument("--extract", default=None)
    p_v.add_argument("--ics", action="append", default=[])
    p_v.add_argument("--ocr", default=None, help="OCR text file")
    p_v.add_argument("--date", default=None, help="expected YYYY-MM-DD")
    p_co = sub.add_parser("carryover", help="Saturday carry-over (dry-run default)")
    p_co.add_argument("--state", default="state/state.json")
    p_co.add_argument("--yes", action="store_true",
                      help="actually render (still gated by merge test)")
    p_co.add_argument("--date", default=None, help="YYYY-MM-DD override for testing")
    p_gui = sub.add_parser("gui", help="responsive LAN web GUI (status, pull+poll, logs)")
    p_gui.add_argument("--host", default=None, help="default: BPS_GUI_HOST or 0.0.0.0")
    p_gui.add_argument("--port", type=int, default=None, help="default: BPS_GUI_PORT or 8766")
    p_gui.add_argument("--repo", default=None, help="checkout path (default: cwd)")
    p_gui.add_argument("--state", default=None, help="state.json path")
    p_fx = sub.add_parser(
        "fixture",
        help="capture next poll change as a replayable test fixture / replay it offline",
    )
    fx_sub = p_fx.add_subparsers(dest="fixture_command", required=True)
    p_fx_arm = fx_sub.add_parser(
        "arm", help="capture the NEXT changed planner poll, then disarm"
    )
    p_fx_arm.add_argument("--name", required=True, help="fixture name, e.g. jan3-comprehensive")
    p_fx_arm.add_argument("--dir", default="fixtures", help="fixture root (default fixtures/)")
    p_fx_arm.add_argument("--state", default="state/state.json")
    p_fx_status = fx_sub.add_parser("status", help="show armed capture, if any")
    p_fx_status.add_argument("--state", default="state/state.json")
    p_fx_disarm = fx_sub.add_parser("disarm", help="cancel an armed capture")
    p_fx_disarm.add_argument("--state", default="state/state.json")
    p_fx_cap = fx_sub.add_parser(
        "capture", help="capture a fixture from local PDFs + state right now"
    )
    p_fx_cap.add_argument("planner", help="changed planner PDF")
    p_fx_cap.add_argument("--name", required=True)
    p_fx_cap.add_argument("--dir", default="fixtures")
    p_fx_cap.add_argument("--baseline", help="previous planner PDF")
    p_fx_cap.add_argument("--state", default="state/state.json")
    p_fx_cap.add_argument("--overwrite", action="store_true")
    p_fx_replay = fx_sub.add_parser(
        "replay", help="replay a fixture offline (no WebDAV/email/calendar)"
    )
    p_fx_replay.add_argument("fixture", help="fixture directory")
    p_fx_replay.add_argument("--out", default=None, help="default: <fixture>-replay-out/")
    p_fx_replay.add_argument(
        "--record", action="store_true",
        help="write expected.json from this replay (later replays compare)",
    )
    p_fx_replay.add_argument(
        "--ocr", action="store_true",
        help="allow configured OCR engine (default off: deterministic)",
    )
    p_notes_job = sub.add_parser(
        "notes-job",
        help="async indexed-notes processor: OCR snapshotted pages, "
             "send one aggregate email (spawned by the poller)")
    p_notes_job.add_argument("job", help="job.json written by the poller")
    sub.add_parser("google-status", help="resolve Google calendar/tasks target (env config)")
    p_cleanup = sub.add_parser(
        "google-cleanup",
        help="delete ONLY [boox-planner-sync] tagged events from the target calendar",
    )
    p_cleanup.add_argument("--dry-run", action="store_true", help="list, delete nothing")
    p_cleanup.add_argument("--yes", action="store_true", help="confirm deletion")

    args = parser.parse_args(argv)

    if args.command == "notes-job":
        from .envfile import load_env_file
        from .notes_job import run_job

        load_env_file()
        detail = run_job(Path(args.job))
        print(f"indexed notes job: {detail}")
        return 0 if detail.get("notes") and all(
            detail["notes"].values()) else 1

    if args.command == "map":
        planner_path = Path(args.planner)
        if args.webdav:
            import tempfile

            from .envfile import load_env_file
            from .webdav import HttpDavClient

            load_env_file()
            planner_path = Path(tempfile.mkdtemp()) / Path(args.planner).name
            HttpDavClient(Config.from_env()).download(args.planner, planner_path)
        with pymupdf.open(planner_path) as doc:
            page_map = derive_page_map(doc)
        if args.toc:
            print(json.dumps(page_map.meta_toc(planner_path.name), indent=1))
        elif args.summary:
            print(json.dumps(page_map.toc_summary(), indent=1))
        else:
            summary = {
                "fingerprint": page_map.fingerprint,
                "dates": [d.isoformat() for d in page_map.dates()],
                "mapped_pages": sum(
                    1 for p in page_map.pages.values() if p.date is not None
                ),
                "total_pages": len(page_map.pages),
                "toc": page_map.toc_summary(),
            }
            print(json.dumps(summary, indent=1))
        return 0

    if args.command == "process":
        try:
            result = process(
                Path(args.new_pdf),
                Path(args.out),
                State(Path(args.state)),
                baseline_pdf=Path(args.baseline) if args.baseline else None,
                extract_base_url=args.extract_base_url,
                allow_backfill=args.backfill,
                max_days_per_run=args.max_days,
            )
        except FloodGuardError as exc:
            print(str(exc))
            return 2
        if result.initialized:
            print("initialized baseline; no extracts emitted")
            if result.suppressed_historical_pages:
                print(
                    f"suppressed {result.suppressed_historical_days} historical day(s)/"
                    f"{result.suppressed_historical_pages} ink page(s); "
                    "backfill is opt-in (--backfill)"
                )
        for day in result.days:
            if day.skipped_erasure:
                print(f"{day.date}: erasure only, existing entry kept")
            else:
                print(
                    f"{day.date}: pages {[p + 1 for p in day.pages]} "
                    f"({', '.join(day.kinds)}), SEQUENCE {day.sequence}"
                )
                for line in day.ocr_lines:
                    print(f"  OCR {line}")
        if result.unmapped_changed:
            print(f"unmapped changed pages: {[p + 1 for p in result.unmapped_changed]}")
        return 0

    if args.command == "ocr-test":
        with pymupdf.open(args.planner) as doc:
            if not 1 <= args.page <= doc.page_count:
                print(f"page {args.page} out of range (1-{doc.page_count})")
                return 2
            page = doc[args.page - 1]
            rows = parse_time_labels(page)
            if not rows:
                print(f"page {args.page}: no time labels found; not a schedule day page?")
                return 0
            print(
                f"page {args.page}: {len(rows)} hour rows "
                f"({rows[0].display}-{rows[-1].display}), "
                f"OCR glyph: {configured_ocr_glyph()}"
            )
            glyphs = page_glyphs(page, rows)
            if not glyphs:
                print("no margin glyphs detected")
            for glyph in glyphs:
                where = (
                    f"item {glyph.item_index} ({glyph.zone})"
                    if glyph.item_index is not None
                    else glyph.row.display
                    if glyph.row is not None
                    else glyph.zone
                )
                print(f"  {glyph.kind} at {where}")
            if ocr_disabled():
                print("OCR is disabled (BPS_OCR=off / BPS_OCR_CMD=off); glyphs only")
                return 0
            for entry in ocr_page(page, rows=rows, glyphs=glyphs):
                if entry.line:
                    conf = (f" [confidence {entry.confidence:.0%}]"
                            if entry.confidence is not None else "")
                    print(f"OCR {entry.line}{conf}")
                    if entry.tokens:
                        print("  tokens: " + " ".join(
                            f"{t['text']!r}="
                            f"{t['probability']:.0%}"
                            if t.get("probability") is not None
                            else f"{t['text']!r}=?"
                            for t in entry.tokens))
                    weak = entry.weakest_token
                    if weak and weak.get("probability") is not None:
                        print(f"  weakest token (raw reading): {weak['text']!r} "
                              f"{weak['probability']:.0%} at "
                              f"position {weak.get('position')}")
                    for alt in entry.alternatives:
                        print(f"  alt: {alt.get('text')!r} "
                              f"{alt.get('confidence')}")
                else:
                    print(
                        f"OCR {entry.row.display}: unavailable "
                        "(see stderr; is tesseract installed / "
                        "BPS_OCR_CMD set?)"
                    )
        return 0

    if args.command == "ocr-learn":
        from .calibration import calibration_stats, learn_correction

        data = learn_correction(args.raw, args.corrected,
                                confidence=args.confidence,
                                context=args.context, path=args.file)
        stats = calibration_stats(data)
        print(f"learned: {args.raw!r} -> {args.corrected!r}")
        print(f"personal words: {stats['words']}, "
              f"correction rules: {stats['corrections']}, "
              f"samples: {stats['samples']}")
        return 0

    if args.command == "ocr-calibration":
        from .calibration import calibration_stats, lexicon_path

        stats = calibration_stats(path=args.file)
        print(f"lexicon: {args.file or lexicon_path()}")
        print(f"personal words: {stats['words']}, "
              f"correction rules: {stats['corrections']}, "
              f"samples: {stats['samples']} "
              f"({stats['confidence_samples']} with confidence)")
        if stats["exact_rate"] is not None:
            print(f"raw readings already exact: "
                  f"{stats['exact_rate']:.0%}")
        for b in stats["bins"]:
            if b["n"]:
                print(f"  confidence {b['lo']:.0%}-{b['hi']:.0%}: "
                      f"n={b['n']} mean={b['mean_confidence']:.0%} "
                      f"accuracy={b['accuracy']:.0%}")
        if not stats["confidence_samples"]:
            print("  no confidence samples yet: correct readings "
                  "with ocr-learn --confidence <0..1>")
        return 0

    if args.command == "glyph-dump":
        with pymupdf.open(args.planner) as doc:
            if not 1 <= args.page <= doc.page_count:
                print(f"page {args.page} out of range (1-{doc.page_count})")
                return 2
            for line in glyph_dump(doc[args.page - 1]):
                print(line)
        return 0

    if args.command == "poll":
        # .env (when present) is authoritative for BPS_*: a line
        # deleted from the file must not survive as a stale exported
        # shell variable (see envfile.py).
        from .envfile import load_env_file

        load_env_file()
        # Config first: invalid env config fails fast before any polling.
        # Retry warnings go to stderr via logging (timestamped); status
        # lines go to stdout, plain text unless BPS_LOG_FORMAT=json.
        config = Config.from_env()
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        if args.backfill:
            config.allow_backfill = True
        if args.max_days is not None:
            config.max_days_per_poll = args.max_days
        poller = Poller(config, State(Path(args.state)), Path(args.work_dir))
        if args.once:
            try:
                result = poller.poll_once()
            except FloodGuardError as exc:
                print(str(exc))
                return 2
            message = "no change" if result is None else f"processed {len(result.days)} day(s)"
            print(status_line(message, config.log_format))
        else:
            poller.run_forever()
        return 0

    if args.command == "checklist-status":
        state = State(Path(args.state))
        cs = state.data.get("checklist") or {}
        tasks = cs.get("tasks") or {}
        print(f"checklist tasks: {len(tasks)}")
        print(f"open: {sum(1 for t in tasks.values() if t.get('state')=='open')}")
        print(f"done: {sum(1 for t in tasks.values() if t.get('state')=='done')}")
        print(f"mismatches: {len(cs.get('mismatches') or [])}")
        print(f"baseline_adopted: {bool(cs.get('baseline_adopted'))}")
        print(f"merge_test_passed: {bool(cs.get('merge_test_passed'))}")
        return 0

    if args.command == "verify":
        from .verify import verify_objects
        ocr_lines = (Path(args.ocr).read_text().splitlines()
                     if args.ocr else [])
        problems = verify_objects(args.extract, args.ics, ocr_lines,
                                  expected_date=args.date)
        for problem in problems:
            print(f"MISMATCH: {problem}")
        print("verify: consistent" if not problems
              else f"verify: {len(problems)} mismatch(es)")
        return 0 if not problems else 1

    if args.command == "carryover":
        from datetime import datetime as _dt
        from .carryover import run_carryover
        from .checklist import ChecklistConfig
        state = State(Path(args.state))
        now = _dt.fromisoformat(args.date + "T21:30:00") if args.date else _dt.now()
        result = run_carryover(state, ChecklistConfig.from_env(),
                               now=now, dry_run=not args.yes)
        print(json.dumps(result, default=str, indent=2))
        if args.yes:
            state.save()
        return 0

    if args.command == "fixture":
        from .fixture import (
            FixtureError,
            arm_capture,
            armed_capture,
            disarm_capture,
            replay_fixture,
            write_fixture,
        )

        try:
            if args.fixture_command == "arm":
                arm = arm_capture(State(Path(args.state)), args.name, Path(args.dir))
                print(
                    f"fixture capture armed: {arm['name']} -> {arm['dir']}/{arm['name']} "
                    "(next changed planner poll; one-shot)"
                )
                return 0
            if args.fixture_command == "status":
                arm = armed_capture(State(Path(args.state)))
                print(json.dumps(arm, indent=1) if arm else "no fixture capture armed")
                return 0
            if args.fixture_command == "disarm":
                disarm_capture(State(Path(args.state)))
                print("fixture capture disarmed")
                return 0
            if args.fixture_command == "capture":
                state = State(Path(args.state))
                dest = write_fixture(
                    Path(args.dir) / args.name,
                    Path(args.planner),
                    state_before=state._root,
                    planner_name=Path(args.planner).name,
                    baseline_pdf=Path(args.baseline) if args.baseline else None,
                    overwrite=args.overwrite,
                )
                print(f"fixture captured: {dest}")
                return 0
            if args.fixture_command == "replay":
                fixture_dir = Path(args.fixture)
                out = Path(args.out) if args.out else Path(f"{fixture_dir}-replay-out")
                summary, mismatches = replay_fixture(
                    fixture_dir, out, ocr=args.ocr, record=args.record
                )
                print(json.dumps(summary, indent=1, sort_keys=True))
                print(f"replay output: {out}")
                if args.record:
                    print(f"expected recorded: {fixture_dir / 'expected.json'}")
                for mismatch in mismatches:
                    print(f"MISMATCH: {mismatch}")
                if mismatches:
                    return 1
                if (fixture_dir / "expected.json").exists() and not args.record:
                    print("replay matches expected.json")
                return 0
        except FixtureError as exc:
            print(str(exc))
            return 2
        return 1

    if args.command == "gui":
        from .gui import serve

        return serve(
            host=args.host,
            port=args.port,
            repo=Path(args.repo) if args.repo else None,
            state_path=Path(args.state) if args.state else None,
        )

    if args.command == "google-auth":
        import os

        from .google_adapter import GoogleError
        from .google_auth import DEFAULT_TOKEN_FILE, run_google_auth

        token_file = (
            args.token_file or os.environ.get("BPS_GOOGLE_TOKEN_FILE") or DEFAULT_TOKEN_FILE
        )
        try:
            run_google_auth(args.client_json, token_file, port=args.port, manual=args.manual)
        except GoogleError as exc:
            print(f"google-auth failed: {exc}")
            return 2
        return 0

    if args.command == "graph-auth":
        import os

        from .graph_adapter import GraphError
        from .graph_auth import DEFAULT_TENANT, DEFAULT_TOKEN_FILE, run_graph_auth

        try:
            run_graph_auth(
                args.client_id or os.environ.get("BPS_GRAPH_CLIENT_ID"),
                tenant=args.tenant or os.environ.get("BPS_GRAPH_TENANT") or DEFAULT_TENANT,
                token_file=args.token_file
                or os.environ.get("BPS_GRAPH_TOKEN_FILE")
                or DEFAULT_TOKEN_FILE,
            )
        except GraphError as exc:
            print(f"graph-auth failed: {exc}")
            return 2
        return 0

    if args.command == "graph-status":
        from .graph_adapter import GraphClient, GraphConfig, GraphError

        config = GraphConfig.from_env()
        if not config.enabled:
            print("Graph adapter off: set BPS_GRAPH_TOKEN_FILE (run graph-auth)")
            return 2
        client = GraphClient(config)
        try:
            print(f"calendar: {config.calendar_name} -> {client.calendar_id()}")
            print(f"tasks list: {client.tasks_list_id()}")
        except GraphError as exc:
            print(f"graph-status failed: {exc}")
            return 2
        return 0

    if args.command == "caldav-status":
        from .caldav_adapter import CaldavClient, CaldavConfig, CaldavError

        config = CaldavConfig.from_env()
        if not config.enabled:
            print(
                "CalDAV adapter off: set BPS_CALDAV_URL, BPS_CALDAV_USER, "
                "BPS_CALDAV_PASSWORD (BPS_CALDAV_LIST optional)"
            )
            return 2
        client = CaldavClient(config)
        try:
            exists = client.check_collection()
        except CaldavError as exc:
            print(f"caldav-status failed: {exc}")
            return 2
        print(f"collection: {client.collection_url()}")
        print("exists" if exists else "missing (created on first work task)")
        return 0

    if args.command in ("google-status", "google-cleanup"):
        from .google_adapter import GoogleClient, GoogleConfig

        config = GoogleConfig.from_env()
        if not config.enabled:
            print("Google adapter off: set BPS_GOOGLE_TOKEN_FILE")
            return 2
        client = GoogleClient(config)
        if args.command == "google-status":
            print(f"calendar: {config.calendar_name} -> {client.calendar_id()}")
            print(f"tasks list: {client.tasks_list_id()}")
            print(f"tagged events: {len(client.tagged_events())}")
            return 0
        if not args.dry_run and not args.yes:
            print("refusing: pass --dry-run to list or --yes to delete tagged events only")
            return 2
        removed = client.cleanup(dry_run=args.dry_run)
        verb = "would delete" if args.dry_run else "deleted"
        print(f"{verb} {len(removed)} tagged event(s) from {config.calendar_name}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

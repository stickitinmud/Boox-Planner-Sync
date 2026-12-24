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
        "--webdav",
        action="store_true",
        help="download planner from configured WebDAV (.env) first",
    )

    p_proc = sub.add_parser("process", help="diff a planner PDF, emit extracts+ICS")
    p_proc.add_argument("new_pdf")
    p_proc.add_argument("--baseline", help="baseline planner PDF (first run)")
    p_proc.add_argument("--out", default="out")
    p_proc.add_argument("--state", default="state/state.json")
    p_proc.add_argument("--extract-base-url")
    p_proc.add_argument(
        "--backfill",
        action="store_true",
        help="explicit opt-in: emit historical ink on swap/registration diff",
    )
    p_proc.add_argument(
        "--max-days",
        type=int,
        default=DEFAULT_MAX_DAYS_PER_RUN,
        help=f"flood-guard cap on days emitted in one run (default {DEFAULT_MAX_DAYS_PER_RUN})",
    )

    p_ocr = sub.add_parser("ocr-test", help="show margin glyphs + OCR for one page (calibration)")
    p_ocr.add_argument("planner")
    p_ocr.add_argument("--page", type=int, required=True, help="1-based page number")

    p_dump = sub.add_parser("glyph-dump", help="dump every stroke rect + claiming detector")
    p_dump.add_argument("planner")
    p_dump.add_argument("--page", type=int, required=True, help="1-based page number")

    p_poll = sub.add_parser("poll", help="WebDAV poller (env config)")
    p_poll.add_argument("--once", action="store_true")
    p_poll.add_argument("--state", default="state/state.json")
    p_poll.add_argument("--work-dir", default="state/work")
    p_poll.add_argument(
        "--backfill",
        action="store_true",
        help="explicit opt-in for this run: emit historical ink (see BPS_ALLOW_BACKFILL)",
    )
    p_poll.add_argument(
        "--max-days",
        type=int,
        default=None,
        help="flood-guard cap for this run (default BPS_MAX_DAYS_PER_POLL or 10)",
    )

    p_checklist = sub.add_parser("checklist-status", help="read-only running checklist status")
    p_checklist.add_argument("--state", default="state/state.json")
    p_carry = sub.add_parser("carryover", help="manual weekly carry-over")
    p_carry.add_argument("--dry-run", action="store_true", help="render nothing (default)")
    p_carry.add_argument("--yes", action="store_true", help="confirm rendering")
    p_carry.add_argument("--date", help="Saturday date YYYY-MM-DD")
    p_carry.add_argument("--state", default="state/state.json")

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
    p_gui = sub.add_parser("gui", help="responsive LAN web GUI (status, pull+poll, logs)")
    p_gui.add_argument("--host", default=None, help="default: BPS_GUI_HOST or 0.0.0.0")
    p_gui.add_argument("--port", type=int, default=None, help="default: BPS_GUI_PORT or 8766")
    p_gui.add_argument("--repo", default=None, help="checkout path (default: cwd)")
    p_gui.add_argument("--state", default=None, help="state.json path")
    sub.add_parser("google-status", help="resolve Google calendar/tasks target (env config)")
    p_cleanup = sub.add_parser(
        "google-cleanup",
        help="delete ONLY [boox-planner-sync] tagged events from the target calendar",
    )
    p_cleanup.add_argument("--dry-run", action="store_true", help="list, delete nothing")
    p_cleanup.add_argument("--yes", action="store_true", help="confirm deletion")

    args = parser.parse_args(argv)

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
                "mapped_pages": sum(1 for p in page_map.pages.values() if p.date is not None),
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
                    print(f"OCR {entry.line}")
                else:
                    print(
                        f"OCR {entry.row.display}: unavailable "
                        "(see stderr; is tesseract installed / "
                        "BPS_OCR_CMD set?)"
                    )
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

    if args.command == "checklist-status":
        state = State(Path(args.state))
        checklist = state.checklist
        tasks = checklist.get("tasks") or {}
        open_tasks = [t for t in tasks.values() if t.get("state") != "done"]
        done_tasks = [t for t in tasks.values() if t.get("state") == "done"]
        mismatches = checklist.get("mismatches") or {}
        print(f"open tasks: {len(open_tasks)}")
        print(f"done tasks retained: {len(done_tasks)}")
        print(f"mismatches: {len(mismatches)}")
        for task in open_tasks:
            print(f"[ ] {task.get('title') or 'Generic task'}")
        return 0

    if args.command == "carryover":
        from datetime import date

        from .carryover import CarryoverConfig, sunday_for_week

        config = CarryoverConfig.from_env()
        if not config.enabled:
            print("carry-over off: set BPS_CHECKLIST=on and BPS_CARRYOVER=annotation|fallback-pdf")
            return 2
        if not args.dry_run and not args.yes:
            print("refusing: pass --dry-run (default preview) or --yes to confirm")
            return 2
        saturday = date.fromisoformat(args.date) if args.date else date.today()
        if saturday.weekday() != 5:
            print("carry-over date must be a Saturday (YYYY-MM-DD)")
            return 2
        state = State(Path(args.state))
        tasks = [
            task
            for task in state.checklist.get("tasks", {}).values()
            if task.get("state") == "open"
        ]
        sunday = sunday_for_week(saturday)
        week = saturday.isocalendar()
        week_label = f"{week.year}-W{week.week:02d}"
        if args.dry_run:
            print(f"dry-run: {len(tasks)} open task(s) would carry to Sunday {sunday.isoformat()}")
            print(f"week: {week_label}; max items: {config.max_items}; mode: {config.mode}")
            for task in tasks[: config.max_items]:
                print(f"[ ] {task.get('title') or 'Generic task'}")
            if len(tasks) > config.max_items:
                print(f"+{len(tasks) - config.max_items} more in task list")
            return 0
        print(
            "live carry-over requires a downloaded live/copy planner and merge test; "
            "state-only trigger is not a write"
        )
        return 2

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

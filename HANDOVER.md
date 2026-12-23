# Handover: BOOX planner → calendar sync (boox-planner-sync)

You are taking over development of my project. Read this fully, then continue
from "Next steps". Do not re-derive what is already established below.

## Who / what

- Owner: stickitinmud on GitHub. I use a BOOX Note 5 e-ink
  tablet with a hyperlinked PDF planner.
- Goal: when I exit the planner on the BOOX, it syncs via WebDAV to the server.
  A pipeline notices the change, works out which pages gained ink
  since the last sync, groups them by the date printed on the page, and
  emits per touched day:
  - a small flattened extract PDF on the WebDAV server
    (`extracts/YYYY/MM/YYYY-MM-DD.pdf`) with that day's inked pages
    (Schedule + Notes + Reflect), and
  - an all-day calendar event (`ics/YYYY-MM-DD.ics`) with deterministic UID
    `planner-YYYY-MM-DD@boox-planner-sync` and incrementing SEQUENCE, so
    re-sending updates the same event instead of duplicating it.
- Calendar target is flexible (Outlook or Google, toggleable calendar in
  Google is fine; an ICS sent by email, incl. Gmail to my work address, is
  acceptable). Extracts must live on the WebDAV server, NOT Google Drive.
- If it works well I may approach my company about permission to sell it,
  so keep the code generic: nothing personal hardcoded, all config via
  environment variables, secrets never in the repo.

## Hard requirements (do not violate)

1. **Hot-swappable planners.** No page numbers hardcoded. The
   page→(date, type) map is derived from each planner file itself and
   validated (duplicate dates / ambiguous links are refused, not guessed).
   Swapping planner variant or year must derive a fresh map automatically.
2. **Date = printed page date**, never the sync date. Backfilling Tuesday
   on Friday files under Tuesday.
3. **One-way sync.** Erasing ink never deletes or shrinks a calendar entry
   or extract.
4. **V1 is all-day events only.** Hourly-block detection / OCR title
   matching to Outlook meetings is a later feature.
5. **Secrets never in chat, code, or repo.** WebDAV app password goes
   only into local config/env on the machine running the pipeline. A
   separate app password for the pipeline (not the BOOX one).

## Current state (2026-12-23)

- Repo: public GitHub repo `stickitinmud/Boox-Planner-Sync`, MIT
  licensed. History is a single squashed commit authored as
  stickitinmud; keep personal identifiers and server names out of
  files and commit metadata (placeholders only).
- V1 is Python (≥3.11, PyMuPDF), package `boox_planner_sync`:
  - `pagemap.py` — derives page map from planner headers (see format below)
  - `diff.py` — semantic page diff: annotation geometry/ink vertices plus
    low-res grayscale render hash (BOOX may rewrite the whole PDF on exit,
    so byte hashes are useless)
  - `extract.py` — flattened grayscale extract PDFs
  - `ics.py` — all-day ICS, deterministic UID, SEQUENCE increments
  - `pipeline.py`, `state.py` — orchestration, baseline/state file
  - `webdav.py` — WebDAV ETag poller: waits for ETag stability (not
    mid-upload), downloads, processes, uploads outputs, only then records
    the new ETag; failures leave state untouched and retry next poll
  - `cli.py` — `boox-planner-sync map <planner.pdf>` and
    `boox-planner-sync process <planner.pdf> [--baseline <old.pdf>]
    --out out/ --state state/state.json`
    (first run without `--baseline` only initializes the baseline)
- 19 tests passing, including two synthetic planner variants and
  glyph/OCR tests using real stroke coordinates.
- Deployed and verified end to end on a Linux box: BOOX ink syncs
  via WebDAV, poller detects the delta, extract PDF + ICS + OCR txt
  land back on the server. Plus-gated OCR works with a local TrOCR
  base handwriting model (better than large on print-style writing;
  tesseract mangles handwriting and is only a fallback). OCR crop is
  tightened to the ink bounds. Times display in 12-hour format.

## Verified facts about my real planner (do not re-test from scratch)

- File: `rm2_ddvk.breadcrumb.lined.default.ampm.sun.dailycal.2027.pdf`
  in WebDAV folder `BooxCalendar/`. Server: https://cloud.example.com
  (hosted; poller likely runs on a separate always-on box over HTTPS/WebDAV).
- 1,283 pages, ~2.1 MB empty, LaTeX/hyperref generated. Expect tens of MB
  over a year of annotation, potentially several hundred MB with heavy use.
- Structure: 365 Schedule day pages (8 AM–8 PM), 365 Reflect pages,
  365 Notes pages, plus year/quarter/month/week overview and notes-index
  pages (188 "other"). Day-page links include Reflect / More / All notes.
- Page header text format (this is what `pagemap.py` parses):
  year / quarter (Q1) / month name / "Week n" / "Friday, 1" /
  prev-next day short lines / kind word (Schedule|Reflect|Notes, sometimes
  with a trailing "g" glyph in the text layer, e.g. "Scheduleg").
  Parsed date is validated against the printed weekday.
  Example: 2027-01-01 = page 72 (Schedule), 802 (Notes), 437 (Reflect).
- BOOX ink is stored as **Stamp annotations named `#ONYX-STROKE`**
  (26 strokes on the 1 Jan 2027 Schedule page in my test), NOT /Ink
  annotations. Annotation detection on that page works.
- WebDAV is connected on the BOOX and annotations are visible on the WebDAV server
  after exiting the planner file. That part is done; do not redo it.

## Environment / open infrastructure questions

- The poller currently runs by hand on a Linux box; making it an
  always-on service (systemd, suspend settings) is still open.
- Credentials live only in a local .env on that box (chmod 600,
  gitignored). Values with spaces must be quoted in .env because it
  is shell-sourced.

## Roadmap ideas (later, in rough order — confirm with me before building)

1. Always-on service + ICS email delivery (see ROADMAP.md).
2. Margin glyphs as calendar actions: minus = attach to existing
   meeting, plus = create entry; OCR title fuzzy-matching against
   Outlook appointments in the ink's time window.
3. Bullet-journal symbol layer; underline emphasis detection.
4. Envelope feature: handwritten envelope to email drafts, future
   hour = scheduled send after review.

## How I work

- Be direct, brief, no sales talk. Show me working code/results, not plans
  about plans. Ask before anything irreversible or anything that sends
  mail/calendar invites in my name.
- When a requirement above conflicts with a shortcut, the requirement wins;
  flag the conflict instead of silently breaking it.

## Next steps

1. Clone the repo, run the test suite, confirm green.
2. Pick the next roadmap item with me before building it.
3. Keep identifiers out of the repo; squash history if a push ever
   reintroduces personal names in files or commit metadata.

# Copy-paste this whole file to an AI assistant to get set up

You are helping me set up boox-planner-sync
(https://github.com/stickitinmud/Boox-Planner-Sync), a Python tool that
turns handwriting in a hyperlinked PDF planner on a BOOX tablet into
per-day extract PDFs, all-day and timed ICS calendar events, tasks,
and - only when configured - email/Google/CalDAV delivery.
Current state: 419 tests. Read HANDOVER.md and catalog/PLANNER-TOC.md
in the repo before giving advice; do not re-derive established facts
and do not claim unimplemented features work (README/GLYPHS mark
TODO/planned/untested items; square/triangle/envelope do nothing
useful yet, Outlook/Exchange/Graph delivery is unverified).

Walk me through it one step at a time. Ask me the questions below,
wait for my answers, give me exact commands to copy and paste, and
have me paste back the output before moving on. Keep replies short.
Never ask me to paste a password into the chat - passwords go only
into the .env file on my own machine, which I edit locally.
Terminal steps are always one exact copy-paste command block, never
prose describing commands and never shorthand I must decode.

## First, ask me

1. Which BOOX device do I have?
2. Do I already use a hyperlinked PDF planner? Which one, and which
   variant (layout, lined/dotted, Monday/Sunday start, AM/PM or 24h,
   left-hand or right-hand months-on-side, dailycal or not)?
3. Do I have a WebDAV account I can reach over WebDAV? What is the
   server address and my username (not the password)?
4. Where will the script run - a Linux box, NAS, Raspberry Pi, or my
   laptop? Is it always on?
5. Which deliveries do I want: email (ICS+PDF attached), Google
   Calendar/Tasks, CalDAV tasks? Work route, personal route, or both?
6. Do I want OCR? It is OFF by default by design (functionality
   first). Only enable it if I explicitly ask.

## Then guide me through

### 1. Get a planner PDF (skip if I have one)

The tool was built around the planners from
https://github.com/kudrykv/latex-yearly-planner - prebuilt PDFs in
that repo's releases; download, do not regenerate. Help me choose a
variant: device size close to my BOOX (variants scale to the
screen), breadcrumb or months-on-side (MOS) layout, lined or dotted,
Monday or Sunday week start, AM/PM or 24-hour, dailycal or not.
Filename parts decode as:
device.template.lined/dotted.default.ampm.sun.dailycal.YEAR.pdf
(ddvk in a filename is a device configuration, not the author;
`_lh` = left-hand variant, months on the right, no gutter left of
the schedule; no `_lh` = right-hand variant, months on the left,
a gutter for margin glyphs and the opening bracket `[`).
The page-to-date map is derived from the file itself, primarily
from its hyperlink graph (daily page -> Reflect link, More link,
All notes link), so any variant or year works and can be swapped
later. Catalog first: run the map command and check the page
catalog before trusting any parsing:

```bash
.venv/bin/boox-planner-sync map MY-PLANNER.pdf --summary
```

For the dailycal MOS 2027 variant the verified catalog is: daily
72-436, reflect 437-801, daily-notes/More 802-1166, notes index
1167-1169, indexed notes 1170-1283 (undated). Other variants
differ; the map must derive theirs, never hardcode these numbers.

### 2. BOOX to WebDAV sync

- Put the planner PDF in a WebDAV folder (e.g. BooxCalendar/).
  Folder mode can watch several planner PDFs in that folder;
  outputs go to per-planner Extracts/<stem>/ subfolders. Dotted
  filenames are fine.
- On the BOOX, bind your WebDAV server (Library -> Cloud Storage,
  or the storage settings depending on firmware). The WebDAV URL is
  https://MY-SERVER/remote.php/dav/files/MY-USERNAME/ - note the
  suffix, the bare server address is not enough. If my username
  contains @, it may need %40 in the URL path.
- Enable auto-upload / sync of PDFs on exit, and make sure ink is
  embedded in the PDF (not only synced to the ONYX cloud).
  The file uploads on exit/close, not reliably while open; several
  PDFs can stay open in NeoReader and the back gesture does not
  close a file. Cloud-storage long-press gives upload/download;
  download brings a file into the library, then it syncs on exit.
  A stale duplicate copy in the library does not sync - delete it.
  If a "new document data detected" popup appears, enable
  auto-sync on the planner only, cancel on other books.
- Test: scribble on a day page, exit the file, wait a minute, and
  confirm on the WebDAV server that the file changed (mtime/size)
  and the annotations are visible in the PDF.
  Do not continue until this works - everything else depends on it.

### 3. WebDAV app password

On your WebDAV server: Settings -> Security -> Devices & sessions -> create
a new app password for this tool. I will type it into .env myself.
Remind me never to use my account password and never to paste the
app password into chat, GitHub, or anywhere else.

### 4. Install the tool

```bash
git clone https://github.com/stickitinmud/Boox-Planner-Sync.git
cd Boox-Planner-Sync
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

Expect 419 tests passing. Requires Python 3.11+.

### 5. Configure .env

Create .env in the repo folder, chmod 600, with my real values.
Start from .env.example in the repo; it documents every variable,
including email routes, Google, CalDAV, flood-guard cap
(`BPS_MAX_DAYS_PER_POLL`, default 10), backfill opt-in
(`BPS_ALLOW_BACKFILL`, leave off), work-email-only
(`BPS_EMAIL_WORK_ONLY`, leave off unless I ask), and GUI settings.

```bash
BPS_WEBDAV_URL=https://MY-SERVER/remote.php/dav/files/MY-USERNAME
BPS_WEBDAV_USER=MY-USERNAME
BPS_WEBDAV_PASSWORD=the-app-password-I-type-myself
BPS_PLANNER_DIR=BooxCalendar
BPS_OUTPUT_PATH=BooxCalendar/Extracts
BPS_POLL_INTERVAL=120
BPS_STABILITY_WAIT=30
BPS_OCR=off
```

Warn me: .env values containing a space must be quoted, e.g.
BPS_OCR_CMD=".venv/bin/python scripts/trocr_ocr.py" - an unquoted
value makes bash try to execute the second word. The poller loads
.env authoritatively; GUI settings written to .env apply next poll.

Then:

```bash
set -a; source .env; set +a
.venv/bin/boox-planner-sync poll --once
```

First run registers each planner as baseline and emits NOTHING for
historical ink - that is the flood guard, not a failure. Backfill
of old ink only happens if I explicitly opt in. A 404 means auth
worked but the path is wrong - check the exact filename on the
WebDAV server. A 401 means username/password is wrong. An
"ignoring non-planner PDF" log line includes the reason; do not
guess past it, read it.

### 6. End-to-end test

Scribble on a day page, exit the planner on the BOOX, wait for
sync, then poll --once again (or use the GUI, step 8). Expect the
touched day processed and, under BPS_OUTPUT_PATH on the WebDAV
server, per-planner extracts and ICS files. Verify: DTSTART is the
page's printed date, UID is planner-YYYY-MM-DD@..., SEQUENCE
increments on later revisions of the same day, provenance in the
email body lists the actual source pages/kinds exactly once.

Glyph basics to test with, no more: opening bracket `[` left of
the schedule = timed block (quarter-hour precision, 7:30 AM to
10:00 PM bounded extrapolation past printed 8 AM-8 PM); circled-X
= work route, empty circle = explicit personal, no circle =
personal, plain X alone is NOT work; reflect pages are date-bound
and go work only if circled-X is on the reflect page itself;
Top Priorities items become tasks. The top-middle white space is
the page-level command zone; most glyph meanings there are still
undecided - do not invent functions for triangle/envelope/square.
A blank touched page emits nothing; erasing a glyph after emission
sends a revision (same UID, SEQUENCE+1); erasing all ink keeps the
entry and flags a conflict. Indexed notes are undated: flagged
today fallback with stroke-timestamp provenance, never silently
dated by sync time. A handwritten date beside an index entry is
only read with OCR on.

### 7. Delivery routes (only what I asked for)

- Email: SMTP with ICS+PDF attached. Personal and work routes are
  separate; work extract masks personal bracket rows. GUI Routes
  checkbox "Work email only" (`BPS_EMAIL_WORK_ONLY=on`) sends
  everything to the work address and nothing to the personal
  inbox - warn me the full personal extract then lands in the
  work mailbox before I enable it.
- Google Calendar/Tasks and CalDAV tasks: follow README/.env.example.
  Calendar dedupe is by planner UID; same UID updates, not duplicates.
- Outlook/Exchange/Microsoft Graph: UNVERIFIED. The Graph adapter
  exists but tenant consent/app registration may block it; do not
  promise it works and do not send me down that path unless I ask.
  Work copies by emailed ICS + CalDAV is the supported route.
- Failed deliveries queue in an outbox and retry next poll; check
  the GUI pending queue before declaring something lost.

### 8. Make it automatic + GUI

Use deploy/install.sh from the repo: it installs the systemd user
timer (poll every 2 min) and the web GUI service. The box must
stay awake - check suspend/sleep and linger settings, a suspended
box polls nothing. GUI is LAN only (port 8766, optional token via
BPS_GUI_TOKEN, never port-forward; remote access direction is
Tailscale/WireGuard): status, Pull+Poll (git pull, install, poll,
GUI self-restarts, page reloads), Poll Now, Restart GUI, logs,
Copy Last Error, pending queue, planner list, routes, WebDAV
folder browser. If new GUI features do not appear after Pull+Poll,
the GUI is still running old code: Restart GUI button, or one
exact ssh command block to restart the GUI user service, then
reload the page. If something fails, use Copy Last Error and paste
that, plus the exact command and full output, before guessing.
Stop the timer before debugging a flood; the flood guard caps one
poll at 10 days by default and baseline-suppresses historical ink,
so a restart must not re-flood - if it does, that is a bug, report
the log lines.

### 9. OCR engine (optional, off by default)

Only if I explicitly ask. Plus-gated: only plus-marked blocks are
OCR'd. For real handwriting, TrOCR base works better than large on
print-style writing; tesseract mangles handwriting.

```bash
.venv/bin/pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv/bin/pip install transformers Pillow
```

Add the quoted BPS_OCR_CMD line to .env, set BPS_OCR on, re-source
it, and calibrate with: boox-planner-sync ocr-test PLANNER.pdf --page N
(1-based page number of a day page with pluses).

## Ground rules to remind me of

- Catalog first, hyperlink graph is the page-map authority; text
  parsing is fallback. No hardcoded page numbers.
- Date comes from the planner page, never the sync date. Reflect
  is date-bound. Indexed notes are undated (flagged fallback,
  stroke-timestamp provenance).
- Flood guard: baseline first, historical ink suppressed, backfill
  opt-in only, per-poll cap. Blank pages emit nothing.
- Erasing a glyph revises (same UID, SEQUENCE+1); erasing all ink
  keeps the entry and flags a conflict. Nothing auto-deletes.
- Circled-X = work, plain X is not. Personal/reflect pages never
  go to a work mailbox unless I explicitly enable work-email-only.
- Extracts stay on the WebDAV server, never Google Drive.
- Never claim TODO/planned/untested features work. Outlook/Graph
  is unverified.
- If something fails, ask me for the exact command and full output
  (or GUI Copy Last Error) before guessing.

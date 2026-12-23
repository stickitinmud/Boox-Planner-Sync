# Copy-paste this whole file to an AI assistant to get set up

You are helping me set up boox-planner-sync
(https://github.com/stickitinmud/Boox-Planner-Sync), a Python tool that
turns handwriting in a hyperlinked PDF planner on a BOOX tablet into
per-day extract PDFs, all-day ICS calendar events, and OCR text for
hour blocks marked with a plus sign in the margin.

Walk me through it one step at a time. Ask me the questions below,
wait for my answers, give me exact commands to copy and paste, and
have me paste back the output before moving on. Keep replies short.
Never ask me to paste a password into the chat - passwords go only
into the .env file on my own machine, which I edit locally.

## First, ask me

1. Which BOOX device do I have?
2. Do I already use a hyperlinked PDF planner? Which one, and which
   variant (layout, lined/dotted, Monday/Sunday start, AM/PM or 24h)?
3. Do I have a WebDAV account I can reach over WebDAV? What is the
   server address and my username (not the password)?
4. Where will the script run - a Linux box, NAS, Raspberry Pi, or my
   laptop? Is it always on?
5. Do I want OCR of plus-marked hour blocks, and if so, local
   handwriting OCR (TrOCR, better, heavier install) or tesseract
   (print OCR, mangles handwriting, trivial install)?

## Then guide me through

### 1. Get a planner PDF (skip if I have one)

The tool was built around the planners from
https://github.com/kudrykv/latex-yearly-planner - prebuilt PDFs in
that repo's releases. Help me choose a variant: device size close to
my BOOX, breadcrumb or months-on-side layout, lined or dotted,
Monday or Sunday week start, AM/PM or 24-hour. Filename parts decode
as: device.template.lined/dotted.default.ampm.sun.dailycal.YEAR.pdf
(ddvk in a filename is a device configuration, not the author).
The page-to-date map is derived from the file itself, so any variant
or year works and can be swapped later.

### 2. BOOX to WebDAV sync

- Put the planner PDF in a WebDAV folder (e.g. BooxCalendar/).
- On the BOOX, bind your WebDAV server (Library -> Cloud Storage,
  or the storage settings depending on firmware). The WebDAV URL is
  https://MY-SERVER/remote.php/dav/files/MY-USERNAME/ - note the
  suffix, the bare server address is not enough. If my username
  contains @, it may need %40 in the URL path.
- Enable auto-upload / sync of PDFs on exit, and make sure ink is
  embedded in the PDF (not only synced to the ONYX cloud).
- Test: scribble on a day page, exit the file, wait a minute, and
  confirm on the WebDAV server that the annotations are visible in the PDF.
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

Expect 19 tests passing. Requires Python 3.11+.

### 5. Configure .env

Create .env in the repo folder, chmod 600, with my real values:

```bash
BPS_WEBDAV_URL=https://MY-SERVER/remote.php/dav/files/MY-USERNAME
BPS_WEBDAV_USER=MY-USERNAME
BPS_WEBDAV_PASSWORD=the-app-password-I-type-myself
BPS_PLANNER_PATH=BooxCalendar/MY-PLANNER.pdf
BPS_OUTPUT_PATH=BooxCalendar/Extracts
BPS_POLL_INTERVAL=120
BPS_STABILITY_WAIT=30
```

Warn me: .env is sourced by the shell, so any value containing a
space must be quoted, e.g.
BPS_OCR_CMD=".venv/bin/python scripts/trocr_ocr.py" - an unquoted
value makes bash try to execute the second word.

Then:

```bash
set -a; source .env; set +a
.venv/bin/boox-planner-sync poll --once
```

First run sets the baseline and prints "processed 0 day(s)".
A 404 means auth worked but the planner path is wrong - check the
exact filename on the WebDAV server (ls via WebDAV PROPFIND if needed).
A 401 means username/password is wrong.

### 6. End-to-end test

Scribble on a day page (add a plus in the left margin beside an hour
entry if I want OCR), exit the planner on the BOOX, wait for sync,
then poll --once again. Expect "processed 1 day(s)" and, under
BPS_OUTPUT_PATH on the WebDAV server: extracts/YYYY/MM/YYYY-MM-DD.pdf,
ics/YYYY-MM-DD.ics, and ocr/YYYY/MM/YYYY-MM-DD.txt if a plus was
drawn. Have me open the extract PDF and cat the .ics to verify:
DTSTART is the page's date, UID is planner-YYYY-MM-DD@..., SEQUENCE
increments on later revisions of the same day.

### 7. OCR engine (optional)

Default is tesseract (install via my package manager). For real
handwriting, TrOCR base model works better than large on print-style
writing:

```bash
.venv/bin/pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv/bin/pip install transformers Pillow
```

Add the quoted BPS_OCR_CMD line above to .env, re-source it, and
calibrate with: boox-planner-sync ocr-test PLANNER.pdf --page N
(1-based page number of a day page with pluses).

### 8. Make it automatic

Set up a systemd service or timer (or cron) running poll --once
every couple of minutes, sourcing .env first, on a machine that
stays awake - check suspend/sleep settings, a suspended box polls
nothing.

## Ground rules to remind me of

- Date comes from the planner page, never the sync date.
- One-way: erasing ink never deletes calendar entries.
- Only plus-marked hour blocks are OCR'd; no plus, no OCR.
- Personal/reflect pages should never be sent to a work mailbox.
- If something fails, ask me for the exact command and full output
  before guessing.

# boox-planner-sync

Turn handwriting in a hyperlinked PDF planner on a BOOX tablet into
per-day calendar events, extracts and tasks.

You write in the planner and exit the file; the BOOX syncs it to a
WebDAV server. This tool polls that folder, works out **which pages
changed** since the last sync, groups them by the date printed on
the page (never the sync date - backfilling Tuesday on Friday files
under Tuesday), and emits for each touched day:

- a small flattened extract PDF of that day's inked pages (day +
  notes + reflect), under `Extracts/<planner-stem>/extracts/YYYY/MM/`
  in multi-planner/folder mode,
- an all-day calendar event (`ics/YYYY-MM-DD.ics`) with a
  deterministic UID (`planner-YYYY-MM-DD@boox-planner-sync`) and a
  SEQUENCE that increments per revision (and on an email re-send
  from the pending queue), so re-sending updates the same event
  instead of duplicating it. A route-split day (e.g. personal
  schedule + work notes) is two distinct copies: the work copy
  carries its own UID (`planner-YYYY-MM-DD-work@boox-planner-sync`,
  `ics/YYYY-MM-DD-work.ics`) so clients cannot drop one extract as
  a duplicate revision of the other;
- timed ICS events for bracketed hour blocks (see glyphs below),
- and, only when the matching adapter is configured, delivery by
  email (ICS + extract PDF attached), Google Calendar / Google
  Tasks, or CalDAV tasks. Nothing is delivered anywhere by default;
  unconfigured adapters are skipped and failed deliveries queue in
  an outbox for the next poll.

Sent ICS/invite objects are logged (local state authoritative,
plain-text mirror `sent-objects.txt` on WebDAV): an unchanged
object never resends on later polls, changed content sends as a new
revision. A resend glyph beside a schedule block can deliberately
resend one appointment once (`BPS_RESEND_MODE=report` by default --
report-only, nothing resends until triggering is enabled;
`BPS_RESEND_GLYPH` selects the glyph, default `circled-asterisk`
-- a circle with a three-line asterisk inside, spokes may
protrude through the circle; alternatives
return-arrow/double-asterisk/circled-r/any). Hierarchy: a glyph
inside a smaller appointment nested in a bigger one counts for
both -- report and trigger list all containing appointments,
innermost first. Email body format is
`BPS_EMAIL_FORMAT=html` by default (HTML rendered, clean plain
part), or `markdown`/`both`. The GUI Routes card has separate
plain-text/Markdown and HTML part checkboxes
(`BPS_EMAIL_PLAIN`/`BPS_EMAIL_HTML`, persisted in `.env`, applied
next poll): both on = multipart/alternative, either alone sends
only that part, both off is allowed and the body falls back to
clean plain text (presentation only: ICS/PDF attachments and
Google/CalDAV task delivery are decoupled from the toggles). The HTML part is explicitly selectable
(`user-select:text`, no disabled-checkbox label wrapper). `boox-planner-sync verify` cross-checks
extract PDF, ICS and OCR text for date/time/UID mismatches.

Notes-section ink (under Top Priorities, right of the hourly
schedule) is OCR'd into the email body as Markdown + HTML with
bullets, numbered lists, underlined headings and indent outline
levels (`BPS_NOTES_OCR=work` default, `on`, or `off`; not yet tuned
on real handwriting). The GUI checklist mismatch card is hidden
unless `BPS_CHECKLIST=on` or toggled on; confident fuzzy matches
auto-merge, only ambiguous items need a decision. Each mismatch
carries a plain-language diagnosis of why it queued (likely OCR
misread, fuzzy below threshold, ambiguous near-tie,
case/punctuation-only, duplicate/tuple, possible slot
bleed/phantom); a reading with no plausible existing Google
candidate (best score below threshold - 0.25, min 0.45) is
created as a new task and never queued, and stale no-plausible
entries auto-dismiss on the next poll. Aggregate diagnosis
counts appear on the card and in Stats for nerds for threshold
tuning. Each mismatch shows its provenance (planner date, section, slot, page), an
ink-crop thumbnail captured at read time, and a link to the
day's extract PDF when the local copy is still on the poller
box (served by date from the local out dir only; old entries
backfill provenance from the task record/task UID, page unknown
for those). Buttons read "Keep OCR text: X" vs "This is
existing Google task: Y" vs Dismiss. The work-route
email also carries a distinct Top Priorities checklist section
(`BPS_CHECKLIST_EMAIL=work` default, `on` for every route, `off`
disables): one line per printed/hand-drawn checkbox with its
checked state (`[x]`/`[ ]`, HTML checkbox list) and OCR item text
where available.

OCR text (`ocr/YYYY/MM/YYYY-MM-DD.txt`) is produced only for hour
blocks gated by the OCR glyph **and** only when OCR is enabled
(`BPS_OCR=off` disables it entirely: no engine calls, generic event
titles, everything else still happens).

All planner page types are recognised - year/quarter/month/week
overviews (box/circle dates there for a multi-day event), day,
reflect (grateful-for / best-thing / daily-log sections), notes,
and the numbered notes index (a title beside number N links to the
`Note N` page). Day-associated material (schedule ICS, Top
Priorities/tasks, day notes, reflect, More) arrives as one day
email; indexed/general notes are not attached to a date, so each
indexed page touched in one poll/session (a 3-hour meeting across
many pages) dumps into **one aggregate email** with full-page
OCR per page (same line segmentation and long-line chunking as
day notes, gated by `BPS_NOTES_OCR`) and every extract PDF
attached, provenance
page/note number, undated flagged, stroke timestamp when available,
index title/date when readable. No ICS unless a dated index entry
exists, in which case that entry's all-day ICS is attached.
Baseline/flood guard applies as for days. The aggregate is
produced by a **separate async processor job** (detached
`boox-planner-sync notes-job` subprocess spawned after day
delivery and the poll's final state save; a thread would die
with the oneshot poll), so long full-page OCR never blocks the
day ICS/Top Priorities/reflect/More job. Timing (Sean,
2026-12-25): keep as is for now -- indexed notes are picked up
along with the daily stuff, triggered by the same poll when
something is there; separate processor and email aggregation,
but no separate schedule yet. A daily or 2-3x/week cadence is a
future optimisation to decide from measured volume/runtime. Implemented
2026-12-25 after Note 3 ink produced no email at all (non-day
pages previously never reached email delivery); synthetic tests
only, real-ink verification pending Pull+Poll. Breadcrumb and months-on-side (MOS, incl. dailycal)
layouts are both mapped. See [DESIGN.md](DESIGN.md) for the full
model.

Weekly/monthly planning ink schedules Monday 8:30 AM
week-ahead reminder emails: weekly view OCR per day cell into
one email for that week, monthly view split into week-sized
packages (one Monday email per touched week row), extract
attached, held in state until due and sent by the ordinary
2-minute poll (`BPS_TIMEZONE`, default Europe/Berlin). Current
ongoing week sends next poll; a finished week gets no reminder
email (extract/record only, undecided). Cell boundaries are
hard -- each day cell OCR'd separately, never full page width.
Monthly cells (~54x57 pt) are much smaller writing space than
weekly cells (~125x185 pt), so OCR there will be worse.
Implemented 2026-12-25, synthetic/blank-planner tests only,
real-ink verification pending Pull+Poll. A box/circle around a
period in weekly/monthly/quarterly views is a multi-day all-day
event with the enclosed sentence as title; the Monday reminder
attaches its ICS. See DESIGN.md.

Erasing part of a day's ink reprocesses the day; erasing **all** ink
never deletes the existing entry. Extracts live on the WebDAV
server, not Google Drive. Duplicate output names are allowed:
distinct outputs wanting the same filename get Windows-style
` (1)`, ` (2)` suffixes; a later revision of the same day
overwrites its own previous output.

## The planner

This tool was built around the hyperlinked PDF planners from
[kudrykv/latex-yearly-planner](https://github.com/kudrykv/latex-yearly-planner) -
prebuilt PDFs for reMarkable 2, Supernote, Kindle Scribe and friends, in
breadcrumb / months-on-side layouts, dotted or lined, Monday or Sunday
start, AM/PM or 24-hour. (`ddvk` in some filenames is a device
configuration, not the author.) Grab a planner PDF from that repo's
releases, put it on your BOOX, and point the BOOX's WebDAV sync at a
WebDAV folder so exiting the file uploads the annotated PDF. The
page map is derived from the file itself, so variants and years can be
swapped without reconfiguring this tool. A blank dailycal example
planner (MIT, Copyright (c) 2021 Vitaliy Kudryk) is in
[examples/](examples/README.md), with its verified meta table of
contents in [catalog/PLANNER-TOC.md](catalog/PLANNER-TOC.md)
(365 days, daily/reflect/More per day, shared notes index,
indexed notes undated) and page renders in
[catalog/examples/](catalog/examples/). A planner filename
containing `ampm` is a 12-hour planner: displayed times are always
12-hour for it, never 24-hour (filenames/UIDs keep HHMM identity).

## Design decisions

**Catalog-first principle:** the hyperlink-graph page catalog
(meta table of contents) is the foundation everything else stands
on. No new glyph or OCR work until the mapper is solid and a
dailycal change is verified end to end in email. Glyph/OCR
features built on a wrong page map only produce confidently
wrong calendar entries; mapper correctness and the dailycal
email path come first.

- **Hot-swappable planners.** No page numbers are hardcoded. The
  page-to-(date, type) map is derived from each planner file itself,
  hyperlink graph primary and printed text fallback: a page with
  More + Reflect + All-notes links is a daily page, More/Reflect
  targets are its dated notes/reflect pages, All-notes targets the
  shared notes index (never day-bound), and catalog anchors
  (year/Qn/month/Week n/index/Note N) classify their targets.
  Indexed/general notes at the end are undated and never inherit
  the last day's date. `boox-planner-sync map <planner> --toc`
  prints the meta table of contents; `--summary` the short form.
  Verified on the blank dailycal example (365/365 days, 0
  unclassified); other variants are mapped by the same rules with
  text fallback. Duplicated (date, kind) pages are tolerated, not
  refused. The map is cached in the state
  file, keyed by a template fingerprint. Swap planner variant or
  year and a fresh map is derived automatically; a clean new file
  emits nothing, ink already in it is caught up.
- **Semantic page diff.** BOOX may rewrite the whole PDF on exit, so
  byte hashes are useless. Each page is signatured by its annotation
  geometry/ink vertices *and* a low-resolution grayscale render hash;
  either changing marks the page changed.
- **Boring trigger.** A WebDAV poller checks planner ETags, waits
  for stability (not mid-upload), downloads, processes, uploads
  outputs, and only then records the new ETag. Failures leave state
  untouched and retry next poll. No webhooks, no server admin
  rights needed.
- **Flattened extracts.** Pages are rendered to grayscale images in a
  fresh PDF: small, no planner vector resources, no proprietary
  annotation objects, renders everywhere.
- **Generic config.** Nothing personal is hardcoded; all settings come
  from environment variables. Secrets never enter the repo.

Email bodies are standard multipart/alternative: the text/plain
part carries notes as Markdown, the text/html part carries the same
structure with nested lists rendered as HTML -- same content, no
duplication, the mail client picks one part. A report-only
recognition section (email-glyph sightings, per-checkbox
evaluation, recognized email addresses with fuzzy-corrected
domains, two-line addresses joined) appears in both parts;
recognized addresses are never sent to.

## Margin-glyph OCR

Position is time, glyph is action, handwriting is content. Draw a
glyph in the margin strip left of a time label:

| Glyph | Draw it as | Default action | Status |
|---|---|---|---|
| plus `+` | narrow-tall stroke crossing a wide-short stroke | `ocr-create` | that hour's block is cropped (300 dpi) and OCR'd **only when OCR is enabled and an engine is installed**; rows without the glyph are never OCR'd |
| minus `-` | one wide-short stroke | `attach-existing` | timed attach-intent ICS (`-attach.ics`, `X-PLANNER-INTENT:attach-existing`) for the existing meeting at that hour; calendar lookup itself is a stub, no Outlook yet |
| bracket `[` | opening bracket drawn in the margin left of the schedule: tall vertical stroke spanning the hours, optional short horizontal caps top/bottom pointing right, toward the writing | `block-time` | timed ICS event blocking start-end hours (long-bracket endpoints measured geometrically, then rounded to half-hour increments by default -- `BPS_BRACKET_INCREMENT_MINUTES`, no quarter hours; rounding the measured time is not snapping to printed grid lines; endpoints may extrapolate past the printed labels, 7:30 AM-10:00 PM on the 8 AM-8 PM dailycal), alongside the all-day event; bracketed writing is OCR'd best-effort when OCR is enabled (first line = title, rest = description); with OCR off or on failure the title stays generic |
| envelope (email glyph) | rectangle with a descending triangle flap | `email-draft`, **report-only by default** | recognition is reported in the poll manifest/state and email body (zone, hour, position, nearby OCR text, what it would trigger) and nothing is triggered; IMAP draft APPEND happens only with `BPS_ENVELOPE_MODE=draft` plus `BPS_IMAP_*` set, never auto-sent; scheduled send is **TODO, not implemented**. A tick/X inside a printed Top Priorities checkbox is never an envelope |
| triangle `△` | point-up triangle: two diagonals + base, a chevron over a base, or one closed stroke | `flag-followup` (TODO: does nothing yet) | record-only: noted in the manifest/state as a follow-up flag for that hour |
| square `□` | one compact, roughly square stroke | `none` (TODO: does nothing yet) | recognised, no action |

A bracket is also a session boundary: notes/reflect pages touched in the same sync are attached to a per-bracket session extract (`extracts/YYYY/MM/YYYY-MM-DD-HHMM.pdf`). Multiple brackets per day each get a timed event and session extract; identical spans dedupe, overlapping/nested spans are all recorded.

See [GLYPHS.md](GLYPHS.md) for the generic glyph framework and how to add new glyphs.

## Page zones and Top Priorities tasks

Zone is meaning: every glyph record carries its `zone`. Zones are
derived from the printed page (headings, time labels, checkboxes),
never hardcoded: `header`, `margin` (glyph strip), `schedule`
(hourly writing), `top-priorities` (checkbox task list, upper
right), `mini-calendar`, and the `notes`/`reflect` page bodies.
Annotation ink wins over printed lines/checkboxes -- a stroke is
classified by where it is.

Glyphs in Top Priorities map to **tasks**, not hours. Each printed
checkbox is a task slot; ink in its row, a triangle/square in the
zone, or a hand check drawn over the printed checkbox
(`checked-task`, action `task-done`) makes it a task record in
`manifest.json`/state: `{"item": 2, "zone": "top-priorities",
"checked": true, "glyphs": ["checked-task"], "has_ink": true,
"text": null}`. Delivered to Google Tasks (personal) / CalDAV tasks (work) when
those adapters are configured; otherwise record-only. Task text
OCR is a later step, so titles stay generic while OCR is off. Empty
slots are not tasks.

Glyph detection is stroke geometry, no OCR involved in telling glyphs
apart. Every glyph found on a day page is recorded per day in
`manifest.json` and the state file as
`{"glyph": "triangle", "hour": "1:00 PM", "action": "flag-followup", "zone": "margin"}`
(12-hour display). Minus produces a timed attach-intent ICS stub (calendar lookup of
the existing meeting is **planned, not implemented**); triangle
is record-only.

The glyph-to-action mapping is configurable via `BPS_GLYPH_ACTIONS`,
e.g. `BPS_GLYPH_ACTIONS=plus=ocr-create,minus=attach-existing,triangle=flag-followup`
(actions: `ocr-create`, `attach-existing`, `block-time`,
`email-draft`, `flag-followup`, `task-done`, `none`;
unknown entries warn and keep the default). Remapping `ocr-create`
to another glyph moves the OCR gate to that glyph; mapping no glyph
to `ocr-create` turns OCR off. The older `BPS_GLYPH_OCR=plus|minus|triangle|square`
still works and, when set, overrides which glyph gates OCR.
The OCR engine is configurable via `BPS_OCR_CMD` (PNG on stdin, text on stdout;
default `tesseract stdin stdout --psm 8` -- install tesseract, or point
this at a better handwriting engine). Tesseract is print-OCR and mangles
cursive; for a local handwriting model, `scripts/trocr_ocr.py` wraps
TrOCR (`pip install -e ".[trocr]"`, then
`BPS_OCR_CMD=".venv/bin/python scripts/trocr_ocr.py"`; first run
downloads the model). The TrOCR model loads **once per poll**, not
once per crop: a `trocr_ocr.py` command is automatically run as one
persistent `--serve` subprocess (base64-PNG JSON lines in, JSON
readings out) for every crop in the poll, then stopped at poll end
so it does not hold RAM between polls. The first crop still pays
the model load; later crops pay only generation. Plain-text
engines (tesseract default) are unchanged -- one-shot per crop, no
`--serve` ever appended. `BPS_OCR_PERSISTENT=off` forces the old
one-shot-per-crop behaviour; `=on` appends `--serve` to any engine
command (it must speak the protocol). If the persistent engine
dies, times out (`BPS_OCR_TIMEOUT`, default 120s per crop) or
errors, that crop retries one-shot and persistence stays off for
the rest of that poll -- no respawn loop. Identical crops within
one poll are read once: the email checklist and checklist sync
both read the same Top Priorities slots (and bracket/plus/
envelope rows can repeat a schedule crop), so crop results are
cached by PNG hash + engine command for the poll and repeats
never reach the engine. Stats for nerds shows unique crops vs
cache hits. Unchanged Google checklist tasks are likewise not
re-PATCHed every poll (signature skip; the heal pass forces,
and CalDAV still upserts because its GET is the
manual-completion readback). OCR is best-effort: a
missing/failing engine logs to stderr and the extract/ICS are still
emitted, just without OCR text. OCR can also be switched off
entirely with `BPS_OCR=off` (or `BPS_OCR_CMD=off`/`none`): no engine
is invoked and no crop rendered, so polls stay fast; glyphs,
extracts and timed/session ICS are still emitted, block events keep
their generic title, and no OCR txt is written.
OCR output is dictionary-confidence reranked: near-miss words
("meting", "emial", "ca11") are corrected toward a unique
dictionary neighbour, with OCR confusions (rn/m, 1/l, 0/o)
scoring best. It is **not a gate** -- unknown words, names,
numbers and abbreviations pass through unchanged, nothing is
dropped for lacking a dictionary entry, and ambiguous
near-misses stay as read. Bundled English/German common words;
add more via `BPS_OCR_WORDLIST=/usr/share/dict/words` (colon-
separated paths), disable with `BPS_OCR_DICTIONARY=off`.

Case comes from ink geometry, not the engine's sentence-case
prior: block capitals written `TASK TASK TASK` were read back as
"Task task task", so stroke-cluster heights are measured
against the line's own cap line/baseline/x-height. A word or
line whose letters uniformly span cap line to baseline is
uppercased; a capital first letter with a mixed rest is
capitalised (`poop` -> `Poop` where the P is cap-height);
everything else passes through as read. Restoration only adds
case, never lowercases -- an ALL-CAPS reading (the handwritten
email-address signal) is never downgraded, and dictionary
rerank skips ALL-CAPS cores. Limits: connected cursive gives
no per-letter clusters and is refused, and a uniform lowercase
line with no cap reference stays lowercase. Disable with
`BPS_OCR_CASE_GEOMETRY=off`.

TrOCR confidence is surfaced, not discarded: `scripts/trocr_ocr.py`
prints JSON with beam-search sequence confidence and runner-up
readings (other engines may print plain text, or the same JSON;
plain text simply has no confidence). Alternatives are scored by
engine confidence plus the dictionary/personal-lexicon prior.
Low-confidence readings (below `BPS_OCR_LOW_CONFIDENCE`, default
0.70) are flagged in the email recognition report with their
alternatives; confident readings add no report pollution. The
engine also emits per-token probabilities for the winning beam
(`tokens`: text/probability/position/char_offset) and the
`weakest_token` -- the single least probable token, where the
reading is most likely wrong (the `0` in `0ver`). A weakest token
below `BPS_OCR_LOW_TOKEN_CONFIDENCE` (default 0.50) flags the
reading even when sequence confidence averages out fine, and
`ocr-test` prints every token with its probability. Tokens
describe the raw top reading before dictionary rerank; if a
runner-up beam wins the rerank they are dropped rather than
attributed to text they never produced. This surfaces numbers the
model already computes -- it does not fine-tune or retrain it.

Personal calibration learns from explicit corrections -- it does
**not** fine-tune/retrain TrOCR on your handwriting:

```bash
boox-planner-sync ocr-learn --raw "0ver the hill" \
  --corrected "over the hill" --confidence 0.42
boox-planner-sync ocr-calibration
```

Corrected words join the rerank vocabulary (names/abbreviations
stop being "corrected" away), repeated exact misreadings become
substitution rules, and reported confidence is shrunk toward the
observed accuracy in its confidence bin once a bin has 5+
samples -- so the percentage gradually means what it says on
your ink. State lives in `BPS_OCR_LEXICON_FILE` (default
`state/ocr-lexicon.json`, local only, never committed/uploaded).

Calibrate against a real page without touching sync state:

```bash
boox-planner-sync ocr-test planner-2027.pdf --page 73
boox-planner-sync glyph-dump planner-2027.pdf --page 73  # stroke rects + claims
```

## Install

```bash
python3 -m venv .venv
.venv/bin/pip install -e .          # add ".[dev]" for pytest
```

Requires Python ≥ 3.11 and PyMuPDF.

## Local mode (no server)

```bash
# Inspect how a planner file maps:
boox-planner-sync map planner-2027.pdf

# Diff a new planner against a baseline, emit extracts + ICS:
boox-planner-sync process planner-new.pdf \
    --baseline planner-old.pdf \
    --out out/ --state state/state.json

# Later runs use the stored baseline:
boox-planner-sync process planner-newer.pdf --out out/ --state state/state.json
```

First run without `--baseline` just initializes the baseline from the
current file and emits nothing.

### Capture / replay a real change (no repeated device tests)

Arm a one-shot capture, write on the device once, and the next poll
that sees a change saves a replayable fixture (changed planner,
previous planner, state-before snapshot, metadata) under
`fixtures/<name>/`, then disarms:

```bash
boox-planner-sync fixture arm --name jan3-comprehensive
# write on the BOOX; let the poller run; then, any time later:
boox-planner-sync fixture replay fixtures/jan3-comprehensive --record
boox-planner-sync fixture replay fixtures/jan3-comprehensive   # compares
boox-planner-sync fixture status   # / disarm
```

Replay runs only the local pipeline against a throwaway copy of the
captured state: no WebDAV, no email/calendar/task delivery, fixture
never mutated, OCR off by default (`--ocr` to allow the configured
engine). `--record` writes `expected.json` (changed pages, days,
routes, SEQUENCEs, timed blocks, output filenames); later replays
exit non-zero on a mismatch, so a captured real-ink change becomes a
regression test. `fixture capture PLANNER.pdf --name X --baseline
OLD.pdf` builds one from local files instead. Fixtures contain real
handwriting and state: `fixtures/` is gitignored, never commit or
share them.

## Poller mode (WebDAV)

1. On the BOOX, bind your WebDAV server (Library → Cloud Storage) and
   enable auto-upload of PDFs on exit. Verify annotations appear in
   WebDAV after exiting the planner.
2. On your WebDAV server, create an **app password** (Settings → Security →
   Devices & sessions). Never use your account password.
3. Configure the environment (see `.env.example`):

   ```bash
   export BPS_WEBDAV_URL=https://cloud.example.com/remote.php/dav/files/YOURUSER
   export BPS_WEBDAV_USER=YOURUSER
   export BPS_WEBDAV_PASSWORD=<app password>
   export BPS_PLANNER_PATH=Planner/planner-2027.pdf
   # Several planners at once (year transition): comma-separated,
   # e.g. BPS_PLANNER_PATH=Planner/2026.pdf,Planner/2027.pdf - each
   # is polled/diffed with its own baseline/profile, outputs merge
   # by date/UID. Adding one later does not re-baseline the first.
   # A folder entry (trailing /, or BPS_PLANNER_DIR=Planners)
   # auto-discovers every PDF directly in it each poll; deleting a
   # file stops polling it without touching delivered objects.
   # BPS_PLANNER_ROUTES=customer.pdf:all:me@customer.example gives a
   # dedicated planner its own work recipient (all = no circled-X
   # needed, reflect still guarded; plain name:address overrides
   # only the circled-X recipient).
   export BPS_OUTPUT_PATH=Planner/Extracts
   ```

4. Run it somewhere always-on (the WebDAV host, a NAS, a Pi):

   ```bash
   boox-planner-sync poll --once   # single check, good for cron/systemd timer
   boox-planner-sync poll          # loop every BPS_POLL_INTERVAL seconds
   ```

Extracts, ICS and OCR txt files are uploaded under `BPS_OUTPUT_PATH`.
With several planners (comma-separated list or folder mode) each
planner gets its own subtree there -- `Extracts/<planner-stem>/`
holding its `extracts/`, `ics/`, `ocr/` and `manifest.json` -- so
planners sharing a date never overwrite each other; UIDs, SEQUENCE
and delivery/outbox semantics are unchanged. A single explicit
planner keeps the historical flat layout. Folder mode ignores the
Extracts output subtree and non-planner PDFs dropped in the folder
(ignored once, remembered by etag, not an error every poll).

Invalid or incomplete env config fails fast at startup, naming the
offending variable (values are never echoed). Transient WebDAV failures
(connection errors, HTTP 429/5xx) are retried with exponential backoff
(`BPS_WEBDAV_RETRIES`, default 3 retries after the first attempt; other
4xx responses are not retried), and a failed poll never advances state.
Status lines are plain text by default; `BPS_LOG_FORMAT=json` emits one
JSON object per line instead.

Set `BPS_EXTRACT_BASE_URL` to a base URL for that output folder (an
authenticated WebDAV URL or a share-link prefix) and each ICS event
also carries a clickable link to its extract PDF: the relative path
`[<planner-stem>/]extracts/YYYY/MM/YYYY-MM-DD.pdf` is appended to
the base, and the
full URL goes on its own line in the event description and in the
`ATTACH` property. A query-style prefix ending in `=` (e.g.
`https://cloud.example.com/s/XXXX/download?path=`) gets the relative
path appended directly. Unset or empty means no link.

### Flood guard: baseline adoption, per-poll cap, backfill opt-in

Historical ink is **never emailed on first registration or template
swap**. A newly seen planner -- or a known planner whose template
fingerprint changed (variant/year replaced) -- is adopted as the
baseline and ink already in it is suppressed (the log says how many
historical days/pages were suppressed); only ink added afterwards
emits. Emitting that historical ink is a backfill and is explicit
opt-in only: `BPS_ALLOW_BACKFILL=on` (or `poll --backfill` /
`process --backfill` for one run).

Independently, one poll emits at most `BPS_MAX_DAYS_PER_POLL`
distinct days across **all** planners (default 10). A planner that
would exceed the remaining cap aborts before sending anything;
its baseline/ETag do not advance, so the work stays queued and
retries next poll -- raise the cap (and opt into backfill if the
ink is historical) to release it deliberately. The same
date/UID/route is delivered once per poll however many planner
variants carry it, and the pending-email queue collapses to one
record per date/route (newest SEQUENCE wins).

### Email delivery (optional)

Set `BPS_SMTP_HOST` and `BPS_EMAIL_TO` (plus `BPS_SMTP_PORT`,
`BPS_SMTP_USER`, `BPS_SMTP_PASSWORD`, `BPS_SMTP_STARTTLS`,
`BPS_EMAIL_FROM` as needed; see `.env.example`) and each touched day
is also emailed after its upload succeeds: subject is
`[boox-planner-sync]` + the event summary, body carries the OCR lines,
the project tag with the event UID, and the extract link (when
`BPS_EXTRACT_BASE_URL` is set), and the ICS is attached as a
`text/calendar; method=REQUEST` invitation -- same UID/SEQUENCE as the
uploaded file, so revisions update the same event -- timed bracket /
attach ICS files attached alongside it as REQUEST invites too -- with
the extract PDF attached. The work route (circled-X) can send through
its own SMTP server (`BPS_SMTP_WORK_HOST/PORT/USER/PASSWORD`, e.g.
Exchange `smtp.office365.com:587` STARTTLS, recipient
`BPS_EMAIL_TO_WORK`) so work mail goes work->work while personal stays
on `BPS_SMTP_*`; unset work values fall back to the personal server. Delivery is best-effort: an SMTP failure is logged to
stderr and never fails the poll or blocks the baseline advancing; a
failed email queues in state and retries next poll (even a no-change poll). Port 465 uses implicit SSL, other ports STARTTLS (`BPS_SMTP_SSL=auto|true|false`); Gmail needs an app password. Note a PDF attached to an email does not
become an in-event attachment in Outlook/Google -- the event carries
the extract filename and, with `BPS_EXTRACT_BASE_URL`, a link to it.

Every emitted object is tagged `[boox-planner-sync]` with its UID
(email subject/body/headers, ICS `DESCRIPTION`, task records), so test
output is one search away from cleanup. For test delivery out of the
inbox set `BPS_EMAIL_FOLDER=boox-test`: recipients are plus-addressed
(`me+boox-test@example.com`) -- in Gmail, create a filter matching
that address (or subject `[boox-planner-sync]`) with **Skip Inbox**
and **Apply label** `boox-test`. If `BPS_IMAP_*` is also configured, a
copy is APPENDed to that folder/label directly.

**Work email only:** the GUI Routes card has a **Work email only
(don't deliver to Gmail inbox)** checkbox (persisted as
`BPS_EMAIL_WORK_ONLY=on|off` in `.env`, applies next poll, no
restart). When on, every email copy -- personal route included --
is delivered only to `BPS_EMAIL_TO_WORK`: no personal/Gmail inbox
delivery, no `+folder` plus-addressing, no IMAP folder copy; the
SMTP server (e.g. Gmail) is outgoing only. Route labels, UIDs and
work-extract masking are unchanged. This deliberately sends the
full personal extract to the work mailbox, so it is opt-in and
the GUI refuses to enable it without `BPS_EMAIL_TO_WORK` set.

**Cleanup after a flood/test run:** everything this tool emits
carries the tag `[boox-planner-sync]` and a deterministic UID --
all-day `planner-YYYY-MM-DD@boox-planner-sync` (route-split work
copy: `planner-YYYY-MM-DD-work@boox-planner-sync`), timed block
`planner-YYYY-MM-DD-HHMM@boox-planner-sync`, attach
`planner-YYYY-MM-DD-HHMM-attach@boox-planner-sync`. In mail, search
`subject:[boox-planner-sync]` (body also has
`[boox-planner-sync] UID: ...`; headers `X-Boox-Planner-Sync: 1`,
`X-Planner-UID`, `X-Planner-Route`) and bulk-delete, or narrow by
date in the subject (`Planner - YYYY-MM-DD`). Deleting the email
does not delete a calendar event already accepted from it: for the
Google adapter calendar use `boox-planner-sync google-cleanup
--dry-run` first, then `--yes` (deletes only tagged events); in
other calendars search `[boox-planner-sync]` / the UID. Nothing is
auto-deleted by the poller.

### Work vs personal routing

Top-level deciding glyph: **empty circle = personal only, circle
with X (X may exceed the circle) = work only, no circle = personal**
(`BPS_GLYPH_ROUTES` remaps, `BPS_DEFAULT_ROUTE` sets no-glyph route).
Personal goes to `BPS_EMAIL_TO` + Google Calendar/Tasks (when configured); work goes to
`BPS_EMAIL_TO_WORK` (only when set), with CalDAV tasks and/or Microsoft Graph (below) when configured.
The glyph works per section: schedule margin (event), beside a Top
Priorities task (that task only), on the notes page (notes section),
and on the reflect page. **Reflect/journal never routes to work from
a day-level glyph**; the explicit override is a circled-X drawn on
the reflect page itself, which includes reflect in the work extract
PDF attached to the work email.

Routing is retroactive and bidirectional: adding the circled-X later
deletes the personal Google calendar/task copies and creates work
copies; erasing it cancels/deletes the work copies (same deterministic
UIDs, bumped SEQUENCE, `ics/<date>-cancel-<route>.ics`, email
METHOD:CANCEL to the old route with no extract attached) and creates
the personal copies. Erasing all ink is the exception: a blank page
never deletes the existing entry.

### Google Calendar / Tasks (optional)

One-time setup:

1. [Google Cloud Console](https://console.cloud.google.com/) -> create
   a project (any name).
2. **APIs & Services > Library**: enable **Google Calendar API** and
   **Google Tasks API**.
3. **APIs & Services > OAuth consent screen**: External, app name
   anything, your email as support/developer contact; add yourself as
   a **test user**. (Unverified-app warning at consent is expected for
   a personal test app -- Advanced > proceed.)
4. **APIs & Services > Credentials > Create credentials > OAuth client
   ID**: application type **Desktop app**. Download the JSON.
5. Copy that JSON to the poller box, then run:

   ```
   boox-planner-sync google-auth ~/google-client.json
   ```

   It prints a consent URL -- open it in a browser on that box and
   approve Calendar + Tasks. No browser there? Add `--manual`, open
   the URL on your phone, and paste back the `http://127.0.0.1:...`
   redirect URL from the address bar after approving (the page itself
   will fail to load on the phone; that is expected).
6. It writes the token file (chmod 600) and prints the
   `BPS_GOOGLE_TOKEN_FILE=...` line for `.env`. Verify with
   `boox-planner-sync google-status`.

Then set `BPS_GOOGLE_TOKEN_FILE` (OAuth token JSON, see `.env.example`) and
events upsert into one separate calendar -- `BPS_GOOGLE_CALENDAR_NAME`
(default `ONYX Calendar`) or `BPS_GOOGLE_CALENDAR_ID`, never silently
primary -- tagged `[boox-planner-sync]` with deterministic ids, so
revisions update in place. Top Priorities tasks upsert into
`BPS_GOOGLE_TASKS_LIST` (default list when unset), checked = completed.
Failures queue and retry next poll. Reset after testing with
`boox-planner-sync google-cleanup --dry-run`, then `--yes`: it deletes
only tagged events on that calendar. `google-status` shows the target.

### Microsoft Graph / Exchange (optional, work route; **not configured by default, untested against a real tenant** - code and unit tests exist, but tenant consent may block it entirely)

Without `BPS_GRAPH_TOKEN_FILE` Graph does nothing at all: no Graph
calendar, To Do, OneNote or sendMail sync, and work copies go by
email/CalDAV only. The GUI Routes card and `graph-status` say so
plainly. No SMTP AUTH needed in principle: work mail can send via Graph `sendMail` as you.
One-time setup:

1. Azure portal > **App registrations > New registration** (any name,
   accounts in your organization). Note the **Application (client) ID**.
2. **Authentication**: set **Allow public client flows** to **Yes**
   (device-code flow, no secret, no redirect URI).
3. **API permissions > Microsoft Graph > Delegated**: add `Mail.Send`,
   `Calendars.ReadWrite`, `Tasks.ReadWrite`, `Notes.Create`
   (`offline_access` is requested at sign-in). Admin consent may be
   required by your tenant -- if consent is blocked, that is
   tenant-side and SMTP remains the fallback.
4. On the poller box:

   ```
   boox-planner-sync graph-auth --client-id <client-id>
   ```

   It prints a URL + code; approve on any browser/phone. It writes
   the token file (chmod 600) and prints the `BPS_GRAPH_TOKEN_FILE=...`
   line for `.env`. Verify with `boox-planner-sync graph-status`
   (resolves the named calendar + To Do list).
5. With `BPS_GRAPH_TOKEN_FILE` + `BPS_EMAIL_TO_WORK` set, work-route
   email (invite + cancellation, ICS/PDF attached) sends via Graph
   instead of `BPS_SMTP_WORK_*`; calendar/To Do/OneNote sync uses the
   same token. Personal mail stays SMTP.

### Exchange ActiveSync (EAS): assessed, not implemented

EAS is not a way around a locked-down tenant, and this project
does not implement it. Honest assessment:

- **Auth wall is the same.** Basic authentication for EAS in
  Exchange Online is disabled (Microsoft removed it tenant-wide);
  modern auth means OAuth tokens, which need an app registration
  and consent -- the same wall that blocks Graph. A tenant that
  refuses app registration will not be bypassed by speaking EAS.
- **It is a device protocol, not an API.** EAS clients create a
  device partnership, negotiate provisioning policies (PIN,
  encryption, remote wipe) and speak WBXML sync commands. A
  home-grown client is a large protocol implementation, and
  presenting as an approved phone model to satisfy conditional
  access / approved-app policies would be impersonation, not
  integration.
- **Policy risk.** Enrolling a personal device identity invites
  quarantine, device quotas and remote-wipe policy onto hardware
  that is not the employer's.
- On-premises/hybrid Exchange with legacy auth still enabled
  would differ, but that is a tenant-specific fact to confirm
  with IT, not an assumption to build on.

Verdict: emailed ICS invites plus CalDAV tasks remain the work
route when Graph consent is blocked. EAS only becomes sane if IT
explicitly sanctions enrolling a device/client for it.

### CalDAV tasks (optional, work checklist)

When the work tenant blocks Graph app registration / SMTP AUTH,
work-route Top Priorities tasks can live in a CalDAV task list
(`VTODO`) instead of Microsoft To Do. Personal tasks still
go to Google Tasks. Set in `.env` (app password, same kind as the
WebDAV one):

```
BPS_CALDAV_URL=https://cloud.example.com/remote.php/dav/calendars/YOU/
BPS_CALDAV_USER=YOU
BPS_CALDAV_PASSWORD=<app password>
BPS_CALDAV_LIST=planner-work
```

`BPS_CALDAV_URL` is the calendar-home and `BPS_CALDAV_LIST` the
task-list name (created automatically on the first work task if
missing); or point `BPS_CALDAV_URL` at the full collection URL and
leave `LIST` unset. Verify with `boox-planner-sync caldav-status`.
Tasks carry the same deterministic UID as Google/Graph tasks,
checked = completed, due = planner date; erasing the circled-X
(route move back to personal) deletes the VTODO. Failures queue
and retry next poll like the other adapters.

### Outbox, mapping, notes backends

The output folder is an **outbox**: after successful delivery
(email/calendar/tasks) delivered extracts/ICS are cleared from it
(`BPS_OUTBOX_CLEAR`, default on); failures stay queued and in the
outbox. Untied-note extracts stay on the server. Full page/zone ->
object audit, Keep/OneNote/To Do research, and planner hot-swap
behaviour: [MAPPING.md](MAPPING.md). Work route can also attempt Microsoft Graph delivery
(`BPS_GRAPH_TOKEN_FILE`: calendar, To Do tasks, OneNote untied
notes) - **untested against a real tenant**, see above.

### Retention

State history is pruned after `BPS_LOG_RETENTION_DAYS` (default 3;
journald equivalent in deploy/README.md). Extracts/ICS/OCR pruning
(local + WebDAV) is opt-in via `BPS_RETENTION_DAYS`, with
`BPS_RETENTION_DRY_RUN=1` to preview; planner and manifest are never
pruned.

**WARNING:** extracts can contain personal/reflect pages. Personal-route
mail belongs in a personal mailbox; work-route mail carries only
work-routed pages (reflect only with its own circled-X). Check your
routing config before pointing either at a real mailbox.

## Run it always-on

On an always-on Linux box, run the poller from a systemd user timer
every 2 minutes instead of keeping `poll` in a terminal. Units and an
installer live in [`deploy/`](deploy/README.md):

```bash
cp .env.example .env && chmod 600 .env   # then fill in BPS_* values
deploy/install.sh
```

`install.sh` copies `boox-planner-sync.service` (oneshot
`poll --once`, environment from the repo `.env`),
`boox-planner-sync.timer` (every 2 minutes, `Persistent=true` so a
poll missed while the machine slept runs once on wake), and
`boox-planner-sync-gui.service` (LAN web GUI, below) to
`~/.config/systemd/user/`, enables the timer and GUI, and runs one
poll to verify.

### Web GUI

`boox-planner-sync gui` serves a responsive, stdlib-only page on
`http://<host>:8766/` (`BPS_GUI_HOST`/`BPS_GUI_PORT`): status,
**Pull + Poll** (`git pull`, `pip install -e .`, `poll --once`, then
the GUI service restarts itself and the page reloads, so new code
appears without a terminal), **Poll Now** and **Restart GUI**
buttons, a **Stats for nerds (last poll)** card (poll duration,
pages/days touched, glyphs detected by kind, OCR crops/words/
characters, unique crops vs cache hits, average sequence
confidence, low-confidence count,
weakest token, OCR engine starts with first-request
spawn+model-load+generation time vs later generation time,
emails sent, checklist tasks synced as upserts -- counts and
timings only, never OCR text, bodies or secrets; persisted as
`last_run_stats` in state, overwritten each poll), logs
(journal, falling back to state history)
with a **Copy Last Error** button (copies the log from the last
error/failure line through the end, ready to paste into a chat),
pending queue, planner list, route info (including the
**Work email only** checkbox above), and a WebDAV folder
browser (planner folder + Extracts: names/sizes/mtimes) -- usable from a phone
browser on the same LAN, no terminal needed. Secrets are never shown.

Install/URL: `deploy/install.sh` (above) installs and enables the
GUI service alongside the timer; no extra dependencies or build step
(stdlib only). Find the host's LAN address with `hostname -I` on that
box, then open `http://<that-address>:8766/` from a phone/computer on
the same network (e.g. `http://192.168.1.50:8766/`). To try it
without systemd, run `.venv/bin/boox-planner-sync gui` in the checkout
(`--host`/`--port` override `BPS_GUI_HOST`/`BPS_GUI_PORT`).

Token: set `BPS_GUI_TOKEN=<some long random string>` in `.env` and
restart the GUI (`systemctl --user restart boox-planner-sync-gui`).
The page then prompts for the token once and keeps it in that
browser's localStorage; every API call sends it as `X-BPS-Token`.
Without a token, anyone on the LAN can press Pull + Poll -- fine on a
trusted home network, not on a shared one. Changing the token
invalidates browsers holding the old one (they get prompted again).

LAN only: the GUI is plain HTTP with no TLS and its buttons run
`git pull` + install + poll, so **never port-forward it** and never
expose it to the internet. It only works from the same LAN today.
Future remote-access direction: reach it over a VPN instead --
Tailscale/WireGuard (or similar) joining phone and host, then open
the same URL at the host's VPN address, still with `BPS_GUI_TOKEN`
set. That keeps the port off the public internet; a public,
authenticated, TLS front end is deliberately not planned.

If the page hangs on loading: confirm phone and host are on the same
network, the service is up, and no host firewall blocks the port:

```bash
systemctl --user status boox-planner-sync-gui.service
journalctl --user -u boox-planner-sync-gui.service -n 50
systemctl --user list-timers boox-planner-sync.timer
journalctl --user -u boox-planner-sync.service -f
```

To keep polling while logged out and from boot, enable linger
(`loginctl enable-linger "$USER"`). Suspend, log rotation, changing
the interval, and uninstalling are covered in
[deploy/README.md](deploy/README.md).

## Tests

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
```

Tests generate synthetic planners (different layouts, date formats,
page sizes) covering hot-swap mapping, and cover
delta grouping by page date, extract contents, ICS UID/SEQUENCE
revision behavior, retroactive routing/erasure handling, and the poller cycle with
a mocked WebDAV client.

## Roadmap

See [ROADMAP.md](ROADMAP.md). Implemented today: polling, extracts,
ICS, email/Google/CalDAV delivery, bracket timed events, routing.
**Planned / TODO, not working yet:** minus attaching ink to an
existing meeting (currently an ICS stub), square/triangle/envelope
actions, OCR titles fuzzy-matched against Outlook, a bullet-journal
symbol layer, and scheduled-send email drafts.

## Open questions

- Planner file growth over a year (tens to hundreds of MB) vs BOOX
  auto-upload size limits; the source file is never modified
  server-side.
- Whether Outlook delivery can use Microsoft Graph in a given work
  tenant (consent permitting) or has to stay with emailed ICS.

## Provenance rule

Every emitted object (extract, ICS, task/reflect/index/range record,
email, draft) carries `provenance: {date, source, undated, page, kind}`
for the page actually extracted -- a notes-only extract is
provenanced to its notes page, never claimed as the schedule page --
plus `page_provenance` listing every page in the extract, per route
where a day is route-split.
Date comes from the page: printed date (day), hyperlink target
(notes/reflect), section position for an unlinked reflect/notes
section (one page per day, in day order -- reflect is date-bound,
never today), a written date beside a notes-index entry (that
entry, and its note page, are dated by it and the entry gets an
all-day appointment; reading a handwritten date needs OCR enabled,
which is off by default), or enclosed date cells (overview
ranges). Undated indexed notes prefer the ink annotation timestamp
over the sync date, labelled `source=stroke-timestamp`, still
`undated: true` (the stamp can be the file's last-save time if the
device rewrites stamps on save; it is never claimed as a page
date). Pages that cannot be tied to a date and carry no stroke
timestamp (cover, unrecognised) fall back to today's date with
`undated: true`,
`source: fallback-today`, and extract name
`extracts/undated/YYYY-MM-DD-<kind>-<page>-undated.pdf` -- never
silently dated by sync date.


### Checklist running list (staged, TODO - not live yet)

Square-checkbox tasks from Top Priorities (printed boxes and
hand-drawn boxes in that zone; each box reports source and mark
type x/tick in the recognition report) and the to-do PDF, synced
to CalDAV/Google Tasks with a plain-text mirror, per
`docs/checklist-functional-spec.md`. Implemented behind
`BPS_CHECKLIST=off` (default); not yet verified end to end on live
services or real ink. Carry-over annotation writes and confirmation
marks are gated off until the NeoReader merge test passes on a
planner copy. Do not enable expecting a finished feature yet.

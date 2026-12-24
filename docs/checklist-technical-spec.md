# Technical Specification: Checklist tasks, running task list and weekly carry-over

Status: **planned / TODO - not implemented.** Companion to
`docs/checklist-functional-spec.md` (FS). Requirement IDs (FR-n, AC-n,
OQ-n) refer to the FS. Written 2026-12-24 for Sean Stockemer's review
before implementation. The implementer (Copilot or anyone) must not
invent behaviour where this spec is silent: stop and ask Sean, or
record the question in the PR/commit description.
Updated 2026-12-24 with Sean's decisions on OQ-1..OQ-8 (OQ-5 (decided 2026-12-24: if Sean is actively writing, postpone and retry hourly until successful; if device is offline, run on next Wi-Fi/Nextcloud connection) open,
OQ-7 deferred monthly/quarterly).

## 1. Existing system constraints (do not break)

- Python package `boox_planner_sync`, poller on Klopper (upstairs Linux
  host), WebDAV to Nextcloud. Planner PDF is never modified
  server-side today; this feature is the first write-back and is
  therefore gated by the merge test (section 9).
- Ink = Stamp annotations `#ONYX-STROKE`; semantic page diff =
  annotation geometry + low-res render hash. BOOX may rewrite the
  whole PDF on exit; byte comparison is meaningless.
- Page map derived from planner headers/hyperlinks, cached by template
  fingerprint; ambiguous maps are refused. Zones derived from printed
  headings/labels/checkboxes, never hardcoded coordinates
  (`zones.derive_zones`); glyph logic keys off mapped action
  (`BPS_GLYPH_ACTIONS`), `checked-task` -> `task-done` already exists.
- Flood guard/baseline: first run adopts a baseline, per-poll caps and
  duplicate-delivery suppression exist after the 111-email incident.
  All new delivery paths go through the same guard and outbox queue.
- One-way sync: erasing ink never deletes/shrinks emitted objects.
- Provenance on every emitted object. 12-hour time display in
  user-facing output. OCR is off by default today (`BPS_OCR=off`),
  but OQ-1 (decided 2026-12-24) makes task-text OCR a requirement
  for the server list; checkbox open/done detection must still work
  with OCR off, titles then fall back per FR-10.
- Existing adapters: Google Calendar/Tasks (OAuth token file, chmod
  600), CalDAV tasks (VTODO, `BPS_CALDAV_*`, deterministic UIDs,
  checked = completed, due = planner date), SMTP email, IMAP drafts.
  Failures queue in the outbox and retry next poll; state advances
  only after successful processing/upload.
- Circled-X detection is imperfect on real ink; this feature must not
  depend on routing glyphs (FR-14).

## 2. Architecture (planned)

New modules, following existing layout; names are proposals, keep the
existing style:

- `checklist.py` - checkbox slot extraction and open/done
  classification for planner Top Priorities and the to-do PDF.
- `tasklist.py` - running-list state, identity, upsert logic,
  plain-text mirror and done-log rendering, fuzzy OCR->Google
  matching (FR-26).
- GUI mismatch view (existing GUI extended): server vs Google
  mismatches shown as out of whack, prioritize-server /
  prioritize-Google control, per-item manual decision (FR-11).
  Exact GUI surface to be confirmed with Sean; behaviour is spec'd,
  layout is not.
- `carryover.py` - Saturday-night job: collect open tasks, render
  annotation (or fallback PDF), idempotency checks.
- Adapter extensions in the existing Google/CalDAV modules; no new
  credential types.
- CLI: `boox-planner-sync checklist-status` (read-only report),
  `boox-planner-sync carryover --dry-run|--yes [--date YYYY-MM-DD]`
  (manual trigger for testing; `--dry-run` is the default in tests).
- Scheduling: separate systemd user timer on Klopper for carry-over;
  checklist reading rides the existing poll cycle. The two must not
  run concurrently against the planner file (section 8 locking).

Data flow per poll: diff -> zone/glyph extraction (existing) ->
checklist classification -> OCR of task text -> fuzzy match against
Google items (FR-26) -> upserts to server list and Google (matched
points of truth, FR-7) -> text mirror + done-log via outbox ->
state advance. Mismatches below threshold are queued for GUI
decision (FR-11), not auto-resolved. Carry-over is
a separate weekly flow: read running list -> render -> write planner
annotation via WebDAV -> record render in state -> next poll reads
ticks on carried-over boxes as completions of known identities.

## 3. Checkbox detection

### 3.1 Planner Top Priorities (existing zone, extended)

- Slots come from `zones.derive_zones` (printed checkboxes). For each
  slot: task-ink presence in the row (existing), completion ink inside
  the square region.
- Completion test: ink stroke vertices/rects intersecting the square's
  interior shrunk by a border margin (default 15% of box size per
  side, config `BPS_CHECKLIST_BOX_MARGIN`), with total interior ink
  area/length above a threshold (config
  `BPS_CHECKLIST_DONE_MIN_INK`). Border-touching writing strokes that
  only clip the margin band are negatives (FR-2, AC-1).
- Rect-only Stamp ink (no vertices) is handled by rect intersection
  with the same shrunk interior; document the reduced precision, as
  with square/triangle rect-only limits in GLYPHS.md.
- A hand-drawn square in the margin is the existing `square` glyph
  (action `none`, TODO) and is **not** a checklist checkbox. Only
  printed/rendered squares in checklist zones count. Corner brackets
  are never checkboxes.

### 3.2 To-do list PDF

- Known geometry from `scripts/make_todo_pdf.py`: page 442.2 x 592.44
  pt, margin 36, box 11 pt at x=36, rows 26 pt starting TOP=108,
  17 rows/page, priority/done columns at right. Do not hardcode these
  numbers in the pipeline: derive slots from the PDF's drawn rects /
  text positions (checkbox squares are vector rects; column heads are
  text), validate count/geometry, refuse ambiguous layouts. The
  generator constants are a test fixture, not a contract.
- Page identity: page number + "Week of" header ink presence.
  OQ-7 deferred 2026-12-24 (monthly or quarterly most intelligent);
  file identity is part of the key regardless, so cadence can change
  without identity collisions (section 4).
- Priority/done-date columns: record ink presence only (FR-13).

### 3.3 Carried-over boxes

- Rendered squares have known geometry recorded in state at render
  time (page, rect per task identity). Completion detection reuses
  section 3.1's interior test against the recorded rects, so identity
  is exact, never fuzzy (FR-18).

### 3.4 Classification states per slot per sync

`empty` (no task ink), `open` (task ink, square empty), `done`
(completion ink), `ambiguous` (ink present but below/above thresholds
in a way the rules cannot settle). Ambiguous is recorded, never acted
on, and surfaced in `checklist-status`. Thresholds are config, tuned
against Sean's real ink with a labelled fixture set before rollout.

## 4. Data model and task identity

Task record (state + manifest):

```json
{
  "task_uid": "planner-task-2026-12-21-tp2@boox-planner-sync",
  "title": "<OCR text, or Google text after FR-26 fuzzy match>",
  "ocr_text": "<raw OCR, kept for tuning>", "title_source": "ocr|google-fuzzy|generic-fallback",
  "state": "open | done",
  "source": "planner-top-priorities | todo-pdf | carryover",
  "provenance": {"date": "2026-12-21", "page": 123, "kind": "day",
                 "slot": 2, "undated": false},
  "priority_ink": false,
  "done_date_ink": false,
  "first_seen": "ISO-8601", "completed_at": null,
  "carryover_weeks": ["2026-W52"],
  "caldav_uid": "...", "google_task_id": "..."
}
```

Identity rules (deterministic, no fuzzy merging, FR-5):

- Planner Top Priorities: `planner-task-<printed-date>-tp<slot>`.
- To-do PDF: `todo-task-<file-stem>-p<page>-r<row>`. File stem is
  always in the key (OQ-7 deferred; monthly/quarterly expected).
- Carry-over renders reference the original `task_uid`; ticking the
  rendered box completes that UID. No new UID is minted.
- Same UID reappearing with different ink is an update, not a new
  task. A slot reused next week is a different date/slot, hence a
  different UID.
- Collision handling follows existing duplicate-name practice:
  deterministic suffix, recorded, never silent overwrite of a
  different task.

State file additions: `checklist.tasks` map by UID,
`checklist.carryover` map by ISO week (annotation ID, page, rects,
rendered UIDs, timestamp, planner ETag at render), and outbox entries
for mirror deliveries. State writes are atomic (existing pattern);
corrupt/partial state refuses to run rather than guessing.

## 5. Server list (CalDAV) and Google: matched points of truth

- OQ-2 decided 2026-12-24: master on server and in Google; two
  points of truth that must be matched; server-side list cloned from
  Google. Neither store silently overwrites a mismatch (FR-11).
- Reuse existing CalDAV adapter config (`BPS_CALDAV_URL/USER/
  PASSWORD/LIST`) with a dedicated list for the running list
  (proposed default `planner-checklist`), distinct from the existing
  work-route list. Creating the list automatically on first use
  follows existing behaviour. Dedupe against existing routed Top
  Priorities delivery so Google Tasks never holds the same item
  twice under different identities.
- VTODO per task: `UID` = task_uid, `SUMMARY` = title (FR-10),
  `STATUS:NEEDS-ACTION|COMPLETED`, `COMPLETED` timestamp when done,
  `DUE` = provenance date, `DESCRIPTION` = provenance lines only
  (no handwriting content, no paths beyond approved text, FR-9/23).
- Upsert by UID with ETag/If-Match where the server supports it;
  on conflict, re-read and reconcile by state precedence:
  done beats open, newer `completed_at` beats older. Text/state
  mismatches between server and Google are NOT auto-resolved beyond
  FR-26: they surface in the GUI with prioritize-server /
  prioritize-Google and per-item manual decision (FR-11); the chosen
  side then overwrites the other and the decision is logged.
  Manual completion in Nextcloud Tasks UI is honoured on next read
  and suppresses carry-over (OQ-8, decided 2026-12-24).
- Fuzzy matching (FR-26): normalised similarity (e.g. ratio on
  casefolded, punctuation-stripped text) between OCR text and open
  Google item titles; threshold config
  `BPS_CHECKLIST_FUZZY_THRESHOLD`, default 0.75, tunable - Sean
  expects to experiment at 0.60/0.75/0.85 on real ink. Single
  candidate >= threshold: adopt Google identity + text, record
  `title_source: google-fuzzy` and raw OCR. Zero or multiple
  candidates: mismatch queue for GUI, no merge.
- Saturday clearing (FR-12): done items deleted from Google Tasks,
  retained marked done server-side (VTODO STATUS:COMPLETED kept),
  done-log appended (section 6.2). Clearing runs as part of the
  Saturday-night job before carry-over collection, idempotently.
- App password: separate Nextcloud app password for the pipeline,
  local `.env` only, mode 600, never logged (FR-23). Existing
  `caldav-status` extended to report the checklist list.

## 6. Mirrors

### 6.1 Google Tasks

- Existing OAuth token file; dedicated list (proposed
  `BPS_GOOGLE_CHECKLIST_LIST`, default created if missing). Google
  is a point of truth (OQ-2), not a passive mirror: its text wins
  fuzzy matches (FR-26) and its ordering wins in the text mirror
  (OQ-3). Dedupe against routed Top Priorities tasks.
- Upsert by deterministic mapping stored in state (`google_task_id`);
  Google Tasks has no client-chosen UID, so the mapping table is the
  identity bridge. If the mapping is lost, reconcile by exact title +
  notes containing the task_uid; ambiguous matches are reported, not
  guessed. Task notes carry `task_uid` for this purpose.
- Checked = completed. No due date is required (Sean does not write
  due dates on to-dos, OQ-3); provenance date may be stored in notes.
  Saturday clearing deletes completed items from Google (FR-12).
  Google-side edits are matched per FR-11, not silently overwritten,
  except items deleted by Saturday clearing.

### 6.2 Plain-text mirror

- File on Nextcloud via WebDAV (proposed
  `BooxCalendar/checklist.txt`, config `BPS_CHECKLIST_TEXT_PATH`),
  written atomically (upload temp + move, or overwrite with ETag
  check) after each running-list update.
- Ordering: Google priority order (OQ-3 decided 2026-12-24), not
  due-date order.
- Done-log (FR-12): separate basic plain-text file on Nextcloud
  (proposed `BooxCalendar/checklist-done.txt`, config
  `BPS_CHECKLIST_DONELOG_PATH`), append-only, one line per completion
  with task text and completion day where known (actual annotated
  day preferred; fallback "done this week, synced <Saturday date>").
  No formatting requirements; emergency reference only. Appends are
  idempotent by task_uid + completion timestamp.
- Format:

```text
Open tasks (updated 2026-12-24 9:00 PM)
[ ] <task text, Google order>
[ ] <task text>

Done this week
[x] <task text> (done 2026-12-23)
```

- Square brackets here are text characters in a .txt file only; they
  are not the ink glyph. No reflect content, no secrets, no absolute
  local paths (FR-9).

### 6.3 Failure handling

Mirror failures queue in the existing outbox with the task_uid and
target; retry next poll with backoff; duplicate suppression by UID +
state hash. A mirror being down never blocks checklist reading,
CalDAV upsert, or planner processing (FR-8, AC-9). Flood guard caps
apply to first-run mirror volume (FR-22).

## 7. Carry-over rendering

### 7.1 Annotation design

- One FreeText annotation per rendered item (box + typed title), or
  one FreeText block plus vector square annotations - implementer's
  choice, justified in code review against NeoReader rendering.
  Annotation name/ID deterministic:
  `bps-carryover-<ISO-week>-<task_uid-hash>`; the week-level set is
  recorded in state. Re-render deletes/replaces only annotations with
  the `bps-carryover-` prefix for that week; Sean's ink annotations
  are never touched.
- Placement (OQ-4 decided 2026-12-24): Sunday day page from the
  page map (printed date = Sunday), Top Priorities zone geometry
  from `zones.derive_zones`; if Sunday Top Priorities already has
  handwriting, render in the notes area ON the Sunday page itself.
  Never the separate Sunday notes page. If neither area fits,
  overflow rule applies; never silently move to another page.
- Font: a serif available to the PDF annotation appearance stream,
  size matched to Top Priorities row height; exact planner font
  (Latin Modern Roman) not required (FR-16). Appearance stream must
  be generated so NeoReader renders it without editing; test in
  section 9.
- Overflow: cap = slots that fit the zone (config
  `BPS_CARRYOVER_MAX_ITEMS`); remainder line rendered explicitly
  (FR-19).
- Write path: download planner via WebDAV, verify ETag unchanged
  since poll, add annotations with PyMuPDF, upload, verify new ETag,
  record render. Any step failing leaves the server file untouched
  or restores the pre-write copy kept locally for the job duration.

### 7.2 Fallback PDF

If section 9 fails: generate/update a separate to-do PDF (same style
as `examples/todo-list.pdf`) with typed open items and square boxes,
uploaded to the to-do sync location Saturday night. Ticks in it are
read by section 3.2 with identity from recorded rects (section 3.3).
Same idempotency and overflow rules.

### 7.3 Scheduling

- systemd user timer on Klopper, Saturday 9:00 PM Europe/Berlin
  default (config `BPS_CARRYOVER_TIME`, confirm OQ-5 (decided 2026-12-24: if Sean is actively writing, postpone and retry hourly until successful; if device is offline, run on next Wi-Fi/Nextcloud connection)), with
  `Persistent=true` so a missed run (host asleep) fires on wake -
  but if it wakes after Sunday noon, skip rendering onto Sunday and
  log; stale injection is worse than none.
- Preconditions: planner ETag stable (existing stability wait), no
  poll in progress (lock file shared with poller), page map
  unambiguous, Sunday page exists in map. Otherwise skip + log
  (FR-21).

## 8. Concurrency, conflicts, failure modes

| Failure | Required behaviour |
|---|---|
| BOOX uploads planner during carry-over write | ETag check before upload; abort write, retry next scheduled/manual run; never overwrite Sean's upload |
| Duplicate carry-over run | Deterministic annotation IDs; second run replaces same set (FR-17) |
| Annotation present but state lost | Detect `bps-carryover-` prefix on page; adopt or replace, never stack duplicates |
| Tick erased after completion | Task stays done (FR-4) |
| Whole page erased | Nothing deleted (existing rule) |
| CalDAV/Google/text mirror down | Outbox queue, retry, no duplicates (section 6.3) |
| Manual edit in Nextcloud Tasks | Honoured; completion suppresses carry-over (OQ-8); conflicts logged, done beats open |
| Manual edit in Google Tasks | Matched point of truth: mismatch surfaced in GUI, prioritize-server/Google or per-item decision (FR-11); Saturday clearing still deletes done items from Google |
| OCR misreads task text | Fuzzy match >= threshold adopts Google text (FR-26); below/multi-candidate -> GUI mismatch, no auto-merge |
| Saturday clearing rerun | Idempotent: Google deletions and done-log appends keyed by task_uid, no duplicates |
| Historical ink on first run | Baseline adoption + caps; no flood (FR-22) |
| Ambiguous checkbox ink | Recorded `ambiguous`, no state change, surfaced in status |
| Planner variant/year swap | Page map re-derived; checklist zones re-derived; identity uses printed dates, survives swap |
| To-do PDF replaced with fresh file | New file stem = new identities (OQ-7 deferred, monthly/quarterly expected); old tasks remain until done/cleared |
| Clock/timezone error | All scheduling Europe/Berlin; timestamps stored UTC ISO-8601, displayed 12-hour local |

## 9. Merge test protocol (gate before live write-back)

On a **copy** of the planner, never the live file:

1. Copy planner to a test WebDAV folder; point BOOX at the copy.
2. Server-side: add carry-over annotations for a known Sunday page
   using the production code path (`carryover --yes` against the
   copy). Record annotation IDs/rects.
3. On BOOX: open the copy, choose **merge** (Sean's normal choice),
   verify typed items + squares render legibly in NeoReader.
4. Tick one rendered square with the pen; write unrelated ink
   elsewhere; exit; let it sync.
5. Server-side: verify (a) annotations survived, (b) tick ink is
   present inside the recorded rect, (c) unrelated ink intact,
   (d) no duplicate annotations, (e) file opens cleanly in PyMuPDF
   and page map still derives.
6. Repeat open/merge/exit once more; verify annotations still present
   and not duplicated or dropped by BOOX rewrite.
7. Also test the "keep server side" choice once, to document what it
   destroys, so the risk is known, not discovered.
8. Pass = all of 3-6. Fail = fallback PDF (section 7.2) becomes the
   design; annotation path is marked TODO in README with the failure
   recorded. Sean signs off the result before live use (AC-6).

## 10. Configuration (proposed env, `.env` on Klopper only)

```text
BPS_CHECKLIST=off|on                 # master switch, default off
BPS_CHECKLIST_BOX_MARGIN=0.15
BPS_CHECKLIST_DONE_MIN_INK=<tuned>
BPS_CHECKLIST_TODO_PATH=<webdav path to to-do PDF>
BPS_CHECKLIST_TEXT_PATH=BooxCalendar/checklist.txt
BPS_CHECKLIST_DONELOG_PATH=BooxCalendar/checklist-done.txt
BPS_CHECKLIST_FUZZY_THRESHOLD=0.75   # experiment 0.60/0.75/0.85
BPS_CALDAV_CHECKLIST_LIST=planner-checklist
BPS_GOOGLE_CHECKLIST_LIST=<name>
BPS_CARRYOVER=off|annotation|fallback-pdf
BPS_CARRYOVER_TIME=Sat 21:00         # Europe/Berlin
BPS_CARRYOVER_MAX_ITEMS=<zone slots>
```

Defaults keep the feature fully off until Sean enables it stage by
stage (section 12). No secret values in repo, docs, or examples;
`.env.example` gets names and placeholders only.

## 11. Testing plan

- Unit: checkbox classification with synthetic stroke rects/vertices
  (open, X, tick, fill, border-touch negative, writing-line clip,
  rect-only Stamp), slot derivation from generated to-do PDF,
  identity/dedupe, text mirror rendering, VTODO/Google payload
  building with fake servers (existing adapter test style).
- Fixture: hand-labelled real-ink pages from Sean's planner/to-do PDF
  (AC-1 ground truth), stored as geometry JSON, not personal page
  images, in the public repo.
- Integration: poll cycle with mocked WebDAV (existing harness):
  tick between syncs, erasure, first-run flood guard, mirror outage
  queue/retry, duplicate run idempotency.
- Carry-over: dry-run rendering on planner copy, annotation
  replace-not-stack, overflow line, ETag-change abort, Sunday-ink
  behaviour per OQ-4.
- Merge test: section 9, manual with Sean, before live enablement.
- Regression: full existing suite green; routing/extract/ICS/email
  behaviour unchanged with `BPS_CHECKLIST=off` and with it on.

## 12. Rollout and rollback

1. Stage 0: specs approved by Sean. OQ-1..OQ-4, OQ-6, OQ-8 decided
   2026-12-24; OQ-5 (decided 2026-12-24: if Sean is actively writing, postpone and retry hourly until successful; if device is offline, run on next Wi-Fi/Nextcloud connection) (Saturday-night time/deferral) still open;
   OQ-7 deferred (monthly/quarterly to-do PDF).
2. Stage 1: checklist reading + state + `checklist-status`, no
   delivery. Verify against real ink (AC-1, AC-2, AC-4).
3. Stage 2: CalDAV running list + text mirror. Verify AC-3, AC-5,
   AC-9, AC-10.
4. Stage 3: Google Tasks mirror. Verify dedupe/reconcile.
5. Stage 4: merge test on copy (section 9). Sean sign-off.
6. Stage 5: carry-over live (annotation or fallback per test),
   timer enabled. Verify AC-6, AC-7, AC-8 on a real week.
- README/ROADMAP updated per stage, TODO until verified (FR-24).
- Rollback: `BPS_CHECKLIST=off` / `BPS_CARRYOVER=off` stops all new
  behaviour; existing tasks/annotations remain but are inert;
  carry-over annotations removable by prefix with a documented
  one-off command; no planner content is ever at risk because only
  prefixed annotations are touched.

## 13. Risks

- NeoReader merge semantics unknown until tested (section 9); the
  fallback exists precisely for this.
- Checkbox threshold tuning on real ink may need iteration; ambiguous
  state prevents confident wrong completions meanwhile.
- OCR quality on Sean's handwriting is unproven; FR-26 fuzzy matching
  and GUI mismatch handling exist because OCR will misread. Threshold
  tuning (0.60/0.75/0.85) on real ink is required before trusting
  auto-adoption; wrong auto-merge is worse than a GUI prompt.
- Two points of truth (server + Google, OQ-2) can drift; mismatch
  GUI and Saturday clearing semantics must be verified, and dedupe
  against routed Top Priorities delivery must hold, or Google Tasks
  fills with duplicates.
- Planner file growth and BOOX upload limits with annotations added
  weekly; monitor file size in `checklist-status`.
- Copilot implementing beyond spec: mitigated by Sean's review gate,
  stage-by-stage rollout, and AC tests as the definition of done.

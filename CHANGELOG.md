# Changelog

## Unreleased

- **Weekly/monthly planning reminders, Monday 8:30 AM.** Weekly
  ink OCRs per day cell and schedules one week-ahead email for
  Monday 8:30 AM of that week (items slotted by day, extract
  attached); monthly ink splits into week-sized packages, one
  Monday email per touched week row. Future weeks hold in state,
  the 2-minute poll sends when due (`BPS_TIMEZONE`, default
  Europe/Berlin), current ongoing week sends next poll, finished
  weeks never email (extract/record only, undecided). Re-touch
  before Monday revises, weekly+monthly merge, baseline/flood
  guard unchanged. Hard cell boundaries, never full-width OCR;
  monthly cells much smaller, OCR expected worse. Synthetic/
  blank-planner tests only, real-ink verification pending.

- **Indexed/general notes: one aggregate email per poll, async.**
  Sean wrote on Note 3 (2026-12-25) and nothing arrived: non-day
  pages were uploaded to Extracts and delivered to Google/Graph
  only -- email delivery only ever received days. Day-associated
  material stays one day email; ALL indexed pages touched in
  one poll/session (a 3-hour meeting across many pages) dump
  into ONE aggregate email with full-page OCR per page (line
  segmentation + long-line word-gap chunking, `BPS_NOTES_OCR`
  gate, OCR+X exclusion), every extract PDF attached,
  provenance page/note number,
  undated flagged, stroke timestamp when available, index
  title/date when readable, and no ICS unless a dated index
  entry exists (then that entry's all-day ICS rides along).
  Produced by a separate async processor job (detached
  `notes-job` subprocess spawned after day delivery; snapshot of
  touched pages with ink, since extracts are flattened) so long
  OCR never blocks the day job. Timing kept as is: same poll
  triggers it when indexed ink is there, no separate schedule
  yet (daily / 2-3x-week cadence is a future optimisation from
  measured volume/runtime). Failures queue in pending
  deliveries and retry like day mail;
  baseline/flood guard unchanged. Synthetic tests only;
  real-ink verification pending Pull+Poll (rewrite/touch Note 3).

- **Ink-density centres: no descender phantom row, notes lines
  stop fragmenting by letter height, plus below the list is
  not a tick.** Jan 22 test (checked 2026-12-25): Top
  Priorities "Top priorities / State elections / US Congress /
  +123" (plus below the last printed box) came back with a
  phantom "spr" row from the descenders of "Top priorities"
  and "123" marked done/tick; notes line 3 ("It's just one of
  hundreds") fragmented into ascender/x-height/descender
  clusters while line 1 read perfectly. Root cause in both:
  stroke rect centres track the tallest letter, not the
  writing. Row membership and notes line clustering now use
  the length-weighted ink centre of each stroke polyline
  (most ink length sits in the x-height band), strokes assign
  to their nearest row centre, row OCR crops render only
  row-assigned ink, and notes fragment merging is best-pair
  first with an absolute 19 pt cap (distinct tall lines at
  24-28 pt pitch stay distinct). A plus in the checkbox
  column below the last printed box is title text "+123",
  open -- never a tick in the box above, never force-add.
  Synthetic Jan 22 geometry tests; real-ink verification
  pending Pull+Poll and a retest page.

- **Long notes lines chunk at word gaps; reflect OCR; outbox
  reasons.** Jan 18 (2026-12-24 22:12 email, extract cross-
  referenced visually): 4 full-width notes lines (~265x30 pt,
  aspect ~9:1) OCR'd as dash garbage and 10 fragments out of
  order, and the 3 reflect lines were absent (reflect ink was
  not OCR'd at all). TrOCR resizes every crop to 384x384, so
  full-width lines squash ~9x horizontally. Lines wider than
  190 pt at aspect >6 now split at word gaps into sub-crops of
  aspect <=~5 and stitch in reading order; fragment clusters
  from ascender/x-height centre jitter merge back into one
  line. Reflect pages OCR as their own "Reflect (OCR)" email
  section, gated stricter than notes (personal copy only, not
  work_only-redirected; work copy only when reflect is in
  work_kinds). Outbox: the GUI count was ledger entries, and
  delivered keep-server (notes) entries accumulated forever,
  so it sat at 5 looking stuck. Delivered keep-server entries
  now retire from the ledger (files stay), entries ledgered
  with no required adapter recompute required adapters once
  configured, delete failures keep the entry with the error,
  and the GUI lists each entry with plain reason + age.
  Synthetic geometry tests only; real-ink verification pending
  Pull+Poll and a full-width notes retest.

- **Per-poll OCR crop cache + unchanged-task sync skip.**
  Klopper 2026-12-24 21:49: one touched page (2027-01-18),
  1 day, outbox cleared, service consumed 7m48s CPU, while
  no-change polls take ~1.6s -- so the cost is OCR generation,
  not scanning. Audit found redundant generation: the pipeline
  OCRs every Top Priorities slot for the email checklist, then
  checklist sync re-read the same slots for Google/CalDAV, and
  bracket/plus/envelope rows can repeat one schedule crop.
  Identical PNGs within a poll now reach the engine once
  (cache keyed by PNG hash + engine command + dictionary/
  lexicon state, cleared at poll boundaries, failures never
  cached, injected callables without a declared engine identity
  never cached). Stats for nerds reports unique crops vs cache
  hits. The pipeline/checklist closures also now return the
  full OcrResult instead of text-only, which had been silently
  discarding confidence/tokens when BPS_OCR_CMD was set.
  Unchanged Google checklist tasks are no longer re-PATCHed on
  every changed poll (signature skip; heal pass forces so
  duplicate healing still re-upserts; CalDAV unchanged because
  its GET is the manual-completion readback). Remaining cost
  is real TrOCR beam-search generation per unique crop on the
  T450; Klopper timing of the improvement is not yet measured.

- **GUI Pull+Poll no longer races its own restart.** The GUI
  restart was scheduled inside the action, before the HTTP
  response was written, so the restart could drop the very
  connection carrying the result: on Klopper (2026-12-24
  21:32) the poll succeeded but the phone showed
  "error: TypeError: Failed to fetch" and the journal got a
  ConnectionResetError traceback. The restart is now only
  decided during the action and scheduled after the response
  is flushed; connection resets while responding are swallowed
  quietly. The page also treats a dropped connection during
  Pull+Poll / Restart GUI as "GUI restarting" and waits for a
  new GUI process (status now carries a per-process `gui_boot`
  id, so it cannot reload into the old process still answering
  during the restart delay) instead of showing a scary error
  for a poll that succeeded.

- **Mismatch diagnosis: why queued, in plain language.**
  Every checklist mismatch now carries a diagnosis category
  and plain reason: correct reading with no existing Google
  match, likely OCR misread, fuzzy below threshold, ambiguous
  near-tie (never auto-merged, even above threshold),
  case/punctuation-only (auto-adopted), duplicate/tuple
  already exists, or possible slot-bleed/phantom (hand-drawn
  box duplicating an adjacent printed slot). A candidate
  below the plausibility floor (threshold - 0.25, min 0.45)
  is not a merge target: the task is created as new and never
  queued -- Jan 13 "Let's ." at 0.364 no longer needs a
  decision, and already-queued no-plausible entries
  auto-dismiss on the next poll. Queued candidates are the
  scored plausible ones, not an arbitrary slice of the Google
  list. Aggregate diagnosis counts are logged in the
  checklist summary, kept cumulatively in state, shown on the
  GUI card, and in Stats for nerds for threshold tuning.

- **OCR case from ink geometry.** TrOCR's sentence-case prior
  flattened block capitals (`TASK TASK TASK` -> "Task task
  task"). Stroke-cluster heights are now measured against the
  line's cap line/baseline/x-height: uniform cap-height words
  or lines are uppercased, a cap-height first letter with a
  mixed rest is capitalised (`Let's`, `Poop`), everything else
  passes through. Restoration only adds case -- ALL-CAPS
  readings (the handwritten email signal) are never
  lowercased, and dictionary rerank already skips ALL-CAPS
  cores. Connected cursive is refused (no per-letter
  clusters); `BPS_OCR_CASE_GEOMETRY=off` disables.

- **GUI checklist mismatch card shows the original.** A
  mismatch was a bare OCR string + score ("Let's ." 0.364,
  Jan 13 page, 2026-12-24) with confusing "Use Google: this
  is a task" buttons and no way to see the ink. Mismatch
  records now carry provenance (planner date, page, section,
  slot, box source) threaded from the slot at read time plus
  a capped ink-crop thumbnail captured then (staging planner
  is overwritten next poll, extracts are flattened). The card
  shows provenance, the crop, and an extract-PDF button when
  the local copy is still in `state/work/out/.../extracts/`
  (served by validated date only, resolved path must stay in
  the out root, token header required; extracts are an outbox
  so absence is normal and labelled). Old entries backfill
  provenance from the task record, then the task UID
  (date+slot; page honestly unknown). Buttons relabelled
  "Keep OCR text: X" / "This is existing Google task: Y" /
  Dismiss. Headline is date-first with bare score
  ("2027-01-13 slot 4 - OCR: Let's . - 0.364 below
  threshold"), no "best score" label. Dismiss actually works
  now: resolving searches per-planner scopes (the card
  aggregated them; resolve only checked top-level, so Sean's
  Dismiss silently did nothing), works even if the task
  record is gone, persists a dismissal key (uid + OCR text)
  so the same reading never re-queues next poll, and the UI
  removes the card visibly with feedback (failure shown, not
  swallowed).

- **Notes OCR: tall handwriting line segmentation.** Large
  cursive spanning ~2 ruled lines (Jan 16 notes, 2026-12-24
  evening: line 1 read, line 2 garbled, following lines mostly
  missing) broke two ways: centre-vs-growing-union clustering
  cascaded -- a descender-heavy word dragged the line centre
  down, the next line fell inside tolerance and merged, and the
  single-line engine dropped the merged text; and per-line crops
  rendered any stroke intersecting the clip, dragging fragments
  of neighbouring lines into the crop. Now strokes cluster by
  core-band overlap (middle 40% of each stroke, median band per
  line, best match not first fit; i-dots/bullets attach after
  substantial strokes, by horizontal alignment + ascender zone),
  ruled lines are not consulted, and notes crops render only
  that line's strokes (`render_ink_png(only=...)`, bullet and
  underline excluded too). OCR-X exclusion unchanged. Synthetic
  stroke tests only -- the Jan 16 extract was flattened, no
  annotations to replay; real-ink verification pending.

- **Email body-part toggles in the GUI + selectable HTML.**
  Routes card checkboxes for the plain-text/Markdown part and
  the HTML part, persisted as `BPS_EMAIL_PLAIN`/`BPS_EMAIL_HTML`
  in `.env` like work-email-only (next poll, no restart). Both
  on = multipart/alternative, either alone sends only that
  part (Graph sendMail follows: HTML-only sends an HTML body),
  both off is allowed, body falls back to clean
  plain text; presentation only, ICS/PDF + task delivery
  decoupled. Previously the plain part was always present and
  clients displayed the HTML alternative; there was no
  `user-select:none`, but checklist text sat inside a `<label>`
  tied to a disabled checkbox, unselectable in some clients --
  label wrapper dropped and `user-select:text` set explicitly.

- **Google Tasks duplicate healing actually heals.**
  The 2026-12-24 evening screenshot ("1 23" Jan 15/16, "4 123"
  Jan 15, "123"/"Task task task" Jan 14 twice) came from polls
  before the plus/whitespace/pagination fixes were pulled, but
  four gaps kept it alive: Google title matching was exact-only
  (now whitespace/case-insensitive, so "1 23" finds/heals
  against "123" at the same due date); plain duplicates already
  in state were re-upserted forever (now suppressed in sync,
  earliest kept, later Google/CalDAV copies deleted, force-add
  exempt); existing OCR titles never healed (now targeted:
  whitespace/punctuation variants and newly detected leading
  plus/t, e.g. "4 123" -> "+123", without rename churn); and a
  no-change Pull+Poll never ran checklist sync (now one
  sync-only heal pass gated by a state heal-version marker).
  Plus-beside-the-box detection widened for real ink: slanted
  strokes, overlap of the checkbox edge, single-stroke plus/t.
  Real-ink/Klopper verification pending -- not live-verified.

- **Stats for nerds (last poll) in the GUI.** Each poll times and
  counts itself in memory (hooks in the OCR funnel/engine and
  delivery paths; no extra I/O or subprocesses) and persists one
  `last_run_stats` object in state: duration, outcome, planners
  checked, pages touched, days emitted, glyphs detected by kind,
  OCR crops/words/characters, OCR time, average (calibrated and
  raw) sequence confidence, low-confidence count, weakest token,
  engine starts, first persistent-engine request time
  (spawn+model-load+generation, inseparable from outside) vs
  later generation time, one-shot engine crops/time, emails sent
  (incl. queued retries), deliveries retried, checklist tasks
  synced (upserts, Google/CalDAV split -- sync re-upserts open
  tasks, so this is not a new-task count), errors. The GUI card
  renders an allowlist-sanitized copy: no OCR text (weakest-token
  fragment excepted), no bodies, no secrets. No-change and error
  polls record too.

- **TrOCR model loads once per poll, not once per crop.** A
  `trocr_ocr.py` OCR command now runs as one persistent `--serve`
  subprocess for the whole poll (NDJSON base64-PNG requests, JSON
  readings with confidence/alternatives/tokens unchanged), stopped
  at poll end; previously every crop respawned Python and reloaded
  the model. Plain-text engines (tesseract) keep one-shot-per-crop
  exactly. `BPS_OCR_PERSISTENT=auto|on|off` (auto = trocr_ocr.py
  only), per-crop timeout `BPS_OCR_TIMEOUT` (default 120s); a
  serve failure/timeout degrades that crop to one-shot and
  disables persistence for the rest of the poll. Measured with a
  simulated 0.5s engine load: 10 crops 5.33s one-shot vs 0.53s
  persistent (spawn count 10 vs 1, unit-tested). Real TrOCR load
  time on the poller host is **not** measured here (no torch/model
  in the dev environment) -- first crop per poll still pays it.

- **TrOCR token-level confidence.** `scripts/trocr_ocr.py` now also
  emits the winning beam's per-token probabilities
  (`compute_transition_scores`, normalised) as `tokens`
  (text/probability/position/char_offset) plus `weakest_token`.
  Threaded through `OcrResult`, schedule/notes/checklist reports,
  the email low-confidence flag (a weakest token below
  `BPS_OCR_LOW_TOKEN_CONFIDENCE`, default 0.50, flags even when
  sequence confidence averages out fine) and `ocr-test`. Tokens
  describe the engine's raw top reading; if a runner-up beam wins
  the dictionary rerank they are dropped, not misattributed.
  Surfacing only -- **not** fine-tuning; the model is unchanged.
  Real-ink verification pending.

- **TrOCR confidence + personal calibration/lexicon.** The TrOCR
  engine script now emits JSON: beam sequence confidence plus
  runner-up alternatives (plain-text engines unchanged, no
  confidence). Alternatives are reranked by confidence +
  dictionary/personal prior; low-confidence readings are flagged
  in the email recognition report with alternatives, confident
  ones stay silent. `ocr-learn --raw ... --corrected ...
  [--confidence x]` teaches a personal lexicon (corrected words
  join rerank vocabulary, exact misreadings become substitutions)
  and calibration samples; `ocr-calibration` reports observed
  accuracy per confidence bin, and reported confidence shrinks
  toward it (5+ samples/bin). This is lexicon/calibration
  learning, **not** TrOCR fine-tuning. Lexicon state:
  `BPS_OCR_LEXICON_FILE` or `state/ocr-lexicon.json` (local,
  gitignored). Real-ink verification pending.

- **Dictionary-confidence OCR reranking (not a gate).** Near-miss
  OCR words are corrected toward a unique dictionary neighbour
  with a margin over the runner-up; OCR confusions (rn/m, 1/l,
  0/o, cl/d) score best. Unknown words, names, numbers and
  abbreviations pass through unchanged -- nothing is dropped or
  blanked for lacking a dictionary entry. Bundled EN/DE common
  words, extra lists via `BPS_OCR_WORDLIST`, off via
  `BPS_OCR_DICTIONARY=off`.

- **Plus-on-checkbox force-add; no tuple tasks.** A plus drawn
  on a Top Priorities printed checkbox force-adds the task even
  when an identical title already exists (and is no longer read
  as a done mark). A plus beside the box is title text (`+123`),
  a tall standalone t beside it is `t 123`; both are excluded
  from the OCR crop and re-attached canonically. Plain duplicate
  titles are suppressed across dates, whitespace-insensitively
  (`123` == `1 2 3`), against open state/Google tasks; forced
  duplicates POST as new Google tasks and are not healed away
  by the original's sync. Real-ink verification pending.

- **Tasks: OCR title only, no generic/UID pollution.** Checklist
  OCR is now actually wired into the poll (it never was, so every
  title fell back to generic "Planner task <date> item N"), the
  checklist scan covers changed pages only instead of the whole
  planner every poll (historical ink re-surfaced as new tasks
  after baseline), and a >30-new-task poll adopts as baseline.
  No OCR text = no task delivered (Google/CalDAV/Graph) and no
  generic line in the email checklist; legacy generic titles are
  never re-delivered and heal once OCR reads the row. Task titles
  are the OCR text only -- no project tag, no UID/provenance in
  visible notes/description; dedupe is hidden (stored Google id,
  title+due, CalDAV resource UID, legacy UID notes adopted and
  cleared). Hand-drawn box on a printed row is that row's task
  (no tpN/tphN duplicates), and row membership is by stroke
  centre so tall writing no longer mints phantom items in rows
  above/below (2027-01-11 extract: one item, five reported).

- **OCR exclude marker + ink-only per-row OCR.** Writing `OCR` at
  the top-left of the notes section with a big X over the letters
  excludes that notes block from OCR (geometry detection; letters
  alone, plain X alone, or X elsewhere do not). All OCR crops now
  render annotation ink only on white -- printed labels, ruled
  lines and checkbox outlines no longer reach the engine -- and
  checklist rows crop tight to the writing right of the checkbox,
  with no OCR call for a row without writing. Notes lines already
  cropped per line; they now get the ink-only render too. OCR
  engine/quality itself unchanged.

- **Top Priorities glyph false positives + notes OCR.** Handwritten
  letters in Top Priorities rows no longer read as circle/triangle/
  square: those glyphs must now be glyph-sized and isolated from
  neighbouring writing (printed text was never scanned -- annotation
  strokes only). Recognition-report/tag lines are deduped. Explicit
  `BPS_NOTES_OCR=on` now runs notes-section + Top Priorities OCR
  into the email even when `BPS_OCR=off` (bracket/plus OCR stays
  off), and work-email-only delivery includes the work-gated notes/
  checklist sections in the personal-route copy it sends to work.

- **Glyph transcription tags.** Every registered glyph except the
  bracket now transcribes into email (recognition report), ICS
  DESCRIPTION (all-day, timed block for glyphs inside the span,
  attach for its hour) and the per-day OCR txt as a Unicode icon
  tag with zone position, e.g. `✉ envelope [zone=margin, 1:00 PM]`
  (plus `+`, minus `−`, triangle `△`, square `□`, box-around `▭`,
  checked-task `☑`, circle `○`, circle-x `⊗`, resend `↩`). The
  bracket is excluded -- its slot is already in the timed ICS.
  Tags are route-filtered per copy (bracket-span aware), envelope/
  resend detailed report lines carry their tag and are now
  route-filtered too, glyph records/state/manifest carry `tag`,
  pending-delivery retries preserve tags, and emailed ICS
  attachments declare `charset=utf-8` so icons survive mail
  clients. Detection scope unchanged (notes-section envelope not
  detected yet).

- **Capture/replay test fixtures.** `boox-planner-sync fixture arm
  --name jan3-comprehensive` arms a one-shot capture: the next poll
  that sees a changed planner saves `fixtures/<name>/` (changed
  planner PDF, previous staging PDF as baseline, state-before
  snapshot, meta with etag/today/settings/hashes) before processing,
  then disarms -- even if processing fails, so retries cannot
  overwrite the evidence. `fixture replay fixtures/<name>` reruns
  that exact change offline (local pipeline only; no WebDAV, email,
  calendar or task delivery; fixture read-only; OCR off unless
  `--ocr`), `--record` writes `expected.json` and later replays
  compare against it (non-zero exit on mismatch). `fixture
  capture/status/disarm` cover local-file capture and arm
  management. Fixtures hold real handwriting/state and are
  gitignored. Not yet captured on real ink: the earlier Jan 3
  comprehensive test survives only as extract/ICS output, not as a
  replayable source planner + state, so it must be re-captured once
  with `fixture arm`.

- **Top Priorities checklist in work email.** The work-route email
  body now includes a checklist section (distinct from notes OCR):
  every printed/hand-drawn Top Priorities checkbox with checked
  state (`- [x]`/`- [ ]` plain, disabled HTML checkbox list;
  ambiguous marks shown `[?]`), item text OCR'd from the row where
  available. `BPS_CHECKLIST_EMAIL=work` (default), `on` = every
  route, `off` disables. Independent of the checklist sync gate.

- **Circled-asterisk resend glyph (Sean's choice).** Default
  `BPS_RESEND_GLYPH` is now `circled-asterisk`: a circle with a
  three-line asterisk inside (six-spoked wagon wheel), asterisk
  lines protruding through the circle tolerated. Three spokes
  distinguish it from circled-X routing (two diagonals); the
  circle distinguishes it from a plain work asterisk.
  return-arrow/double-asterisk/circled-r/any remain configurable.
  Report-only default mode unchanged; not yet tuned on real ink.
  Hierarchy attribution: a glyph inside a nested appointment also
  counts for every outer appointment containing it; report/trigger
  list all containing appointments, innermost first.

- **Sent-object log + dedupe, resend glyph (report-only), HTML email,
  verify helper.** Every sent ICS/invite/cancellation is recorded in
  local state (authoritative) keyed by planner + route + UID with a
  content hash (SEQUENCE/DTSTAMP/method/organizer excluded): an
  unchanged object is never attached again and a day/route with
  nothing changed sends no email; changed times/title send as a new
  revision. Plain-text mirror appended on WebDAV
  (`BPS_SENT_LOG_PATH`, default `sent-objects.txt` under the output
  path). Resend glyph detection beside schedule blocks is
  **report-only by default** (`BPS_RESEND_MODE=report|on|off`,
  `BPS_RESEND_GLYPH=circled-asterisk|return-arrow|double-asterisk|circled-r|any`;
  plain asterisk conflicts with work usage);
  with `on`, a fresh sighting resends that appointment once despite
  the log. Email body format `BPS_EMAIL_FORMAT=html` (default: HTML
  rendered body, clean readable plain part without Markdown syntax)
  | `markdown` | `both`. `boox-planner-sync verify` cross-checks
  extract PDF vs ICS objects vs OCR text (dates/times/UIDs) and
  reports mismatches. Not yet tuned on real handwriting; resend
  triggering not enabled by default.

- **Half-hour brackets, report-only email glyph, hand-drawn
  checkboxes, address OCR.** Bracket endpoints round to 30-minute
  increments by default (`BPS_BRACKET_INCREMENT_MINUTES`; rounding
  the measured time, not snapping to printed grid lines). Envelope
  glyph recognition is report-only by default
  (`BPS_ENVELOPE_MODE=report|draft|off`): sightings with zone/hour/
  position/nearby text/would-trigger appear in manifest, state and
  email body; checkbox ticks never read as envelopes. Hand-drawn
  square boxes in Top Priorities are detected alongside printed
  boxes, each reporting source and mark type (x/tick). Email
  addresses in OCR text are recognized report-only, two-line wraps
  joined, domain fuzzy-corrected (gmail.cam -> gmail.com). Email
  multipart/alternative parts carry the same structure (Markdown
  plain, nested-list HTML), no duplication.

- **Notes-section OCR in email body.** Ink under Top Priorities /
  right of the hourly schedule is OCR'd line by line and rendered as
  Markdown (text part) + HTML (alternative part) in the email body:
  bullet marks, numbered lists, underlined headings and indent
  outline levels recovered from stroke geometry; optional arrow
  markers (`BPS_NOTES_OCR_MARKERS`). `BPS_NOTES_OCR=work` (default,
  work-route email only), `on` (both routes) or `off`. Extract PDF
  attachment unchanged. Not yet tuned on real handwriting.
- **GUI checklist mismatch card.** Hidden unless `BPS_CHECKLIST=on`
  (or shown via its toggle); per-item Keep server / Use Google /
  Dismiss decisions against the existing mismatch API. Auto-merge is
  the norm; only ambiguous items appear.

- **Checklist wiring, staged (not live).** Poll integration reading
  Top Priorities + to-do PDF square checkboxes (ink-length tick test,
  rmocr MIT approach), OCR titles, adjustable fuzzy threshold
  (`BPS_CHECKLIST_FUZZY_THRESHOLD`, default 0.75), CalDAV/Google
  matched-points-of-truth sync, GUI mismatch view, WebDAV text
  mirror + done-log, Saturday clearing and carry-over scheduling.
  Default OFF (`BPS_CHECKLIST=off`). Annotation writes (carry-over,
  confirmation marks) remain gated off until the NeoReader merge
  test passes on a planner copy. Not yet verified on live services.


- **Work-email-only checkbox.** GUI Routes card checkbox
  "Work email only (don't deliver to Gmail inbox)", persisted as
  `BPS_EMAIL_WORK_ONLY=on|off` in `.env` (other lines preserved,
  applies next poll). When on, personal-route email is delivered
  only to `BPS_EMAIL_TO_WORK` -- no Gmail inbox delivery, no
  +folder plus-addressing, no IMAP folder copy; SMTP stays
  outgoing-only. Enabling without a work address is refused.

- **Bracket extrapolation 7:30 AM-10:00 PM, May/August shift.**
  Bracket endpoints may extrapolate past the printed hour labels
  at quarter-hour precision inside a bounded window (7:30 AM to
  10:00 PM on the 8 AM-8 PM months-on-side dailycal; the
  right-hand variant's gutter left of the labels is the bracket
  strip). Previously the nearest-row gate dropped 7:30 AM starts
  and 9:15-10:00 PM ends entirely. Tight extrapolated brackets
  work too, endpoints outside the window reject the bracket and
  consume its caps (no spurious minus), and a circled-X beside an
  extrapolated span routes it. Per-page geometry wins: May/August
  pages print the schedule 2.36 pt higher, and median-map
  fallback rows are aligned to the page's shift before filling
  obscured labels. Synthetic ink on measured geometry; real-ink
  verification on the right-hand variant pending.

- **Blank touched pages, provenance dedupe.** A touched/erased
  page with zero ink and no prior emitted entry creates no new
  entry (no extract, ICS, or email); revision/cancel handling
  applies only when a prior entry exists, and erasing ink that was
  merely adopted as baseline is a silent no-op. Ink added and
  deleted again before a poll nets back to the baseline signature
  and emits nothing (regression-tested on 2027-02-23). Email body
  no longer duplicates the first extract page's provenance line
  (route provenance + per-page provenance overlap).

- **Stroke-timestamp provenance, erasure conflict, touched-pages
  log.** Undated indexed notes (index entries and note pages) now
  prefer the ink annotation timestamp (`modDate`) over the sync
  date, labelled `source=stroke-timestamp` and still `undated`
  (a device may rewrite stamps on save, so it can be last-save
  time; today remains only as labelled `fallback-today` when no
  stamp exists). Erasing a circled-X is a revision: same UID,
  SEQUENCE+1, route moves; erasing ALL ink keeps the entry
  (full-ink rule) and now flags `conflict:
  all-ink-erased-entry-kept` in result/manifest/state/log instead
  of skipping silently. Poller log lists touched pages only.
  The months-on-side/dailycal PDF has no breadcrumb headers and
  maps without them (regression-tested against the example
  planner). Exchange ActiveSync assessed in README: not
  implemented, not a consent workaround.

- **Reflect/index dates, circled-X tolerance, calendar dedupe.**
  Reflect/notes sections without hyperlinks are date-bound by
  section position (the 437+i shape: contiguous section of exactly
  one page per day, assigned in day order) -- reflect ink is never
  dated today. Indexed notes: an entry with a written date beside
  it (read by OCR when OCR is enabled; OCR is off by default, so a
  handwritten date is not read until then) gets an all-day
  appointment on that date (`planner-note-<n>-<date>@...`) and its
  note page inherits that date; undated entries stay undated, with
  today only as flagged `fallback-today` provenance. Circled-X
  tolerance widened (open loops, two-stroke loops, small/segmented
  X arms, routing claimed before brackets): synthetic audit grid
  31/31 positives, 0/7 false positives -- a synthetic rate, not a
  real-ink accuracy claim. Google calendar upsert now looks up the
  bracket window on the target calendar before creating, adopting
  an existing copy (accepted email invite / manual copy) instead
  of duplicating the block. Graph is stated plainly as not
  configured (GUI routes + `graph-status`) when no token file is
  set; work copies then go by email/CalDAV only.

- **Route-split identity.** A day split across routes (personal
  schedule + work notes) no longer shares one UID+SEQUENCE across
  both copies: the work copy gets `planner-<date>-work@...` and
  `ics/<date>-work.ics` with its own kinds/extract/provenance, and
  email/Google/Graph each receive their route's copy. Single-route
  days keep the historical UID; a split appearing cancels the old
  legacy work UID. Provenance is true per page: a notes-only
  extract is provenanced to the notes page (manifest/state/email
  carry `page_provenance` for every extracted page, per route).
  An email re-send from the pending queue increments SEQUENCE (and
  records the bump in day state) so clients apply it instead of
  ignoring a duplicate revision.

- **Flood guard.** First registration and template swap now adopt
  the planner as baseline and suppress historical ink instead of
  emailing a catch-up of everything already written; backfill is
  explicit opt-in only (`BPS_ALLOW_BACKFILL=on`, `poll --backfill`,
  `process --backfill`). A per-poll cap (`BPS_MAX_DAYS_PER_POLL`,
  default 10 distinct days across all planners) aborts/deferrs
  over-cap planners before anything is sent, leaving baseline/ETag
  unadvanced (queued). The same date/UID/route delivers once per
  poll however many variants carry it; the pending-email queue
  collapses per date/route. README documents tag/UID cleanup.

- Hyperlink-graph page mapper is now primary, printed text
  fallback: More/Reflect/All-notes links define daily/reflect/
  notes/index pages, catalog anchors define year/quarter/month/
  week/index/note pages, indexed notes stay undated and nothing
  after the last day inherits its date. `map --toc` / `--summary`
  prints the meta table of contents. Verified against the blank
  dailycal example in `examples/planners/` (kudrykv/
  latex-yearly-planner, MIT): 365 days, sections/days reproduce
  `catalog/dailycal-2027-map.json`, Dec 31 daily 436 / reflect
  801 / More 1166 / index 1167. Catalog TOC + page renders in
  `catalog/PLANNER-TOC.md` and `catalog/examples/`.

- Heavily annotated planners no longer crash the poll with
  "cannot unpack non-iterable float object": annotation vertices
  are normalised across types (Ink nested strokes, polygon/square
  flat points, markup quadpoints, flat coordinate lists) in both
  page signatures and glyph detection. Numbered-notes pages
  (notes-index, Note N) are classified before dated header/link
  classification, so their breadcrumb/link text can never make
  them a dated notes page or duplicate Dec 31; duplicate dated
  pages are tolerated (first wins) instead of refusing the file.
  Classifier version bumped so ignored files retry.
- GUI: Pull + Poll now restarts the GUI service itself after a
  successful pull+install and the page reloads automatically;
  new **Restart GUI** button. No terminal needed to load new code.

- MOS planners no longer get ignored over one misclassified page
  ("notes page for 2027-12-31 appears twice"): MOS day detection
  accepts any single signal (Schedule, Top priorities, or the hour
  labels; headings pick up appended icon glyphs like "Scheduleg"),
  reflect detection accepts Goals/grateful/best-thing/daily-log,
  and a duplicated (date, kind) is resolved by section position -
  the earlier duplicate takes the kind that date is missing -
  instead of refusing the whole file. Multiple notes pages per
  day (`pages_per_day` > 1) are tolerated. Classifier version
  bumped so previously ignored files retry on the next poll.

- Duplicates are allowed and a date alone is not a unique
  identifier: distinct outputs in one run wanting the same
  extract/ICS filename (duplicate pages, duplicate brackets at
  the same start time, repeated ranges) get Windows-style
  ` (1)`, ` (2)` suffixes instead of overwriting each other, as
  do colliding attachment filenames within one email. A later
  revision of the same output keeps its original name.

- GUI Logs card gains a **Copy Last Error** button: copies the log
  lines from the last error/failure line (including the
  non-planner rejection) through the end to the clipboard, with a
  textarea fallback for plain-HTTP LAN pages where the Clipboard
  API is unavailable.

- Months-on-side (MOS) dailycal variants
  (`rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf`) are now
  detected as planners instead of being ignored as non-planner
  PDFs: MOS day/reflect/notes headings (day number / weekday /
  month, no breadcrumb, no printed year) are parsed, the year is
  inferred from the title/annual pages, headings are validated
  against the printed weekday, and kind comes from the body
  (Schedule + Top priorities / reflect sections / blank notes).
  MOS "Index Notes" and "Note N" headings are recognised too.

- Dotted variant filenames (e.g.
  `rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf`) in folder
  mode: WebDAV request URLs now percent-encode each path segment
  (dots/underscores unchanged), multi/folder polls log each planner
  registering its baseline / processing, ignored non-planner PDFs
  log and store the rejection reason (GUI planner list shows
  registered vs ignored + reason), and a stale ignored marker is
  cleared once the file processes successfully.

- LAN web GUI (`boox-planner-sync gui`, stdlib only, responsive):
  status, Pull+Poll (git pull, pip install -e ., poll --once) and
  Poll Now buttons, journal/state logs, pending queue, planner
  list, route info, and a WebDAV folder browser
  (planner folder + Extracts subtree: names/sizes/mtimes via
  PROPFIND, roots restricted to configured folders). Optional `BPS_GUI_TOKEN` auth
  (`BPS_GUI_HOST`/`BPS_GUI_PORT`, default 0.0.0.0:8766); secrets
  never returned. `deploy/install.sh` now also installs/enables
  `boox-planner-sync-gui.service`.

- Hardened hourly coordinates: exact hour-row map derived by
  sampling ALL day pages (median label geometry per printed time),
  cached in the planner profile (`hour_rows`) and used as fallback
  when a page's own labels are missing/obscured -- ink over the
  printed number still belongs to that row. Long brackets
  (>=1.2 row spacings) snap endpoints to the nearest quarter hour
  (cap-offset corrected, hour deadband); tight single-hour
  brackets keep row snapping.

- CalDAV tasks adapter (`BPS_CALDAV_URL/USER/PASSWORD/
  LIST`, `caldav-status`): work-route Top Priorities tasks as VTODO
  in one collection (MKCALENDAR-created if missing), same
  deterministic UID as Google/Graph tasks, checked = completed,
  route move back to personal deletes the VTODO, failures queue in
  `pending_caldav` and retry. Personal tasks stay Google Tasks.
  Outbox requires CalDAV only on days with work tasks.

- Per-bracket routing: a circled-X beside one bracket routes that
  bracket alone to work; an unmarked bracket on the same day stays
  personal (email attachments, Google, Graph all filter per
  bracket; work extract masks personal bracket rows). Small tight
  one-stroke brackets (~0.6 row spacing) are now detected. Planner
  filenames containing AMPM/ampm force 12-hour display in
  summaries/titles/records, never 24-hour.

- Fix: `poll` loads `./.env` (or `BPS_ENV_FILE`) as authoritative
  for `BPS_*`. Deleting a line from `.env` (e.g. `BPS_SMTP_WORK_*`
  to fall back to personal SMTP for work mail) now takes effect
  even when the parent shell still exports the old value from an
  earlier `source .env`; pending-delivery retries use the current
  file config instead of the stale environment.
- `graph-auth` CLI: Microsoft device-code OAuth (no secret/redirect;
  approve URL+code on any device) for delegated Mail.Send,
  Calendars.ReadWrite, Tasks.ReadWrite, Notes.Create, offline_access;
  writes graph_adapter token file; `graph-status` verifies targets.
  With BPS_GRAPH_TOKEN_FILE set, work-route email sends via Graph
  sendMail (ICS/PDF attachments, X- headers) instead of Exchange
  SMTP -- no SMTP AUTH/app password; failures queue/retry as before.

- Per-planner extracts organization: multi/folder mode uploads each
  planner under `Extracts/<planner-stem>/` (`extracts/`, `ics/`,
  `ocr/`, `manifest.json`; stem collisions get a stable path hash),
  so same-date outputs from different planners never overwrite.
  Deterministic UID/SEQUENCE and delivery/outbox semantics preserved
  (outbox entries keyed `<stem>:<date>`); single explicit planner
  keeps the flat layout and top-level state. Folder mode ignores the
  Extracts subtree and non-planner PDFs (remembered by etag).

- Multi-planner polling: `BPS_PLANNER_PATH` may list several
  comma-separated planner files (e.g. `2026.pdf,2027.pdf` during the
  year transition). Each is polled/diffed with its own
  baseline/profile/etag in scoped state; days/history/outbox stay
  shared so outputs merge by date/UID. Single path unchanged;
  adding a second planner inherits the existing baseline for the
  first. One planner failing does not block the others.
- Folder discovery: a `BPS_PLANNER_PATH` entry ending in `/`, or
  `BPS_PLANNER_DIR`, auto-discovers every PDF directly in that
  folder each poll (own baseline each); deleting a file stops
  polling it, delivered objects/baseline untouched.
- Per-planner route override `BPS_PLANNER_ROUTES`
  (`name:address` = circled-X recipient override;
  `name:all:address` = dedicated planner, schedule/notes/tasks
  work-routed without a glyph, reflect guardrail kept). Override
  recipient survives pending-delivery retries.

## 0.4.0

Google delivery, personal+work SMTP, negative/retroactive routing, circled-X tolerance. 297 tests.

- Circled-X detection tolerant of real drawing: slanted/tailed loop,
  loop clipped by the page edge, X overshooting or in one stroke,
  glyph overlapping the label/writing edge (empty loop there never
  routes). Fixes work glyphs beside a bracket routing personal.

- Separate work-route SMTP (`BPS_SMTP_WORK_HOST/PORT/USER/PASSWORD`,
  fallback personal SMTP): work mail can send Exchange->Exchange
  (`smtp.office365.com:587` STARTTLS) while personal stays Gmail.
  Email now attaches timed bracket/attach ICS files alongside the
  all-day ICS (as METHOD:REQUEST invites, route-filtered).

- Negative/retroactive routing: partial erasure reprocesses the day;
  adding/erasing the circled-X moves event+task copies between
  personal (Google) and work (Graph/email) with same UIDs, SEQUENCE
  bump, cancellation ICS + email METHOD:CANCEL to the old route.
  Routing glyph works per section (schedule, Top Priorities task,
  notes page, reflect page); reflect-to-work only via circled-X on
  the reflect page itself. Erasing all ink still never deletes.

- `google-auth` CLI: installed-app OAuth flow (PKCE, loopback or
  --manual phone paste) from Desktop client JSON, writes adapter
  token file; Calendar+Tasks scopes. README Cloud Console walkthrough.

- Outbox: WebDAV output folder clears delivered objects after
  successful email/calendar/tasks delivery; failures stay queued.
  Untied-note extracts stay on server.
- Mapping audit (MAPPING.md): every page/zone -> object/route;
  Microsoft Graph work adapter (calendar/To Do/OneNote, off unless
  token file), Google Keep adapter behind BPS_KEEP_ENABLED with
  Workspace-only warning; bracket events link session extract.
- Planner hot-swap: fingerprint change re-derives map/layout profile
  (week start, hours, zones) and emits only inked pages in new file.

- SMTP TLS fix + retry queue: port 465 implicit SSL, 587 STARTTLS with
  EHLO, clearer errors; failed email/Google deliveries queue in state
  and retry next poll including no-change polls.
- Google Calendar/Tasks adapter (off unless BPS_GOOGLE_TOKEN_FILE):
  separate named calendar (default ONYX Calendar), tagged deterministic
  upserts, Top Priorities tasks, `google-status` and tag-only
  `google-cleanup --dry-run/--yes`.
- Work/personal routing: empty circle=personal only, circle+X=work
  only, no circle=personal (BPS_GLYPH_ROUTES/BPS_DEFAULT_ROUTE),
  reflect to work only via glyph on reflect itself, Google
  personal-only, BPS_EMAIL_TO_WORK for the work route.
- Retention: history pruned after 3 days by default; extracts/ICS/OCR
  pruning opt-in (BPS_RETENTION_DAYS, dry-run preview), local + WebDAV.

- Provenance rule: every emitted object links to its page date
  (printed/link-target/date-range-cells); undated pages fall back to
  today, flagged `undated` in manifest/ICS/extract filename.

- Project tagging + test-folder routing: every email/ICS/task record
  carries `[boox-planner-sync]` + UID; `BPS_EMAIL_FOLDER` plus-addresses
  recipients for a Gmail label/Skip-Inbox filter and APPENDs a copy via
  IMAP when configured. `deploy/install.sh` defaults `BPS_OCR=off`.

- Multi-line bullet-journal items: a glyph drawn tall beside a
  two-line task/note spans both lines (glyph height = item extent),
  one merged record with `items`/`line_span`/`extent`.

- All page types/sections recognised (`sections.py`): cover, year,
  quarter, month, week, day, reflect, notes, notes-index, numbered
  notes - derived from printed headings/links, reference planner
  1,283/1,283 classified. Box/circle around date cells on an
  overview page emits a multi-day range ICS; reflect section ink
  (grateful-for/best-thing/daily-log) and notes-index title ink
  (linked to its Note N page) recorded in manifest/state; changed
  overview/index/note pages emit page extracts. DESIGN.md added.

- Page zones (`zones.py`): header/margin/schedule/top-priorities/
  mini-calendar on day pages, notes/reflect bodies, derived from
  printed headings/labels/checkboxes. Glyphs carry `zone` (+
  `item_index`); Top Priorities glyphs map to record-only tasks in
  manifest/state, hand check over a printed checkbox is the new
  `checked-task` glyph (`task-done`). Task text OCR later; OCR
  stays off.

## 0.3.0

Glyph/session waves on top of the 0.2.0 sprint: corner brackets
(including single-hour and one-stroke) bound timed sessions with
per-bracket extracts, envelope glyph to email drafts, minus
attach-intent, generic glyph framework, box-around glyph, OCR off
switch, and real-device glyph fixes (vertices recovered from BOOX
Stamp appearance streams, `glyph-dump` debug CLI). 190 tests.

- Real-device glyph fixes: stroke vertices recovered from BOOX Stamp
  appearance streams (one-stroke triangle no longer reads as square);
  one-stroke ``[`` brackets (wide rect, caps over the label) and
  segmented bracket spines recognized; new ``glyph-dump`` CLI prints
  every stroke rect with margin flag and claiming detector.

- OCR off switch: `BPS_OCR=off` (or `BPS_OCR_CMD=off`/`none`)
  disables all OCR calls and crop renders; glyphs, extracts and
  timed/session ICS still emit with generic block titles and no OCR
  txt. Roadmap note on a TrOCR daemon/batch mode to avoid reloading
  the model per row.

- Box-around glyph (rectangle around a whole row, record-only by
  default), Shape-Perfection single-closed-stroke tolerance for
  square/triangle/box, bracket caps extending over the time label.

- Generic glyph framework: detectors registry with claim priority,
  pipeline/session logic keyed on mapped action not glyph kind,
  GLYPHS.md explains adding new glyphs. Single-hour brackets
  (12-1 PM) recognized when caps present at both ends.

- Wave 2 glyphs: multiple brackets per day (identical spans dedupe,
  overlapping/nested recorded, caps assigned per bracket); bracket
  session grouping (notes/reflect touched in the same sync attach to
  a per-bracket session extract, uploaded with the day outputs);
  envelope glyph OCRs its hour block into an IMAP Drafts email draft
  (off unless configured, never auto-sent, future hour noted as
  scheduled-send); minus emits an attach-intent timed ICS stub for
  the existing meeting at that hour (no calendar lookup yet).

- Bracket title: writing inside a corner bracket is OCR'd
  best-effort; first line titles the timed block event, remaining
  lines go in the description, OCR failure keeps generic summary.

- Quality gates: GitHub Actions CI (Python 3.11/3.12), ruff lint and
  format, coverage gate, pre-commit hooks, CONTRIBUTING.md.
- Optional SMTP email delivery: ICS as a calendar request
  (METHOD:REQUEST, organizer/attendee) plus extract PDF attachment.
  Off unless configured; personal mailbox only, never a work mailbox.
- Always-on deployment: systemd user service and timer, install
  script, suspend and journal notes in deploy/.
- Robustness: config validation with clear errors, WebDAV retry with
  backoff on transient failures, optional JSON status logging.
- Glyphs: corner-bracket detection spanning hours emits a timed
  block appointment ICS; triangle detection in the margin, glyph-to-action config
  (plus = OCR/create, minus = attach to existing, triangle = flag
  follow-up), glyph actions recorded in the manifest, timed-ICS stub
  for hour blocks (not sent anywhere yet).
- Fix: extract link joining for query-style base URLs and ICS line
  folding within the 75-octet limit.

## 0.1.0

Verified end to end on real hardware: BOOX planner syncs via WebDAV,
poller detects changed pages, per-day flattened extract PDF and
all-day ICS land back on the WebDAV server, plus-gated local OCR
(TrOCR) writes per-day text and ICS description lines. Automatic
page-to-date map, semantic page diff, deterministic ICS UID with
SEQUENCE revisions, one-way erasure handling, 12-hour display.

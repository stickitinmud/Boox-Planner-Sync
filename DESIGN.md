# Design

Interact with a hyperlinked PDF planner; the interactions map to
calendar and email functions. Write in a meeting, close the file on
the device, and the sync produces calendar objects and extracts.

## Principles

- **Position = time. Glyph = action. Handwriting = content.**
- **Zone is meaning.** The same glyph means different things in
  different zones (margin vs Top Priorities vs calendar grid).
- **Date comes from the printed page**, never the sync date. A page's
  printed date / link targets are the single source of truth.
- **Retroactive revisions.** Partial erasure reprocesses; erasing all ink never deletes the entry.
- **Never guess.** Ambiguous page maps, glyphs, or calendar matches
  are refused or recorded, not acted on.
- **Reflect/journal never goes to work from a day-level glyph.** Circled-X on the reflect page itself is the explicit override.
- Generic per-user configuration; no personal data or secrets in code.
- **OCR is off until the basics work** (`BPS_OCR=off`). The extract
  PDF carries the actual handwriting; OCR later adds titles/task text
  (device-side OCR may beat a server model - to be tested).

## Page types (all recognised, none hardcoded)

Derived from printed headings, text, and hyperlink destinations;
validated and cached by template fingerprint, so planner
variants/years hot-swap. Reference planner: 1,283 pages, all
classified - cover 1, year 1, quarter 4, month 12, week 53,
day 365, reflect 365, notes 365, notes-index 3, note 114.

| Kind | Recognised by | Ink semantics |
|---|---|---|
| `cover` | year only | extract only |
| `year` | 12 month grids | box/circle dates = multi-day event |
| `quarter` | 3 month grids | box/circle dates = multi-day event |
| `month` | weekday columns + week rows | box/circle dates = multi-day event |
| `week` | `Week n` + `d, Weekday` cells | box/circle dates = multi-day event |
| `day` | printed date + Schedule, hours 8 AM-8 PM | margin glyphs = events; Top Priorities = tasks |
| `reflect` | linked from day page | sections below; personal unless circled-X on reflect itself |
| `notes` | linked from day page ("More") | attaches to day/session extract |
| `notes-index` | numbered rows 01-38, 39-76, 77-114 | title beside number N links to Note N |
| `note` | `Note N` heading | numbered note content |
| `other` | unrecognised | recorded as unmapped, never guessed |

Date cells on year/quarter/month/week pages hyperlink to their day
page, so a cell's date is read exactly from the link target's mapped
date - no grid arithmetic, no month-boundary guessing.

## Day page zones

Derived from printed headings/time labels/checkboxes, never hardcoded
coordinates. Annotation ink wins over printed lines/checkboxes.

- `header` - date/navigation strip.
- `margin` - glyph strip left of the time labels. Glyphs here are
  **events**: plus = OCR gate (when OCR on), minus = attach to
  existing meeting, corner bracket spanning hours = timed block /
  session boundary, envelope = email draft, triangle = flag,
  square / box-around = recorded, action unassigned.
- `schedule` - hourly writing area; position gives the hour.
- `top-priorities` - printed checkbox list. Ink here is **tasks**:
  each checkbox is a task slot, a hand check over the printed box =
  done, glyphs in the zone mark the task. Record-only for now
  (manifest/state, `text: null`); task-text OCR and a task backend
  come later. **Multi-line items (digital bullet journal):** a glyph
  drawn tall beside a two-line note spans both lines - glyph height
  defines the item extent, so it is one item (`items: [3, 4]`,
  `line_span: 2`, glyph `extent`), never two tasks. Same rule for
  daily-notes lines generally (`line_span()`).
- `mini-calendar` - printed month grid; no semantics yet.

Glyph logic keys off mapped **action**, never glyph kind
(`BPS_GLYPH_ACTIONS` remaps). See GLYPHS.md.

## Reflect sections

One reflect page per day, three printed sections, each a zone derived
from its heading: **Things I'm grateful for**, **The best thing that
happened today**, **Daily log**. Ink presence per section is recorded
in manifest/state. Whole page is personal: never OCR'd, never
work-routed (per-section policy is an open question).

## Notes and the notes index

- Per-day `notes` page: included in the day extract; notes/reflect
  touched in the same sync as a bracket attach to that bracket's
  session extract.
- `notes-index` pages list numbered notes (01-38, 39-76, 77-114 in
  the reference planner). Writing a title on the line beside number
  N titles the `Note N` page: the number's hyperlink gives the exact
  target page, so the record links index row <-> note page
  (`{note_number, index_page, note_page, has_title_ink, title: null}`).
  Title text arrives with OCR later.
- Changed index/note/overview pages emit a flattened extract under
  `extracts/pages/<kind>-<page>.pdf` and a manifest `pages` record.

## Weekly/monthly planning reminders

Ink on a weekly view is planning for that week (e.g. Monday
"test incoming invoice", Tuesday "test outgoing invoice",
Wednesday "test France adapter" in calendar week 13): OCR per
day cell, then one reminder email Monday 8:30 AM of that week
showing the week ahead with each item slotted to its day,
extract attached. Ink on a monthly view subdivides into
week-sized packages, one per calendar-week row touched (up to
4-6), each scheduling the same Monday 8:30 AM email; a month in
one email would not be remembered. Future weeks hold in state
(`planning_reminders`); the ordinary 2-minute poll is the
scheduler and sends when due (`BPS_TIMEZONE`, default
Europe/Berlin), no extra daemon. Current ongoing week with
Monday 8:30 passed sends on the next poll (documented choice).
A week already finished gets no reminder email at all -- jury
still out (Sean, 2026-12-25); the planner extract/calendar
record is probably enough, so past-week ink is extract/record
only, never scheduled and never immediate. Re-touching before
Monday revises the scheduled reminder (latest OCR/extract per
source page wins; weekly + monthly ink for the same week merge
into one reminder) instead of duplicating it. Baseline/flood
guard apply upstream: historical ink on registration/template
swap schedules nothing.

Geometry is measured from the page, never hardcoded: day-cell
dates come from hyperlink targets into the page map, header
words give weekly column/row starts, printed grid lines give
monthly boundaries. Measured on the blank dailycal 2027:
weekly is 3 columns x 3 rows (Mon-Wed / Thu-Sat / Sun + Notes
spanning columns 2-3), cells about 125x185 pt; monthly is
7 columns x 4-6 week rows, cells about 54x57 pt, Notes columns
below the grid. Boundaries are hard: each day cell is OCR'd
separately, never a full-width crop of a week/month page, and
no sentence is read across Mon-Fri cells; a computed cell wider
than 60% of the page is refused as a geometry bug. Monthly
writing space per day is much smaller, so handwriting there is
smaller and TrOCR (384x384 squash, single-line model) will read
it worse than weekly cells; per-cell crops are the mitigation
available without swapping engines. Synthetic/blank-planner
tests only; real-ink verification pending.

Absolutes softened: a sentence may span the entire week. A box
or circle drawn around a time period in weekly/monthly/quarterly
(and year) views schedules that period as an all-day multi-day
event (potentially multi-week/multi-month on coarser views),
DTEND exclusive; the enclosed sentence/grouping of words is the
event title (OCR of enclosed ink, outline excluded). Cell OCR is
the default; an enclosing stroke overrides the span, so covered
cells produce no per-cell fragments. The Monday 8:30 AM reminder
for the week the range starts in attaches the multi-day ICS.
Range identity is start/end (deterministic UID, SEQUENCE bumps
on revision); re-touch revises title/reminder, no duplicates.

## Future: envelope recipient (planned, Phase 1)

Planned only, not implemented. `@` identifies the recipient
candidate; the envelope glyph carries send intent. No
Gmail-contacts/address-book gate (superseding Copilot PR #4's
contacts lookup and send-on-resolve). Phase 1 is Drafts-only
and never sends; candidate goes in `To:` as read for review.
See ROADMAP "Envelope recipient, Phase 1" and GLYPHS.md.

## Multi-day events

A box or circle stroke enclosing two or more date cells on a
year/quarter/month/week page is a multi-day all-day event, e.g.
circling Sep 12-18 on the year view or boxing Jan 10-16 (vacation)
on the month view. Output `ics/range-<start>_<end>.ics`, deterministic
UID `planner-range-<start>-<end>@boox-planner-sync`, SEQUENCE bumps on
revision, DTEND exclusive (day after end). Enclosed dates are
recorded; non-contiguous enclosures are flagged `contiguous: false`
rather than silently merged. A stroke enclosing most of a page is a
scribble, not a range.

## Outputs

Per touched day: flattened extract PDF, all-day ICS, timed bracket
ICS + session extracts, task/reflect-section records. Per touched
overview/index/note page: page extract, range ICS, index records.
WebDAV ETag polling; state advances only after successful processing
and upload. Optional SMTP email of ICS+extract (personal mailbox),
optional IMAP envelope drafts (never auto-sent), systemd timer.

## Open questions

- Title for a multi-day range: handwriting beside the box (OCR
  later), or a linked notes-index entry?
- Task backend, task identity/dedupe across days, migration of
  unchecked tasks, checked-task lifecycle.
- Triangle/square/box-around final meanings; bullet-journal
  vocabulary (circle, X, hash, underline emphasis).
- Reflect OCR policy.
- Minus attach: real calendar lookup (Outlook/Graph consent?) vs
  emailed ICS.
- Week-page day cells: glyphs inside a day cell = that day's event?
- Mini-calendar on day pages: same multi-day gesture?
- Planner file growth over a year vs device auto-upload limits.
- Always-on poller host and suspend behaviour.

## Provenance rule

Every emitted object (extract, ICS, task/reflect/index/range record,
email, draft) carries `provenance: {date, source, undated, page, kind}`.
Date comes from the page: printed date (day), hyperlink target
(notes/reflect), or enclosed date cells (overview ranges). Pages that
cannot be tied to a date (cover, notes index, numbered note,
unrecognised) fall back to today's date with `undated: true`,
`source: fallback-today`, and extract name
`extracts/undated/YYYY-MM-DD-<kind>-<page>-undated.pdf` -- never
silently dated by sync date.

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

## Future: address-directed email from day Notes

This is a planned capability, not implemented behavior. On a
day-specific Notes page, a handwritten `@` signals an email-address
candidate. OCR may read the candidate, but the system must resolve it
against known contacts in the user's configured Gmail account before
sending; it must not require an `Email:` prefix or guess when the text
is unreadable, unknown, or ambiguous. Unresolved candidates should be
presented for user correction, not delivered.

When resolved, send only that printed day's relevant extract PDF and
ICS objects (the all-day event and applicable timed events). Keep the
delivery isolated from other days and unrelated planner content.
Gmail contact/address-book data is private runtime data: do not copy
it into the repository, persist a contacts dump, or expose addresses
or credentials in logs. Design the least-privilege Gmail lookup and
user-confirmation boundary before implementation.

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

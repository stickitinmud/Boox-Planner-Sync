# Glyph framework

Position = time. Glyph = action. Handwriting = content.

A glyph is just an identifier drawn in the margin strip left of the
time labels. The bracket is an **opening bracket `[`** drawn left of
the schedule, caps pointing right toward the writing - not a closing
bracket. It is one glyph among several; pipeline, session grouping
and calendar output key off its `block-time` action, not its shape.
Logic keys off the **action** a glyph is mapped to, never its kind:

| Action | Meaning | Output |
|---|---|---|
| `ocr-create` | OCR that hour's block | per-day OCR txt + ICS description |
| `block-time` | block start-end hours (glyph must carry an end row) | timed ICS appointment + session extract |
| `attach-existing` | attach ink to existing meeting at that hour | attach-intent timed ICS stub; **planned:** actual calendar lookup of that meeting (not implemented) |
| `email-draft` | OCR block into an email draft | IMAP APPEND to Drafts, never sent |
| `flag-followup` | flag for follow-up | manifest/state record only; no delivery (**planned**) |
| `task-done` | Top Priorities item checked | task record `checked: true`; delivered via Google/CalDAV Tasks when configured |
| `none` | ignore | record only |

Default mapping: plus=`ocr-create`, minus=`attach-existing`,
triangle=`flag-followup`, square=`none`, bracket=`block-time`,
envelope=`email-draft`, box-around=`none` (rectangle around a
whole row; record-only until remapped), checked-task=`task-done`.

**TODO - currently do nothing useful:** square (`none`, recognised
only), triangle (`flag-followup`, record-only, no delivery), and
envelope (`email-draft` only if IMAP is configured; otherwise
record-only). Their real actions are undecided/planned, not
implemented behaviour to rely on. Remap any of them with
`BPS_GLYPH_ACTIONS=kind=action,...` - e.g. `square=attach-existing`
makes a square behave exactly like a minus.

## Plus in Top Priorities: placement is semantic

- Plus drawn **on the printed checkbox** (in the checkbox
  column) = force-add this task even if an identical title
  already exists open -- a deliberate duplicate. It is not a
  done mark and not part of the title.
- Plus **beside** the box is title text: `+123` is delivered
  as `+123`. A tall standalone lowercase t beside the box is
  delivered as `t 123`; the t of a word ("task") is not split
  off. The beside glyph is excluded from the OCR crop and
  re-attached canonically, so OCR cannot swap plus and t.
- Without the on-box plus, duplicate titles are suppressed
  across dates, whitespace-insensitively: plain `123` written
  on a later day does not submit when `123` or `1 2 3` already
  exists open in state or Google Tasks. `+123` and `t 123` are
  distinct titles from plain `123`.

Real-ink verification pending (synthetic geometry tests only).

## OCR exclude marker

Indexed/general notes pages (and the notes index itself) are not
glyph-gated: all touched indexed pages in one poll produce ONE
aggregate email (full-page OCR + extract PDFs, undated flagged,
no ICS unless a
dated index entry exists), never merged into a day email, and
produced by a separate async processor job so long OCR does not
block the day job. The
OCR+X exclusion below applies to those pages too. Synthetic
tests only; real-ink verification pending (2026-12-25).

Writing `OCR` at the top-left of the day page's notes section and
drawing a big X over the letters excludes that notes block from
OCR: no notes OCR section in the email, engine never invoked for
it. Detection is geometry (two long crossing diagonals, or one
self-crossing stroke, in the notes top-left corner, over other
ink) -- the crossed-out letters are not OCR'd to decide. Letters
without the X, a plain X with nothing under it, or an X elsewhere
in the notes do not exclude. Top Priorities / bracket OCR are not
affected; this marker is notes-block only.

OCR crops are ink-only and per row/line: annotation strokes are
re-drawn on white, printed planner furniture (labels, ruled
lines, checkbox outlines) never reaches the engine, checklist
rows crop tight to the writing right of the checkbox, and a row
with no writing invokes no OCR at all.

## Transcription tags

Every registered glyph **except the bracket** is transcribed into
the delivered text as an icon tag with its zone position, e.g.
`✉ envelope [zone=margin, 1:00 PM]`, `⊗ circle-x [zone=schedule,
9:30 AM]`, `☑ checked-task [zone=top-priorities, item 2]`. Icons:
plus `+`, minus `−`, triangle `△`, square `□`, envelope `✉`,
box-around `▭`, checked-task `☑`, circle `○`, circle-x `⊗`, resend
`↩`. The bracket gets no tag: its time slot is already baked into
the timed ICS it creates.

Tags appear in the email recognition report, in the all-day ICS
DESCRIPTION (`Glyphs:` section), in a timed block's ICS for glyphs
drawn inside that bracket span, in the attach ICS for its hour, and
in the per-day OCR txt (`Glyphs:` section, written even when OCR is
off or finds no text). Zone is where the ink sits (margin /
schedule / top-priorities), plus the hour row or item -- never raw
coordinates. Tags are route-filtered: a glyph inside a
personal-routed bracket never appears in the work copy, and vice
versa. Detection scope is unchanged: glyphs are still only
recognised in the margin strip, schedule edge (circle-x,
box-around) and Top Priorities; an envelope drawn in the notes
section is not detected yet (planned, see envelope Phase 1).

## Envelope recipient, Phase 1 (planned only)

**TODO / planned - not implemented.** Today envelope maps to
`email-draft` only if IMAP is configured, otherwise it is
record-only, and no recipient is read from handwriting. Phase 1
design: `@` identifies the recipient candidate (handwritten
`@name`/`@address`, OCR'd when OCR is on; record-only by
itself), and the envelope glyph carries the send intent ("email
this block"). No Gmail-contacts or address-book gate and no
known-contact requirement - candidate goes in the draft `To:` as
read for user review. Phase 1 records intent but never sends:
Drafts-only, no auto-send, no scheduled send. This supersedes
Copilot PR #4's contacts-gate/send-on-resolve. See ROADMAP
"Envelope recipient, Phase 1".

## Detectors registry

`glyphs.DETECTORS` maps kind -> `GlyphDetector(kind, default_action,
priority, description)`. Detectors claim margin strokes in priority
order (lower first) so composite glyphs (bracket, envelope,
triangle) win over the simple strokes they contain. A detector
returns `Glyph(kind, row, rects, end_row=None)`; set `end_row` for
span glyphs that can carry `block-time`.

## Adding a new glyph

1. Write a detector: margin stroke rects + hour rows in, glyphs out.
   Pure geometry, unit-testable with rect coordinates from a real
   page. Reject near-misses (the strokes of other glyphs) in tests.
2. Register it: `register_detector(GlyphDetector("star",
   "flag-followup", 35, "five-point star"))` and add the kind to
   `GLYPH_KINDS` (or accept it via config parsing).
3. Claim strokes before simpler detectors that would misread its
   parts; give it a priority between composite and simple glyphs.
4. Pick an existing action and it works end to end with no pipeline
   changes. A genuinely new action means one new branch in
   `pipeline.process()` keyed on the action string, plus docs here.
5. Tests: detection at the right row, false positives from every
   existing glyph, and one pipeline test for the action output.

Session grouping is action-based too: any `block-time` glyph bounds
a session, and notes/reflect pages touched in the same sync attach
to its session extract, whatever shape the glyph was.

## Bracket endpoints past the printed labels

Long brackets snap endpoints to the quarter hour. Endpoints may
extrapolate past the printed hour labels inside a bounded window -
7:30 AM to 10:00 PM on the months-on-side dailycal (printed
8:00 AM-8:00 PM; the right-hand variant leaves a gutter left of the
labels for the `[`). Tight extrapolated brackets (7:30-8:30 AM,
9:00-10:00 PM) work too; endpoints outside the window reject the
bracket and consume its caps, so no spurious minus leaks out. A
circled-X beside an extrapolated span (e.g. 9:30 PM) routes it.
Per-page label geometry is authoritative: May/August dailycal
pages print the schedule 2.36 pt higher, and median-map fallback
rows are aligned to the page's own shift before filling gaps.
Verified on measured page geometry with synthetic ink; real-ink
verification on the right-hand variant is still pending.

## Shape Perfection tolerance

BOOX Smart Scribe Shape Perfection may turn a hand-drawn square,
triangle, or box into one clean closed stroke. Detectors accept
that: with stroke vertices, corner/hull geometry distinguishes
square vs triangle vs box-around; frame-drawn shapes (separate
side strokes) also work. Rect-only perfected ink (Stamp, no
vertices) cannot distinguish a triangle from a square, so it
reads as square - a documented limit, not a guess.

## Zones

Zone is meaning. `zones.derive_zones(page, page_kind)` derives
`header` / `margin` / `schedule` / `top-priorities` /
`mini-calendar` on day pages and `notes` / `reflect` bodies on the
linked pages, from printed headings, time labels and checkbox
glyphs -- no hardcoded coordinates. Every `Glyph` carries `zone`
(and `item_index` in Top Priorities); glyph records include both.

Top Priorities glyphs map to tasks: a hand check over a printed
checkbox is `checked-task`; triangle/square in the zone mark that
item. Plus/minus are not read in the task writing area (letters
contain both). Each touched slot becomes a task record in
manifest/state (`item`, `checked`, `glyphs`, `has_ink`,
`text: null`), delivered to Google Tasks / CalDAV tasks when those
adapters are configured. Task text OCR is **planned, not
implemented** - titles stay generic while OCR is off.
Annotation ink takes priority over printed lines/checkboxes: the
printed box is the task anchor, never a competing glyph.

## Multi-line items

A glyph drawn tall beside a multi-line note/task spans every line
whose centre falls inside its vertical extent: one bullet-journal
item covering both lines (`item`..`item_end`, `line_span`), with the
glyph extent recorded. Covered lines never emit a second item.


## Routing glyphs

Empty circle (personal only), circle+X (work only, X may exceed
the circle), no circle (personal); see README routing. Detection is
tolerant of real drawing: slanted loop with a tail, loop clipped by
the page edge, X overshooting the loop or drawn in one stroke, and
a circled-X overlapping the label/writing edge (circle-x only there;
an empty loop in writing is a letter, never routing), open loops
(pen lifted before closing), two-stroke loops, and small or
segmented X arms. Measured on a synthetic audit grid (sizes,
rotations, open-loop gaps, arm lengths/offsets, curved/segmented
arms): 31/31 detected, 0/7 false positives on plus/square-slash/
triangle/empty-loop/one-diagonal/writing/bracket negatives. That
is a synthetic rate, not a real-ink accuracy claim; real-device
verification is still the honest test. Per section:
schedule margin routes the event, Top Priorities beside a task
routes that task, notes page routes the notes section, reflect page
routes reflect. Reflect never routes to work from a day-level glyph;
circle+X on the reflect page itself is the explicit override.
Adding/erasing the glyph later moves copies between routes (same
UIDs, old route cancelled/deleted); erasing all ink never deletes.

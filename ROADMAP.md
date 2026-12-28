# Roadmap

Design principle: **position = time, glyph = action, handwriting =
content.** The hour row a note sits in says when it belongs, a small
symbol drawn in the margin strip left of the time numbers says what
to do with it, and the handwriting itself is the payload. Glyphs are
recognised from stroke geometry (a plus is one narrow-tall stroke
crossing one wide-short stroke), not by guessing at shapes, and the
symbol-to-action mapping lives in config so users can define their
own vocabulary. Anything ambiguous falls back to a safe default
instead of guessing, and reflect/journal pages never go to a work
mailbox.

## Done and verified end to end

**Catalog-first principle:** the hyperlink-graph page catalog
(meta table of contents) is the foundation everything else stands
on. No new glyph or OCR work until the mapper is solid and a
dailycal change is verified end to end in email. Glyph/OCR
features built on a wrong page map only produce confidently
wrong calendar entries; mapper correctness and the dailycal
email path come first.

- WebDAV ETag poller with stability wait and locking: it notices the
  planner changed on the server, waits until the upload settles,
  processes, uploads outputs, and only then records the new ETag, so
  failures retry cleanly and re-runs are idempotent.
- Automatic page-to-date map derived from each planner file itself
  (printed headers plus hyperlink targets), so planner variants and
  years can be hot-swapped; ambiguous mappings are refused, not
  guessed.
- Semantic page diff using annotation geometry plus a low-resolution
  render hash, because the BOOX may rewrite the whole PDF on exit
  and byte comparison would report every page as changed.
- Per-day flattened extract PDFs uploaded back to the WebDAV server,
  grouped by the date printed on the page, never the sync date.
- All-day ICS events with a deterministic UID and incrementing
  SEQUENCE, so revisions update the same calendar event instead of
  duplicating it. Sync is one-way: erasing ink never deletes or
  shrinks a calendar entry.
- Plus-gated OCR: a plus in the margin beside an hour block sends
  exactly that block to OCR (local TrOCR handwriting model, or
  tesseract as a fallback) and writes a per-day text file, with the
  OCR lines also in the ICS description. No plus, no OCR - the rest
  of the page stays handwriting-only.
- Public repo, MIT licensed, with an AI-SETUP.md walkthrough prompt
  so a new user can hand setup to an AI assistant.
- Email delivery of the ICS plus extract PDF (SMTP, off unless
  BPS_SMTP_HOST + BPS_EMAIL_TO are set): a METHOD:REQUEST invitation
  with the same UID/SEQUENCE as the uploaded ICS, OCR lines and the
  extract link in the body, sent after the upload succeeds.
  Best-effort -- an SMTP failure is logged and never fails the poll
  or blocks the baseline advancing. Personal/reflect material stays
  out of any work mailbox (personal address only). Implemented and
  unit-tested with a fake SMTP server; not yet verified end to end
  against a real mailbox/calendar client.

## OCR speed

- TrOCR daemon/cache: `scripts/trocr_ocr.py` currently loads the
  model on every invocation (once per OCR'd row), which dominates
  poll time. A small long-lived daemon (or a batch mode OCR'ing all
  rows of a poll in one process) would load the model once and
  answer over a socket/stdin. Until then, `BPS_OCR=off` skips OCR
  entirely when titles are not needed.

## Web GUI remote access (direction, not built)

- GUI is LAN-only today (plain HTTP, `BPS_GUI_TOKEN` auth, never
  port-forward). If it needs to work away from home, reach it over
  a VPN -- Tailscale/WireGuard joining phone and host, same URL at
  the host's VPN address. No public TLS front end planned.

## Next: make it automatic

- Always-on service (systemd unit/timer) on a machine that stays
  awake, so polling happens without anyone running it by hand.
- Clickable extract link in the ICS description
  (BPS_EXTRACT_BASE_URL), so the event points at the PDF.

## Margin glyphs: from OCR gate to calendar actions

- Minus beside an hour: attach that session's ink to the existing
  meeting at that time instead of creating anything new.
- Plus beside an hour with no meeting: create a calendar entry for
  that time period, titled from the OCR'd handwriting.
- Ink vertical position gives the time window without OCR; OCR of
  the block then fuzzy-matches against existing Outlook appointments
  in that window to confirm which meeting it belongs to. Ambiguous
  matches fall back to the all-day event, never a guess.
- Reading/writing Outlook properly means Microsoft Graph, which may
  need tenant admin consent; emailed ICS is the no-consent fallback.

## Bullet-journal vocabulary

- More margin symbols - square, triangle, circle, X, small circle,
  small square, hash - each mapped in config to an action: task,
  done, migrated, note, event, and so on, following the bullet
  journal idea that a tiny mark in the margin carries the meaning.
- Underline emphasis: a long horizontal stroke below part of a word
  is detectable from geometry and could mark that span as emphasised
  in the OCR text.

## Envelope glyph: handwriting to email

**Status: planned / TODO - not implemented as described here.**
The existing envelope detector maps to `email-draft` only when IMAP
is configured and otherwise does nothing useful; the recipient
design below is Phase 1 specification only, not working behaviour.

- Draw a small envelope (rectangle with a triangle descending from
  the top edge) in the margin and the handwritten block beside it is
  OCR'd into an email.
- First version saves to Drafts only (IMAP APPEND works for Gmail
  and Outlook without tenant consent); the recipient is filled in
  during review, because OCR errors in an email body are costly.
- An envelope beside a future hour means scheduled send at that
  time; the interval in between is the window to review and fix the
  OCR. No auto-send without review.

### Envelope recipient, Phase 1 (planned only)

This supersedes the Copilot PR #4 design in part: its
Gmail-contacts lookup gate and send-on-resolve are **not**
adopted. Two pieces are kept, with distinct roles:

- `@` = recipient candidate identifier. A handwritten `@`
  before a name/address marks that text as the recipient
  candidate; OCR (only when enabled) reads it and records it
  with provenance (planner date, page, zone, OCR text). `@`
  alone does nothing - it identifies, it does not act.
- Envelope = send intent. The envelope glyph beside the block
  is the action signal: "this is meant to be emailed." Without
  an envelope, an `@` candidate is record-only; without an `@`
  candidate, an envelope draft leaves `To:` blank for review.
- No contacts gate: Phase 1 does not look the candidate up in
  Gmail contacts or any address book, and does not require a
  known-contact match. The candidate goes in the draft `To:` as
  read, or blank when OCR is off/unreadable, for the user to
  check and correct. No recipient is inferred from calendar
  attendees, routing glyphs, or prior mail.
- Phase 1 records send intent but never sends: output is a
  Drafts-only IMAP APPEND for review. No auto-send and no
  scheduled send in Phase 1; actual sending is a separate,
  later phase.
- Personal/work routing still applies to where the draft is
  created; a handwritten recipient never overrides route masking,
  and reflect/journal ink is never addressed or drafted to a work
  mailbox.
- New delivery must respect the flood guard/baseline and the
  per-poll cap, and re-syncing the same envelope must update the
  same draft identity instead of creating duplicates.
- Open questions before implementation: `@` candidate placement
  relative to the envelope/block, OCR confidence handling, and
  draft-update identity on IMAP servers that cannot replace a
  draft in place.

## Commercialization (maybe)

- If this works well enough, approach the company for permission
  before selling anything; keep the code generic per-user config
  with no secrets in the repo either way.
- A colleague-friendly variant could store extracts in
  SharePoint/OneDrive and deliver emailed ICS, avoiding third-party
  app approval in a work tenant.

## Checklist to-do list + weekly carry-over (added 2026-12-24)

- Core square-checkbox classification, OCR task-record plumbing,
  running-list state, text-mirror rendering, adapter payloads,
  `checklist-status`, and dry-run/guarded `carryover` CLI support are
  implemented in code, but not yet verified end to end.
- Square checkbox glyphs (not corner brackets): empty square = open,
  X/tick ink inside the square = done. Detection from stroke geometry
  inside the box region between syncs.
- Running task list kept outside the daily planner: CalDAV (Nextcloud
  Tasks) as source of truth, synced to Google Tasks after each update
  (Google Tasks has no CalDAV; own API), plain-text mirror on Nextcloud
  for forwarding to work email. Work/personal routing does not apply.
- Weekly carry-over: Saturday night, scan the week's top-priorities /
  checklist items, collect still-open ones. Render into Sunday's planner
  page as a server-side text annotation (FreeText/Stamp) with square
  boxes - NOT embedded PDF text, which NeoReader merge would overwrite.
  Deterministic annotation ID per week to prevent duplicate injection.
  Merge behaviour must be tested on a planner copy first.
- `examples/todo-list.pdf` (generated by `scripts/make_todo_pdf.py`):
  52-page running checkbox list in the planner's style/page size,
  week header, priority and done-date columns. TODO: pipeline reading
  of checkbox state is not implemented yet.

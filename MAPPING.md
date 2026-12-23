# Mapping audit: planner boxes/pages -> delivered objects

Routing first (top-level deciding glyph): **empty circle = personal
only, circled X = work only, no circle = personal.**
`BPS_GLYPH_ROUTES` / `BPS_DEFAULT_ROUTE` configure. The glyph works
per section: schedule margin (event), Top Priorities beside a task
(that task), notes page (notes section), reflect page (reflect
section). Reflect never routes to work from a day-level glyph;
circled-X on the reflect page itself is the explicit override and
puts reflect in the work extract PDF.

Retroactive/bidirectional: adding the glyph later deletes personal
copies and creates work copies; erasing it cancels/deletes work
copies and creates personal copies (same UIDs, SEQUENCE bump, email
METHOD:CANCEL to the old route, no extract attached to the cancel).
Partial erasure reprocesses; erasing all ink never deletes the entry.

The WebDAV output folder (`BPS_OUTPUT_PATH`) is an **outbox**, not an
archive: objects upload there, delivery adapters consume them, and
after successful delivery the delivered objects are cleared
(`BPS_OUTBOX_CLEAR`, default on). Failed deliveries stay in the
outbox and in the pending queue, retried next poll. Untied-note
extracts are the exception: they stay on the server (see Notes).

| Planner source | Object | Personal route | Work route |
|---|---|---|---|
| Day page ink | all-day event + day extract (day+notes+reflect) | Google Calendar (named calendar) + personal email ICS/PDF | work email with work-section extract PDF; Graph calendar |
| Bracketed hours | timed event, session extract (day + touched notes/reflect) linked in event description (`Extract:` + `ATTACH:` when base URL set) | Google Calendar + email | work email + Graph calendar |
| Minus at hour | attach-intent timed ICS | Google/email as placeholder | Graph/email placeholder; real meeting lookup still open |
| Plus at hour | OCR gate (OCR off currently) | OCR lines in event/email when on | same, work-safe kinds only |
| Envelope | email draft (IMAP APPEND, never auto-send) | personal Drafts | not work-routed |
| Top Priorities checkbox row | task, checked = completed | Google Tasks | Microsoft To Do via Graph (`Tasks.ReadWrite` delegated), or a CalDAV task list (VTODO) (`BPS_CALDAV_*`, no tenant consent needed) |
| Reflect sections | section records in day extract | personal by default | only with circled-X on reflect page itself (explicit override) |
| Year/quarter/month/week box/circle over dates | multi-day all-day range event (vacation block), extract linked | Google Calendar | Graph calendar when circled-X route applies to page |
| Notes page (day-linked) | part of day/session extract; glyph on notes page routes this section | with day event | with work extract when notes section is work-routed |
| Notes-index title row | index record linking title ink to Note N page | record + extract stays on server | record; OneNote when work-routed |
| Untied numbered note page | separate note object, extract stays on server | Google Keep only if Workspace (see below); otherwise server + record | OneNote page via Graph (`Notes.Create` delegated) |
| Cover/other/undated | flagged undated extract + provenance | record | never guessed to work |

## Notes backends (researched 2026-12-23)

- **Google Keep API**: Workspace enterprise only, service account with
  domain-wide delegation, **not available to personal Gmail accounts**;
  notes can be created/deleted, not edited. Adapter exists behind
  `BPS_KEEP_ENABLED=1` for Workspace users; for a personal account it
  will fail and the note stays on the server, which is the fallback.
- **OneNote via Microsoft Graph**: delegated `Notes.Create` (user can
  consent; tenant policy may still block), `POST
  /me/onenote/sections/{id}/pages`. This is the work-route notes
  backend in `graph_adapter.py`.
- **Microsoft To Do via Graph**: delegated `Tasks.ReadWrite`; task
  creation is delegated-only (no app-only), so a refresh-token file
  is required, same pattern as the Google token file.
- Server copy: untied-note extracts are `keep_server` in the outbox
  ledger and are never auto-cleared.

## Planner hot-swap

Template fingerprint (page texts + links + page count) identifies the
planner variant. On fingerprint change with an existing baseline
(e.g. Sunday-start test file deleted, Monday-start variant loaded):
page map and layout profile (week start, hour range, zones, page
size) are re-derived from the new file - nothing hardcoded - and only
pages already carrying ink in the new file emit (catch-up), so a
clean swap emits nothing and pre-marked pages are not missed. Old
baseline signatures are never diffed against the new template.

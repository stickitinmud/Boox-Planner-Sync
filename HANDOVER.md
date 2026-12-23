# Handover: boox-planner-sync

Paste this whole file as the first message to a fresh AI assistant
(local model, Open WebUI, or otherwise), then state the task.
Do not re-derive what is established here. Read README.md, GLYPHS.md,
DESIGN.md, ROADMAP.md, CHANGELOG.md in the repo for detail; this file
is the operating brief, those are the reference. For local-model
setup see OPEN-WEBUI-QWEN.md.

## What this is

Public MIT repo `stickitinmud/Boox-Planner-Sync`, Python >=3.11,
PyMuPDF. Owner writes in a hyperlinked PDF planner (kudrykv/
latex-yearly-planner variants) on a BOOX Note 5, exits the file, BOOX
syncs it to a WebDAV folder. A poller on an always-on Linux box
(systemd user timer, every 2 min) notices the ETag change, diffs pages
semantically, groups changed pages by the date printed on the page,
and emits per touched day: flattened extract PDF, all-day ICS
(deterministic UID, SEQUENCE increments), timed ICS for bracketed
hour blocks, tasks from Top Priorities, and - only when configured -
delivery by email (ICS+PDF attached), Google Calendar/Tasks, CalDAV
tasks. Failed deliveries queue in an outbox, retry next poll.
Web GUI (stdlib http.server, LAN only, port 8766): status, Pull+Poll
button (git pull, pip install -e ., poll --once), Poll Now, logs,
Copy Last Error, pending queue, planner list, WebDAV folder browser.
Remote access direction is Tailscale/WireGuard, never port-forward.

## Architecture (src/boox_planner_sync/)

- `pagemap.py` - derives page->(date,kind) from the file itself.
  Breadcrumb and months-on-side (MOS, incl. dailycal) layouts.
  `PAGEMAP_VERSION` versions the ignored-nonplanner marker: bump it
  when classification improves so previously ignored files retry.
- `diff.py` - semantic diff: annotation geometry/ink vertices +
  low-res grayscale render hash. Byte hashes useless, BOOX rewrites.
- `glyphs.py`, `zones.py`, `sections.py` - margin glyphs, page zones
  (header/margin/schedule/top-priorities/mini-calendar/notes/reflect),
  reflect sections, notes index linking.
- `extract.py` - flattened grayscale extract PDFs; duplicate output
  names get Windows-style ` (1)`, ` (2)` suffixes.
- `ics.py`, `pipeline.py`, `state.py`, `outbox.py`, `routing.py`,
  `provenance.py`, `retention.py` - events, orchestration, baseline
  state, delivery queue, work/personal routing, tagging, retention.
- `webdav.py` - ETag poller, stability wait, folder/multi-planner
  mode, per-planner `Extracts/<stem>/` outputs.
- Adapters: `email_delivery.py` (SMTP), `google_adapter.py` +
  `google_auth.py`, `caldav_adapter.py`, `graph_adapter.py` +
  `graph_auth.py` (Microsoft Graph, UNTESTED against a real tenant,
  consent may block it), `envelope.py` (IMAP draft, off by default).
- `gui.py`, `cli.py`, `envfile.py`, `ocr.py` (plus-gated, TrOCR base
  chosen over large/tesseract; currently OFF by owner choice,
  functionality first).

## Hard rules (owner-set, do not violate)

1. Hot-swappable planners: no hardcoded page numbers. Map derived
   per file; duplicated (date,kind) tolerated, resolved by section
   position, never reject the whole planner for a duplicate.
2. Date = printed page date, never sync date. Undated fallback =
   today, explicitly flagged. Every emitted object tagged
   `[boox-planner-sync]` + UID + page-date provenance.
3. One-way: erasing ink never deletes an entry. Retroactive
   circled-X add/remove moves copies between routes, both ways.
4. Routing: circled-X = work, empty circle = explicit personal,
   no circle = personal. Reflect/journal goes work ONLY if
   circled-X is on the reflect page itself. Per-bracket routing:
   unmarked bracket on a mixed day defaults personal; work extract
   masks personal bracket rows.
5. Bracket glyph is an OPENING bracket `[` drawn left of the
   schedule, caps pointing right. It is a timed appointment/session;
   writing inside titles it when OCR is on, generic title when off.
6. Filename containing `ampm` = 12-hour display everywhere for that
   planner, never 24-hour. Filenames/UIDs keep HHMM identity.
7. Duplicates allowed: distinct outputs colliding get ` (1)`,
   ` (2)`. A later revision of the same day overwrites its own
   output, it does not mint new suffixes forever.
8. Extracts live on the WebDAV server, never Google Drive. No Drive
   attachment corpses. PDF attaches to email with the ICS invite.
9. Secrets never in chat, code, repo, or logs. Config via env only.
   No personal identifiers, server hostnames, or employer/customer
   names in tracked files or commit metadata - placeholders/generic
   WebDAV wording only. Grep before every push.
10. README/GLYPHS are job-application facing. NEVER claim an
    unimplemented or non-working feature works. Mark TODO/planned/
    untested clearly. Square, triangle, envelope currently do
    nothing useful (envelope only with IMAP configured); minus is
    an ICS stub, no meeting lookup; task-text OCR, scheduled-send
    drafts, Outlook matching, bullet-journal layer are planned.
11. Do not route calendar contents or glyph coordinates through
    Git/public/shared channels.

## Verified facts (do not re-test from scratch)

- Real 2027 breadcrumb planner: 1,283 pages, day 72-436, reflect
  from 437, notes from 802; hourly 8 AM-8 PM. BOOX ink = Stamp
  annotations `#ONYX-STROKE`, vertices in appearance streams.
- End-to-end verified: poll, extract, all-day + timed ICS, email
  with attachments (personal and work route via Gmail SMTP; work
  Exchange SMTP AUTH fails and tenant app registration is blocked,
  do not retry that path), Google Calendar all-day/timed events,
  Top Priorities tasks, GUI on phone over LAN.
- MOS/dailycal detection fixed 2026-12-23 (headings have no
  breadcrumb/year; year inferred, weekday validated; Dec 31 day
  page was misclassified as notes). 365 tests passing at handover.
- BOOX sync behaviour: file uploads on exit/close, not reliably
  while open; multiple PDFs can stay open in NeoReader; cloud
  storage long-press gives upload/download; download brings a file
  into the library, then it syncs on exit. A stale duplicate copy
  in the library does not sync - delete it.

## Current open issue (2026-12-23 evening)

Dailycal planner (`rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf`)
was updated on the server but polls said "no change" / "ignoring
non-planner" (MOS detection + Dec 31 duplicate, both fixed, pushed).
After Pull+Poll the first poll only registers the baseline - no
email is expected from that poll. Next step: owner touches ink,
exits planner, waits one poll cycle, then check email/GUI logs for
`registered planner (baseline)` then `processed planner`. If still
nothing: GUI Copy Last Error, check the file mtime/size in the GUI
WebDAV view actually changed, check the planner copy on device is
the syncing one (not the stale duplicate), then debug pagemap
classification for that file. Also unverified: April 28 Top
Priorities task, notes-index entries (undated entries must NOT get
a date; a dated index entry should produce an all-day appointment),
CalDAV work task creation, per-planner Extracts with 8 planners,
weekly/monthly circled days, checked-task, multi-day ranges.

## Workflow

- Tests: `.venv/bin/python -m pytest -q` (365 passing). Ruff clean.
  Add a regression test for every bug fix. Synthetic planner
  fixtures exist; use them, do not commit real planner PDFs or ink.
- Deploy to the poller box: GUI Pull+Poll button, or one exact
  copy-paste ssh command block. Owner pastes output back.
- Version 0.4.0; much since is Unreleased in CHANGELOG.md. Owner
  still to decide squash-vs-keep-history and push tags/workflows
  himself (assistant tooling cannot push tags or workflow files).
- Commit messages: short, factual. Update CHANGELOG + docs in the
  same change as behaviour.

## How the owner works (follow this)

- Direct, brief, literal. Answer first, context only if useful.
  No sales talk, no performative helpfulness, no excessive
  validation, no em-dashes (use " - "). Simple question, simple
  answer. Always English, even if source material is German.
  12-hour times always.
- Accuracy over agreement. Challenge weak assumptions, distinguish
  fact/inference/speculation, admit mistakes plainly, never
  fabricate. Do not manufacture disagreement either.
- Terminal steps: NEVER describe them in prose. One exact
  copy-paste command block; owner pastes output back.
- Keep recommendations minimal. Do not start unasked work,
  features, or documents. Reference material is not automatically
  material to include. A correction is not a blanket rule unless
  the owner says it is standing.
- Finished, usable work over advice: code pushed, tests green,
  exact command, pasteable text.
- Never ask for passwords, tokens, OAuth codes, or API keys in
  chat. If a credential appears in a draft/file, flag it, keep it
  out of anything sent or committed.
- Ask before anything irreversible or anything sent in the
  owner's name. When a requirement conflicts with a shortcut, the
  requirement wins; flag the conflict.

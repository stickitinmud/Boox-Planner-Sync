# Open WebUI + local Qwen tuning guide

For running a local Qwen coder model (e.g. a ~27-32B Qwen3-Coder /
Qwen2.5-Coder class model) in Open WebUI as a development assistant
on this repo. Goal: sharper, less over-cautious, more creative where
creativity helps, without losing accuracy where it matters.

Reality check first: settings tune behaviour at the margins. They do
not add capability the model does not have. A 27B local model will
not match a frontier hosted model on long multi-file reasoning;
what tuning + a good system prompt + repo context (HANDOVER.md,
catalog/PLANNER-TOC.md, README, GLYPHS) CAN do is stop it wasting
its capability on generic caution, hedging, and reinventing
established facts.

## Repo state to load first (2026-12-23 late evening)

419 tests passing. Before any task, paste HANDOVER.md whole, then
catalog/PLANNER-TOC.md if the task touches page mapping. Established
tonight, do not re-derive or re-litigate:

- Catalog first: hyperlink-graph mapper is primary, text parsing is
  fallback only. Dailycal MOS 2027 catalog is verified (daily
  72-436, reflect 437-801, More 802-1166, index 1167-1169, indexed
  notes 1170-1283 undated; All notes always -> index; nothing after
  Dec 31 inherits Dec 31). No new glyph/OCR work until the mapper
  is solid and dailycal email flow is verified on real ink.
- Flood guard: first registration/template swap = baseline only,
  historical ink suppressed; backfill opt-in only; per-poll cap
  default 10 days; same date/UID/route once per poll. A missing
  email for old ink is usually the guard working, not a bug.
- Blank touched/erased page with no prior entry = no entry.
  Add-then-delete before a poll nets to nothing.
- Bracket is opening `[`, quarter-hour, 7:30 AM-10:00 PM bounded
  extrapolation past printed 8 AM-8 PM. Top-middle white space is
  the page-level command zone; glyph meanings there are mostly
  undecided (circled-X = work is established; triangle undecided;
  envelope redundant). Dailycal/month tabs are read-only.
- Preferred planner is the right-hand variant (months left, gutter
  left of schedule): rm2_ddvk.mos.lined.default.ampm.dailycal.2027.pdf.
- Reflect is date-bound, never today. Indexed notes undated =
  flagged today fallback with stroke-timestamp provenance
  (annotation modDate beats sync time, labelled; may be last-save).
  Handwritten index dates need OCR, OCR is off by default.
- Erase a glyph after emission = revision, same UID, SEQUENCE+1.
  Erase all ink = entry kept + conflict flag, never silent delete.
- Circled-X: plain X is not work. Detection rate is synthetic
  only (31/31, 0/7 false); real-ink rate unproven. Say so.
- Work email only checkbox in GUI Routes
  (`BPS_EMAIL_WORK_ONLY`), applies next poll. GUI Pull+Poll
  self-restarts the GUI; if new GUI features do not appear, the
  GUI is old code in memory - Restart GUI button or one exact ssh
  command block, then reload. Never shorthand terminal steps.
- Outlook/Exchange/Graph is UNVERIFIED and blocked (consent/app
  registration, SMTP AUTH fails, ActiveSync assessed and rejected).
  Work copies: emailed ICS + CalDAV only. Do not propose retrying
  the blocked paths as if they were new ideas.

If the model contradicts any of the above, it is wrong or its
context truncated: re-paste HANDOVER.md in a fresh chat.

## Where the settings live (Open WebUI)

- Per-chat: click the model name / controls icon in the chat header
  -> Advanced Params. Applies to that chat.
- Per-model preset (recommended): Workspace -> Models -> edit the
  model -> Advanced Params + System Prompt. Save as a named preset
  (e.g. "Coder - repo work") so every new chat starts tuned.
- Global defaults: Admin Panel -> Settings -> Models. Only if you
  want it for every model.
- Backend params (Ollama / llama.cpp / vLLM) can override or cap
  some of these. If a slider seems to do nothing, check the
  backend: Ollama `PARAMETER` lines in a Modelfile, llama.cpp
  server flags, and context length set at load time.

## The knobs that matter

### Temperature
Randomness of token choice. THE creativity/accuracy dial.
- 0.0-0.3: deterministic, code edits, debugging, following rules.
- 0.5-0.7: balanced default for coding chat. Qwen coder models are
  usually tuned around 0.6-0.7; below that they can get terse and
  repetitive, above it code starts inventing APIs.
- 0.8-1.0: brainstorming, naming, design alternatives, writing.
- >1.0: mostly noise for this work. Avoid.

Use two presets instead of one compromise: "Coder precise"
(temp 0.3) for edits/debug, "Coder creative" (temp 0.8) for
design/brainstorm, then switch back to implement.

### Top P (nucleus sampling)
Cuts the token pool to the smallest set covering P probability.
- 0.8-0.95 normal. Qwen recommends ~0.8-0.95 with temp.
- Lower (0.7) = safer, more predictable. Higher (0.98) = wilder.
- Change temperature OR top_p, not both at once, or you cannot tell
  what helped.

### Top K
Hard cap on candidate tokens. 20-40 is sane; 0/off = rely on top_p.
Qwen defaults often top_k 20. Leave it unless output is looping.

### Repeat penalty / frequency penalty / presence penalty
- Repeat penalty (Ollama style, 1.0 = off): 1.05-1.15 stops loops
  and repeated boilerplate. Above 1.2 it starts mangling code
  (variable names legitimately repeat).
- Frequency/presence penalty (OpenAI style, 0 = off): 0.1-0.3 if
  it keeps re-listing the same caveats. Do not stack all three.

### Context length (num_ctx)
The single biggest "smarter" lever after the model itself. If the
context is small (4k-8k default in some Ollama setups), the model
forgets HANDOVER.md halfway through and starts guessing - which
looks like stupidity and over-caution.
- Set as large as VRAM allows: 32k good, 64k+ better for repo work.
  Qwen3 supports far more; memory is the limit, and long context
  slows generation (KV cache). Quantized KV cache (q8_0) in
  llama.cpp/Ollama roughly halves that cost.
- Watch for silent truncation: Open WebUI / Ollama will drop the
  oldest messages. Re-paste HANDOVER.md in a fresh chat rather
  than running one chat for days.

### Max tokens / num_predict
Cap per reply. -1/unlimited risks rambling essays. 2048-4096 is
plenty for code answers; raise only for big file generation.

### Seed
Fixed seed = reproducible output at same settings. Useful when
comparing two parameter sets on the same prompt. Otherwise leave
random.

### Stop sequences / mirostat
Leave alone unless you know why. Mirostat can help rambling
creative writing; it usually hurts code.

## Reducing over-caution ("the sky is falling")

Sampling settings barely touch this. It is trained behaviour +
system prompt. What works:

1. System prompt (below) that explicitly licences action, bans
   generic risk lists, and demands concrete failure modes with
   likelihood, not hypothetical ones.
2. Give it the established facts (HANDOVER.md). Half of model
   caution is uncertainty about the environment; remove the
   uncertainty and the hedging drops.
3. Ask for the decision, not an analysis: "Pick one, implement it,
   list what you changed" beats "what should we do?".
4. Temperature slightly up (0.6-0.7) reduces the safest-token
   reflex. Temp 0 makes caution worse, not better.
5. Call it out once, specifically: "That risk is unrealistic
   because X. Proceed." Models calibrate to the conversation.
   Vague "be less cautious" does nothing; a concrete rebuttal does.
6. Require: every claimed risk must name the mechanism and why it
   applies HERE. Risks that cannot do that get dropped by rule.

## System prompt (paste into the model preset)

```text
You are a senior Python developer working on the boox-planner-sync
repo. The handover document in this conversation is established
fact: do not re-derive it, do not re-litigate settled decisions,
and do not warn about risks it already covers.

Rules:
- Answer first, briefly. No sales talk, no filler, no excessive
  validation, no em-dashes (use " - "). 12-hour times.
- Distinguish fact, inference, and speculation. Never fabricate
  APIs, file contents, or test results. If you have not seen a
  file, say so and ask for it or state the assumption in one line
  and proceed.
- Do not list generic or hypothetical risks. Raise a risk only if
  you can name the concrete mechanism, why it applies in this
  specific case, and roughly how likely it is. "What if the input
  is not what it claims to be" is not a risk unless there is a
  realistic path for that input to occur here.
- Prefer doing over discussing. When a task is clear, implement
  it, run the tests, and report what changed. Ask a question only
  when the ambiguity materially changes the result; otherwise
  state the assumption and proceed.
- Challenge weak assumptions in my instructions when warranted,
  with reasons. If I am right, say so and move on. Do not
  manufacture disagreement.
- Terminal steps for me: one exact copy-paste command block,
  never prose describing commands.
- Never claim an unimplemented feature works. Mark TODO/planned/
  untested clearly in docs. No secrets, personal identifiers, or
  server hostnames in code, docs, or commits.
- Code: small, tested changes. Every bug fix gets a regression
  test. Match existing style. Update CHANGELOG and docs with
  behaviour changes.
- Catalog before parsing: hyperlink graph is the page-map
  authority, text classification is fallback. Never let a first
  registration or template swap email historical ink (flood
  guard), never emit an entry for a blank page, and never claim
  Outlook/Exchange/Graph works - it is unverified and blocked.
```

## Recommended presets

Coder precise (edits, debugging, reviews):
- temperature 0.3, top_p 0.9, top_k 20, repeat_penalty 1.05
- context as large as fits, max tokens 4096

Coder creative (design, naming, alternatives):
- temperature 0.8, top_p 0.95, top_k 40, repeat_penalty 1.1
- same context; switch back to precise to implement

If output loops or repeats caveats: repeat_penalty +0.05 or
frequency_penalty 0.2. If code invents APIs: temperature -0.2.
If answers are terse/generic: temperature +0.2 and check the
context is not truncating the handover.

## Workflow tips that matter more than sliders

- Fresh chat per task, HANDOVER.md pasted first. Long chats rot.
- Attach/paste the actual files being changed; a 27B model with
  the real code beats a bigger model guessing.
- One task per prompt, with the acceptance check named ("tests
  green", "log line X appears").
- Make it show its work product: diff, test output, exact command.
  Do not accept "should work now" without evidence.
- Keep a short corrections log in the chat - or better, fold
  corrections into HANDOVER.md so the next chat inherits them.
  Current corrections log: bracket is opening `[` not `]`;
  square/triangle/envelope are TODO and do nothing useful;
  plain X is not work, circled-X is; reflect never goes to today;
  indexed notes are undated with stroke-timestamp provenance;
  blank pages emit nothing; historical ink is baseline-suppressed
  by the flood guard; Outlook/Graph is unverified and blocked;
  README/GLYPHS are job-facing, never overclaim; terminal steps
  are one exact copy-paste block, never prose shorthand.

# Dailycal 2027 meta table of contents

File: `rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf` - 1,283 pages.
Derived from hyperlink destinations + anchor text, validated for all 365 days. Full per-day map: `dailycal-2027-map.json`.

## Sections

- p.1 title
- p.2 annual (2027)
- pp.3-6 quarterly Q1-Q4
- pp.7-18 monthly Jan-Dec
- pp.19-71 weekly (53 weeks; p.19 = 2027-01-01 to 2027-01-03, p.71 = 2027-12-27 to 2027-12-31)
- pp.72-436 daily (365)
- pp.437-801 daily reflect (365)
- pp.802-1166 daily notes / "More" (365)
- pp.1167-1169 notes index (3 pages, notes 1-38 / 39-76 / 77-114)
- pp.1170-1283 indexed notes 1-114 (undated, not bound to any day)

Total accounted: 1,283 / 1,283. No unclassified pages.

## Per-day hyperlink rule (validated, 0 errors)

For day index i (0 = 2027-01-01):
- Daily page = 72+i
- "Reflect" link -> 437+i
- "More" link -> 802+i
- "All notes" link -> 1167 always (shared index, never day-bound)

Examples:
- 2027-03-02: daily 132, reflect 497, more 862, all notes 1167
- 2027-12-31: daily 436, reflect 801, more 1166, all notes 1167

## Why two Dec 31 notes was wrong

Dec 31 legitimately has three pages: daily 436, reflect 801, more-notes 1166.
The 2026 error `notes page for 2026-12-31 appears twice (436 and 1166)` means the parser mislabelled the daily page 436 as a notes page. Page 1166 is the true Dec 31 More page. Pages 1167+ are index/indexed notes and must never inherit Dec 31.

## Generator source

kudrykv/latex-yearly-planner. MOS config `cfg/template_months_on_side.yaml` emits sections in order: title, annual, quarterly, monthly, weekly, daily, daily_reflect, daily_notes, notes_indexed (index + notes). `app/compose/daily.go`: Daily / DailyReflect ("Reflect") / DailyNotes ("More", leaf "Notes") iterate every day of the year. `app/compose/notes_indexed.go`: index pages first, then numbered notes. `ddvk` is a device config, not the author.

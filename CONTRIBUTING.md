# Contributing

## Setup

Requires Python 3.11 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

The `dev` extra installs pytest, pytest-cov, ruff, and pre-commit.
Optional OCR dependencies live in the separate `trocr` extra and are not
needed for development or tests.

## Tests

```bash
.venv/bin/python -m pytest -q
```

With coverage (the same gate CI runs; the threshold is `fail_under` in
`pyproject.toml`):

```bash
.venv/bin/python -m pytest -q --cov --cov-report=term-missing
```

New behavior needs a test. Tests must not touch the network or a real
WebDAV server - fake the client or the transport instead.

## Lint and format

Ruff is the only linter/formatter; its config (line length 100, rules
E, F, I, UP, B) is in `pyproject.toml`.

```bash
.venv/bin/ruff check .
.venv/bin/ruff format .
```

CI runs `ruff check .`, `ruff format --check .`, and the test suite with
coverage on Python 3.11 and 3.12. All three must pass.

Optionally, install the pre-commit hooks (ruff with autofix, then
ruff-format) so this happens on every commit:

```bash
.venv/bin/pre-commit install
```

## Identifier rule

No personal identifiers anywhere in the repository: no real names, account
names, private hostnames, or personal email addresses in code, tests,
docs, fixtures, or commit messages. Use generic wording (for example
"WebDAV server") and obvious placeholders (`example.com`,
`user@example.com`, `your-username`). Credentials only ever come from the
environment - never commit a real password, token, or app password, and
keep local config in `.env` / `config.toml`, which are gitignored.

## Conventions

- User-facing times are displayed in 12-hour format (for example
  `1:00 PM`), never 24-hour.
- Keep runtime dependencies minimal; the standard library plus PyMuPDF
  covers the core pipeline. Heavier optional features go behind an extra.
- Prefer small, focused modules under `src/boox_planner_sync/` matching
  the existing layout.

## Commits

- One logical change per commit.
- Subject line: short, imperative mood, no trailing period
  (for example `Add coverage gate to CI`).
- Explain the why in the body when it is not obvious from the diff.
- Do not commit generated files, planner PDFs, state, or output extracts.

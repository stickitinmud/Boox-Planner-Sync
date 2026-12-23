"""Load ``.env`` as the authoritative BPS_* configuration for poll.

Why: the documented manual flow is ``set -a && source .env`` then
``poll --once``. Deleting a line from ``.env`` (e.g. removing
``BPS_SMTP_WORK_*`` so work mail falls back to personal Gmail SMTP)
does NOT unset the already-exported shell variables, so a manual
poll kept using the stale work server and pending-delivery retries
kept failing SMTP auth even though the file was fixed. The systemd
timer (EnvironmentFile) was unaffected, which made it look like the
retry itself cached the old config.

Fix: when a ``.env`` file is present (``BPS_ENV_FILE`` or ``./.env``,
which is also the systemd WorkingDirectory), poll loads it and
treats it as authoritative for the ``BPS_*`` namespace: values in
the file override the environment, and ``BPS_*`` variables absent
from the file are removed. No file -> environment untouched (pure
env-var deployments keep working).
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from pathlib import Path


def parse_env_file(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines; quotes, ``export`` prefix, comments."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load_env_file(
    path: Path | None = None,
    environ: MutableMapping[str, str] | None = None,
) -> Path | None:
    """Apply .env to *environ* (default os.environ); return path used.

    ``BPS_*`` keys not present in the file are deleted, so removing a
    setting from ``.env`` really removes it for this process even if
    the parent shell still exports the old value.
    """
    environ = os.environ if environ is None else environ
    if path is None:
        override = environ.get("BPS_ENV_FILE")
        path = Path(override) if override else Path(".env")
    if not path.is_file():
        return None
    values = parse_env_file(path.read_text())
    for key in [k for k in environ if k.startswith("BPS_") and k not in values]:
        del environ[key]
    environ.update(values)
    return path

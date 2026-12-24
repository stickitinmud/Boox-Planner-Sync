"""Outbox ledger: the WebDAV Extracts folder is an outbox, not an archive.

Extracts/ICS are uploaded to the server so delivery adapters (email,
Google, Microsoft Graph) can pick them up / link to them. Once every
adapter required for an entry has delivered, the uploaded objects are
cleared from the server; entries whose delivery failed (still sitting
in a pending queue) stay put, so the server copy remains available for
the retry and for manual inspection.

This module is pure ledger logic over the pipeline state dict -- it
performs no I/O. The caller uploads, delivers, asks
:func:`clearable_entries` what may be deleted, deletes those server
files, then calls :func:`remove_entry`.

Ledger shape (JSON-serializable, stored under ``state["outbox"]``)::

    {
      "<key>": {
        "key": "<key>",                # day ISO date, or page payload key
        "files": ["extracts/..."],     # server paths, relative to output
        "local_files": ["..."],        # local counterparts
        "routes": ["personal"],        # work | personal
        "required": ["email:personal", "google"],
        "delivered": {"email:personal": True, "google": False},
        "keep_server": False,
      },
    }

Safety rules:

- An entry with no required adapters is NEVER clearable: if nothing
  was configured to deliver it, the server copy may be the only copy.
- ``keep_server=True`` entries (notes extracts) are never clearable,
  and the flag is sticky across re-adds of the same key.
- Clearing is on by default; ``BPS_OUTBOX_CLEAR=off`` disables it.
  An unrecognized value also disables it (fail safe: keep files).

Adapter names: ``email:personal`` and ``email:work`` are distinct
because each route is a separate send to a separate recipient with a
separate extract; ``google`` serves the personal route, ``graph`` and
``caldav`` (work tasks only) the work route.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

LEDGER_KEY = "outbox"

# Canonical adapter order, also the order required_adapters returns.
ADAPTERS = ("email:personal", "google", "email:work", "graph", "caldav")

# Accepted spellings -> canonical adapter name. "email" alone means the
# personal mailbox (the original, always-personal delivery); it never
# implies a work recipient is configured.
_ADAPTER_ALIASES = {
    "email": "email:personal",
    "email:personal": "email:personal",
    "email_personal": "email:personal",
    "personal_email": "email:personal",
    "email:work": "email:work",
    "email_work": "email:work",
    "work_email": "email:work",
    "google": "google",
    "graph": "graph",
    "caldav": "caldav",
}

_ON_VALUES = frozenset({"on", "true", "yes", "1", "enabled"})
_OFF_VALUES = frozenset({"off", "none", "false", "no", "0", "disabled"})


@dataclass
class OutboxConfig:
    """Clearing delivered objects from the server outbox (default on)."""

    clear: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> OutboxConfig:
        env = os.environ if env is None else env
        raw = (env.get("BPS_OUTBOX_CLEAR") or "").strip().lower()
        if not raw or raw in _ON_VALUES:
            return cls(clear=True)
        if raw in _OFF_VALUES:
            return cls(clear=False)
        # Destructive action: an unrecognized value keeps files.
        print(
            f"boox-planner-sync: unknown BPS_OUTBOX_CLEAR={raw!r}, "
            "keeping server extracts (expected on|off)",
            file=sys.stderr,
        )
        return cls(clear=False)


def _canonical_adapter(name: object) -> str:
    text = str(name).strip().lower()
    return _ADAPTER_ALIASES.get(text, text)


def _is_configured(value: object) -> bool:
    """Truthy, honoring a config object's ``enabled`` flag if present."""
    return bool(value) and bool(getattr(value, "enabled", True))


def required_adapters(routes: Iterable[str] | str, configured: Mapping) -> list[str]:
    """Adapters that must deliver before an entry may be cleared.

    *routes* is an iterable of ``personal``/``work`` (``both`` expands,
    ``none`` and unknown values are ignored). *configured* maps adapter
    names to truthy values / config objects; recognized keys are
    ``email`` (personal mailbox), ``email_work``, ``google`` and
    ``graph`` (the canonical ``email:personal``/``email:work``
    spellings work too). An adapter is required only when its route is
    wanted AND it is configured -- an unconfigured adapter can never
    deliver, so requiring it would pin the entry on the server forever.
    """
    if isinstance(routes, str):
        routes = [routes]
    wanted: set[str] = set()
    for route in routes or []:
        route = str(route).strip().lower()
        if route == "both":
            wanted.update(("personal", "work"))
        elif route in ("personal", "work"):
            wanted.add(route)

    on = {
        _canonical_adapter(name)
        for name, value in (configured or {}).items()
        if _is_configured(value)
    }
    required = []
    if "personal" in wanted:
        required += [a for a in ("email:personal", "google") if a in on]
    if "work" in wanted:
        required += [a for a in ("email:work", "graph", "caldav") if a in on]
    return required


# -- ledger access ------------------------------------------------------


def _data(state) -> dict:
    """The mutable state dict, accepting a State object or a plain dict."""
    data = getattr(state, "data", state)
    if not isinstance(data, dict):
        raise TypeError("state must be a dict or an object with a .data dict")
    return data


def _ledger(state, create: bool = False) -> dict:
    data = _data(state)
    ledger = data.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        if not create:
            return {}
        ledger = {}
        data[LEDGER_KEY] = ledger
    return ledger


def _as_list(values) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, Path)):
        values = [values]
    out: list[str] = []
    for value in values:
        text = str(value)
        if text not in out:
            out.append(text)
    return out


def _delivered_flags(entry: dict) -> dict[str, bool]:
    """Entry's delivered flags as a dict, normalizing a list spelling."""
    delivered = entry.get("delivered")
    if isinstance(delivered, dict):
        return {_canonical_adapter(k): bool(v) for k, v in delivered.items()}
    if isinstance(delivered, (list, tuple, set)):
        return {_canonical_adapter(name): True for name in delivered}
    return {}


def add_entry(
    state,
    key: str,
    files: Iterable[str | Path] | str | Path = (),
    local_files: Iterable[str | Path] | str | Path = (),
    routes: Iterable[str] | str = (),
    required: Iterable[str] = (),
    keep_server: bool = False,
) -> dict:
    """Add (or merge into) the ledger entry for *key*; returns the entry.

    Re-adding an existing key (a day re-emitted in a later poll) merges
    the file lists, replaces routes/required with the new values, and
    preserves delivered flags for adapters that are still required --
    newly required adapters start undelivered. ``keep_server`` is
    sticky: once True (notes extracts) it can never be unset by a
    later re-add, so a notes extract can never become clearable.
    """
    key = str(key)
    now = datetime.now(timezone.utc).isoformat()
    ledger = _ledger(state, create=True)
    existing = ledger.get(key) if isinstance(ledger.get(key), dict) else {}
    required_list = [_canonical_adapter(a) for a in _as_list(required)]
    previous = _delivered_flags(existing)
    entry = {
        "key": key,
        "files": _as_list([*existing.get("files", []), *_as_list(files)])
        if isinstance(existing.get("files"), list)
        else _as_list(files),
        "local_files": _as_list([*existing.get("local_files", []), *_as_list(local_files)])
        if isinstance(existing.get("local_files"), list)
        else _as_list(local_files),
        "routes": _as_list(routes),
        "required": required_list,
        "delivered": {a: previous.get(a, False) for a in required_list},
        "keep_server": bool(keep_server) or bool(existing.get("keep_server")),
        # Age in the GUI: first ledgered / last re-emitted.
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
    }
    ledger[key] = entry
    return entry


def mark_delivered(state, key: str, adapter: str) -> bool:
    """Record *adapter* as delivered for *key*. False if no such entry.

    A bare ``email`` means ``email:personal``; if that is not required
    but exactly one other email adapter is, it resolves to that one.
    It never marks both routes, so it cannot clear an entry early.
    """
    entry = _ledger(state).get(str(key))
    if not isinstance(entry, dict):
        return False
    adapter = str(adapter).strip().lower()
    required = [_canonical_adapter(a) for a in _as_list(entry.get("required"))]
    if adapter == "email" and "email:personal" not in required:
        email_adapters = [a for a in required if a.startswith("email:")]
        if len(email_adapters) != 1:
            return False
        adapter = email_adapters[0]
    else:
        adapter = _canonical_adapter(adapter)
    flags = _delivered_flags(entry)
    flags[adapter] = True
    entry["delivered"] = flags
    return True


def _key_matches(record_key: str | None, key: str) -> bool:
    """Pending records key on the bare date/page; outbox entries in
    multi/folder mode key on ``<planner-stem>:<date>``. A pending
    record for that date therefore matches every planner's entry for
    it -- clearing is delayed until the retry succeeds, never lost."""
    return record_key is not None and (record_key == key or key.endswith(":" + record_key))


def _record_key(record) -> str | None:
    if isinstance(record, str):
        return record
    if isinstance(record, Mapping):
        for field in ("key", "date"):
            if record.get(field):
                return str(record[field])
    return None


def _pending_adapters(
    key: str, pending_email, pending_google, pending_graph, pending_caldav=None
) -> dict:
    """{adapter: still_pending} for the queues that were supplied.

    A queue passed as None means "unknown / not applicable" and its
    adapters are left out entirely, so reconcile never marks an adapter
    delivered merely because the caller did not supply its queue. An
    empty queue means everything in it has been delivered.
    """
    pending: dict[str, bool] = {}
    if pending_email is not None:
        routes_pending = set()
        for record in pending_email:
            if not _key_matches(_record_key(record), key):
                continue
            route = "personal"
            if isinstance(record, Mapping) and record.get("route"):
                route = str(record["route"]).strip().lower()
            routes_pending.add(route)
        for route in ("personal", "work"):
            pending[f"email:{route}"] = route in routes_pending
    if pending_google is not None:
        pending["google"] = any(_key_matches(_record_key(r), key) for r in pending_google)
    if pending_graph is not None:
        pending["graph"] = any(_key_matches(_record_key(r), key) for r in pending_graph)
    if pending_caldav is not None:
        pending["caldav"] = any(_key_matches(_record_key(r), key) for r in pending_caldav)
    return pending


def reconcile(
    state, pending_email=None, pending_google=None, pending_graph=None, pending_caldav=None
) -> int:
    """Update delivered flags from the pending-delivery queues.

    For each entry, a required adapter still present in its queue is
    marked undelivered and one absent from its queue is marked
    delivered (it was attempted, did not queue, or its retry
    succeeded). Flags can flip back to undelivered if a record
    reappears in a queue. Queues left as None are not consulted.
    Email records match on date/key plus their ``route`` field
    (default personal); google/graph records match on ``key`` or
    ``date``. Returns the number of flags changed.
    """
    changed = 0
    for key, entry in _ledger(state).items():
        if not isinstance(entry, dict):
            continue
        pending = _pending_adapters(
            str(key), pending_email, pending_google, pending_graph, pending_caldav
        )
        if not pending:
            continue
        flags = _delivered_flags(entry)
        for adapter in _as_list(entry.get("required")):
            adapter = _canonical_adapter(adapter)
            if adapter not in pending:
                continue
            delivered = not pending[adapter]
            if flags.get(adapter, False) != delivered:
                flags[adapter] = delivered
                changed += 1
        entry["delivered"] = flags
    return changed


def clearable_entries(state, config: OutboxConfig | None = None) -> list[dict]:
    """Entries whose server files may now be deleted, sorted by key.

    Clearable only when at least one adapter was required, every
    required adapter has delivered, and the entry is not
    ``keep_server``. When *config* is given and clearing is disabled,
    nothing is clearable.
    """
    if config is not None and not config.clear:
        return []
    clearable = []
    for key in sorted(_ledger(state), key=str):
        entry = _ledger(state)[key]
        if not isinstance(entry, dict) or entry.get("keep_server"):
            continue
        required = [_canonical_adapter(a) for a in _as_list(entry.get("required"))]
        if not required:
            continue
        flags = _delivered_flags(entry)
        if all(flags.get(adapter, False) for adapter in required):
            clearable.append(entry)
    return clearable


def remove_entry(state, key: str) -> bool:
    """Drop the ledger entry for *key* (after clearing). False if absent."""
    ledger = _ledger(state)
    if str(key) not in ledger:
        return False
    del ledger[str(key)]
    return True


def entry_reason(entry: dict, clear_enabled: bool = True) -> str:
    """Plain-language why this entry is still in the outbox.

    The GUI count alone ("Outbox objects: 5", never moving) gave
    Sean no way to tell by-design retention from a stuck queue.
    """
    if not isinstance(entry, dict):
        return "unknown entry"
    if entry.get("last_error"):
        return f"clear failed, will retry: {entry['last_error']}"
    required = [_canonical_adapter(a) for a in _as_list(entry.get("required"))]
    flags = _delivered_flags(entry)
    waiting = [a for a in required if not flags.get(a, False)]
    if entry.get("keep_server"):
        if waiting:
            return ("kept on server by design (notes extract); "
                    f"also waiting on {', '.join(waiting)}")
        return "kept on server by design (notes extract); delivered"
    if not required:
        return ("no delivery adapter was required/configured when "
                "ledgered; server copy kept (may be the only copy)")
    if waiting:
        return f"waiting on {', '.join(waiting)}"
    if not clear_enabled:
        return "delivered; clearing disabled (BPS_OUTBOX_CLEAR=off)"
    return "delivered; clears next poll"


def retireable_entries(state) -> list[dict]:
    """Delivered keep_server entries: drop ledger, keep files.

    Notes extracts stay on the server by design, but their ledger
    entries used to accumulate forever, so the GUI outbox count
    never moved and looked stuck. Once delivered, the ledger
    entry has done its job; a re-emit re-ledgers it.
    """
    out = []
    for key in sorted(_ledger(state), key=str):
        entry = _ledger(state)[key]
        if not isinstance(entry, dict) or not entry.get("keep_server"):
            continue
        required = [_canonical_adapter(a)
                    for a in _as_list(entry.get("required"))]
        flags = _delivered_flags(entry)
        if required and all(flags.get(a, False) for a in required):
            out.append(entry)
    return out


def describe_entries(state, clear_enabled: bool = True,
                     now: datetime | None = None) -> list[dict]:
    """GUI-safe per-entry view: key, reason, age, adapters.

    No local paths, no file contents; server file names only.
    """
    now = now or datetime.now(timezone.utc)
    out = []
    for key in sorted(_ledger(state), key=str):
        entry = _ledger(state)[key]
        if not isinstance(entry, dict):
            continue
        created = entry.get("created_at")
        age = None
        if created:
            try:
                age = max(0.0, (now - datetime.fromisoformat(
                    str(created))).total_seconds())
            except ValueError:
                age = None
        out.append({
            "key": str(key),
            "files": [str(f) for f in _as_list(entry.get("files"))],
            "routes": _as_list(entry.get("routes")),
            "required": [_canonical_adapter(a)
                         for a in _as_list(entry.get("required"))],
            "delivered": _delivered_flags(entry),
            "keep_server": bool(entry.get("keep_server")),
            "created_at": created,
            "updated_at": entry.get("updated_at"),
            "age_seconds": age,
            "reason": entry_reason(entry, clear_enabled),
        })
    return out

"""Sent-object log + dedupe: never email the same ICS twice.

Sean, 2026-12-24: during testing the same ICS object arrived ~30
times. Every object that has actually been sent (all-day invite,
timed bracket invite, cancellation) is recorded in local state --
authoritative for dedupe -- keyed by planner/calendar + route +
UID, with a content hash. On later polls an object whose hash is
unchanged is ignored: it is not attached again, and when nothing
on a day/route changed, no email is sent at all. A changed
appointment (different times/title/description) hashes differently
and sends as a new revision. The only deliberate exception is the
resend glyph (resend.py, circled asterisk; report-only until
Sean enables triggering): a fresh sighting next to a schedule block resends
that appointment once despite the log.

The hash is over the canonical ICS content: DTSTAMP, SEQUENCE,
METHOD and ORGANIZER/ATTENDEE are excluded, so a pure SEQUENCE
bump or a re-render at a later wall-clock time is still the same
object, while any real content change is a new one.

A plain-text mirror of the log is appended on WebDAV
(``BPS_SENT_LOG_PATH``, default ``<output>/sent-objects.txt`` under
the poller's output path; set to ``off`` to disable) so Sean can
read, in plain text, that on 2027-01-03 an invite was sent for X.
Local state stays authoritative; the mirror is append-only and a
mirror failure never blocks delivery or dedupe.
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import UTC, datetime
from pathlib import Path

_VOLATILE = ("DTSTAMP", "SEQUENCE", "METHOD", "ORGANIZER", "ATTENDEE", "CREATED",
             "LAST-MODIFIED")


def canonical_ics(text: str) -> str:
    """ICS text with volatile lines removed, lines unfolded/sorted
    within each VEVENT so re-renders hash identically."""
    unfolded = re.sub(r"\r?\n[ \t]", "", text.replace("\r\n", "\n"))
    kept = []
    for line in unfolded.split("\n"):
        name = line.split(":", 1)[0].split(";", 1)[0].strip().upper()
        if name in _VOLATILE or not line.strip():
            continue
        kept.append(line.strip())
    return "\n".join(kept)


def object_hash(text: str) -> str:
    return hashlib.sha256(canonical_ics(text).encode()).hexdigest()[:16]


def parse_ics_object(text: str) -> dict:
    """{uid, summary, dtstart, dtend, is_date, hash} of first VEVENT."""
    unfolded = re.sub(r"\r?\n[ \t]", "", text.replace("\r\n", "\n"))
    fields: dict[str, str] = {}
    for line in unfolded.split("\n"):
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        name = name.split(";", 1)[0].strip().upper()
        if name in ("UID", "SUMMARY", "DTSTART", "DTEND", "STATUS") \
                and name not in fields:
            fields[name] = value.strip()
    dtstart = fields.get("DTSTART", "")
    return {
        "uid": fields.get("UID", ""),
        "summary": fields.get("SUMMARY", "").replace("\\,", ",").replace("\\;", ";"),
        "dtstart": dtstart,
        "dtend": fields.get("DTEND", ""),
        "is_date": len(dtstart) == 8,
        "status": fields.get("STATUS", ""),
        "hash": object_hash(text),
    }


def sent_key(planner: str, route: str, uid: str, kind: str = "invite") -> str:
    return f"{planner or 'default'}|{route}|{kind}|{uid}"


def _root(state) -> dict:
    # State objects carry shared root (planner-scoped views share it);
    # plain dicts are accepted for tests/callers without State.
    return getattr(state, "_root", state) if state is not None else {}


def lookup(state, planner: str, route: str, uid: str, kind: str = "invite") -> dict | None:
    if state is None:
        return None
    return (_root(state).get("sent_objects") or {}).get(
        sent_key(planner, route, uid, kind))


def is_unchanged(state, planner: str, route: str, obj: dict,
                 kind: str = "invite") -> bool:
    """True when this exact object content was already sent."""
    prior = lookup(state, planner, route, obj.get("uid", ""), kind)
    return bool(prior and prior.get("hash") == obj.get("hash"))


def log_line(record: dict) -> str:
    """One plain-text mirror line, human-readable first."""
    when = record.get("dtstart", "")
    if record.get("is_date") and len(when) == 8:
        when = f"{when[:4]}-{when[4:6]}-{when[6:]}"
    elif len(when) >= 15:
        when = (f"{when[:4]}-{when[4:6]}-{when[6:8]} "
                f"{when[9:11]}:{when[11:13]}")
    return (
        f"{record.get('sent_at', '')} sent {record.get('kind', 'invite')} "
        f"planner={record.get('planner') or 'default'} "
        f"route={record.get('route')} date={record.get('date')} "
        f"starts={when} uid={record.get('uid')} "
        f"hash={record.get('hash')} summary={record.get('summary')!r}"
        + (" resend-glyph" if record.get("resend") else ""))


def record_sent(state, planner: str, route: str, date_iso: str, obj: dict,
                kind: str = "invite", resend: bool = False,
                now: datetime | None = None) -> dict:
    """Record a successfully sent object; queue mirror line."""
    record = {
        "planner": planner or "default",
        "route": route,
        "kind": kind,
        "date": date_iso,
        "uid": obj.get("uid", ""),
        "summary": obj.get("summary", ""),
        "dtstart": obj.get("dtstart", ""),
        "dtend": obj.get("dtend", ""),
        "is_date": bool(obj.get("is_date")),
        "hash": obj.get("hash", ""),
        "sent_at": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "resend": bool(resend),
    }
    if state is not None:
        root = _root(state)
        prior = lookup(state, planner, route, record["uid"], kind) or {}
        record["send_count"] = int(prior.get("send_count", 0)) + 1
        root.setdefault("sent_objects", {})[
            sent_key(planner, route, record["uid"], kind)] = record
        root.setdefault("sent_log_pending", []).append(log_line(record))
    return record


def sent_log_path(env=None) -> str | None:
    """BPS_SENT_LOG_PATH; None when off. Relative = under output."""
    env = os.environ if env is None else env
    raw = (env.get("BPS_SENT_LOG_PATH") or "sent-objects.txt").strip()
    return None if raw.lower() in ("off", "none", "false", "no", "0") else raw


def mirror_sent_log(state, dav_client, output_path: str, work_dir: Path,
                    env=None) -> int:
    """Append pending plain-text lines to the WebDAV mirror.

    Append-only: download existing, append new lines, upload.
    Returns lines mirrored; failures keep lines pending and raise
    nothing (caller logs)."""
    if state is None or dav_client is None:
        return 0
    rel = sent_log_path(env)
    root = _root(state)
    pending = list(root.get("sent_log_pending") or [])
    if rel is None or not pending:
        return 0
    remote = rel if "/" in rel else f"{output_path.rstrip('/')}/{rel}"
    dest = Path(work_dir) / "sent-objects-mirror.txt"
    dest.parent.mkdir(parents=True, exist_ok=True)
    existing = ""
    try:
        dav_client.download(remote, dest)
        existing = dest.read_text()
    except Exception:
        existing = ""  # first run: file does not exist yet
    if existing and not existing.endswith("\n"):
        existing += "\n"
    dest.write_text(existing + "\n".join(pending) + "\n")
    dav_client.upload(dest, remote)
    root["sent_log_pending"] = []
    return len(pending)

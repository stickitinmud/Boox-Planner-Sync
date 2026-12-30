"""planner2cal handoff protocol (P1).

Python detects ink and writes a manifest; n8n performs every Microsoft 365
Graph write. This module implements the file handoff described in the Boox
Planner Sync RUNBOOK sections 2-4 (2026-12-28 17:15 CET) and makes NO network
call to Microsoft. Nextcloud WebDAV is the only remote it speaks to.

Contract kept structurally, not by convention:
  * manifest.json is always written LAST and atomically; absence means "skip".
  * job names are deterministic from (UTC poll time, source eTag) so re-polling
    identical bytes reuses the folder and cannot double-deliver.
  * timed objects carry wall-clock only. A string ending in Z or carrying an
    offset is rejected here, because a pre-converted time shifts every block by
    an hour once n8n attaches the zone.
  * retire[] without a stored graph id is rejected, so nothing can be deleted by
    title or by time.
  * no calendar id, list id or address ever enters the manifest; n8n resolves
    targets by property (isDefaultCalendar / wellknownListName=defaultList).
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = 1
KINDS = ("event", "task")
OPS = ("create", "update", "complete")
STATUSES = ("created", "updated", "completed", "suppressed", "failed")

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WALL = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
_JUNK = re.compile(r"[^A-Za-z0-9._-]+")


class HandoffError(Exception):
    """A protocol rule would have been violated. Always a bug, never a retry."""


# --------------------------------------------------------------------------- #
# naming
# --------------------------------------------------------------------------- #
def job_name(poll_time: datetime, source_etag: str) -> str:
    """2026-12-28T1532Z-b6075574 = UTC poll time + first 8 chars of source eTag."""
    if not source_etag or not source_etag.strip():
        raise HandoffError("source_etag is empty; a job name must be deterministic")
    utc = poll_time.astimezone(timezone.utc)
    stamp = utc.strftime("%Y-%m-%dT%H%MZ")
    tag = _JUNK.sub("", source_etag.strip().strip('\"'))[:8]
    if not tag:
        raise HandoffError(f"source_etag {source_etag!r} yields no usable name segment")
    return f"{stamp}-{tag}"


def planner_id(planner_path: str) -> str:
    """'BooxCalendar/2027z.pdf' -> '2027z' for the manifest's planner field."""
    stem = Path(planner_path).stem
    if not stem:
        raise HandoffError(f"cannot derive planner id from {planner_path!r}")
    return stem


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def _wall_clock(value: Any, field_name: str, uid: str) -> str:
    if not isinstance(value, str) or not _WALL.match(value):
        raise HandoffError(
            f"{uid}: {field_name}={value!r} must be wall clock YYYY-MM-DDTHH:MM:SS with "
            "no Z suffix and no UTC offset; n8n attaches the zone"
        )
    return value


def validate_object(obj: dict) -> dict:
    uid = obj.get("uid")
    if not uid or "@boox-planner-sync" not in str(uid):
        raise HandoffError(f"object missing deterministic uid: {obj!r}")

    kind = obj.get("kind")
    if kind not in KINDS:
        raise HandoffError(f"{uid}: kind must be one of {KINDS}, got {kind!r}")
    op = obj.get("op")
    if op not in OPS:
        raise HandoffError(f"{uid}: op must be one of {OPS}, got {op!r}")

    known = obj.get("known_graph_id")
    if known is not None and not str(known).strip():
        raise HandoffError(f"{uid}: known_graph_id must be null or a real id, not blank")

    if kind == "event":
        if obj.get("all_day"):
            start, end = obj.get("start_date"), obj.get("end_date")
            if not (_DATE.match(str(start)) and _DATE.match(str(end))):
                raise HandoffError(f"{uid}: all-day event needs start_date and end_date as YYYY-MM-DD")
            if end <= start:
                # DTEND for an all-day event is the NEXT day, exclusive. Midnight-to-
                # midnight reproduces the off-by-one the ICS path already gets right.
                raise HandoffError(f"{uid}: all-day end_date {end} must be the day AFTER start {start}")
        else:
            _wall_clock(obj.get("start_local"), "start_local", uid)
            end = _wall_clock(obj.get("end_local"), "end_local", uid)
            if end <= str(obj["start_local"]):
                raise HandoffError(f"{uid}: end_local {end} must be after start_local")
    elif kind == "task":
        if not str(obj.get("title", "")).strip():
            raise HandoffError(f"{uid}: task needs a non-empty title (the wide dedupe key)")
        if op == "complete" and known is None:
            raise HandoffError(f"{uid}: cannot complete a task the system never created")

    for forbidden in ("calendar_id", "list_id", "to", "recipient", "address", "timezone"):
        if forbidden in obj:
            raise HandoffError(f"{uid}: field {forbidden!r} is n8n's to own, not the manifest's")
    return obj


def validate_retire(entry: dict) -> dict:
    uid, known = entry.get("uid"), entry.get("known_graph_id")
    if not uid:
        raise HandoffError(f"retire entry without uid: {entry!r}")
    if not known or not str(known).strip():
        raise HandoffError(
            f"{uid}: retire is legal only with a non-null known_graph_id - minus must never "
            "delete by title or time"
        )
    return entry


def build_manifest(
    *,
    planner: str,
    source_etag: str,
    generated_at: datetime,
    tz_iana: str,
    objects: Iterable[dict] = (),
    retire: Iterable[dict] = (),
) -> dict:
    objs = [validate_object(o) for o in objects]
    rets = [validate_retire(r) for r in retire]
    if not objs and not rets:
        raise HandoffError("empty manifest: 'nothing marked means no event, no write, no upload'")
    uids = [o["uid"] for o in objs] + [r["uid"] for r in rets]
    dupes = {u for u in uids if uids.count(u) > 1}
    if dupes:
        raise HandoffError(f"uid appears twice in one job: {sorted(dupes)}")
    return {
        "schema": SCHEMA,
        "planner": planner,
        "source_etag": source_etag,
        "generated_at": generated_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tz_iana": tz_iana,
        "objects": objs,
        "retire": rets,
    }


# --------------------------------------------------------------------------- #
# sinks
# --------------------------------------------------------------------------- #
@dataclass
class LocalSink:
    """Write into a synced folder, e.g. /home/dude/Nextcloud/Handoff/planner."""

    root: str

    def _p(self, rel: str) -> Path:
        return Path(os.path.expanduser(self.root)) / rel.strip("/")

    def ensure(self, rel_dir: str) -> None:
        self._p(rel_dir).mkdir(parents=True, exist_ok=True)

    def put(self, rel: str, data: bytes) -> str:
        dest = self._p(rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, dest)  # atomic: a reader never sees half a file
        return f"file://{dest}"

    def get(self, rel: str) -> bytes:
        return self._p(rel).read_bytes()

    def exists(self, rel: str) -> bool:
        return self._p(rel).exists()


@dataclass
class WebDavSink:
    """PUT straight to the corporate Nextcloud the poller already reads from.

    Preferred over LocalSink: it does not depend on the desktop sync client being
    running or on /Handoff being inside its sync scope. Basic auth is sent
    preemptively because Nextcloud advertises Basic, not Digest.
    """

    base_url: str
    user: str
    password: str
    timeout: int = 60
    _auth: str = field(init=False, repr=False, default="")

    def __post_init__(self) -> None:
        if not (self.base_url and self.user and self.password):
            raise HandoffError("WebDavSink needs BPS_WEBDAV_URL, BPS_WEBDAV_USER, BPS_WEBDAV_PASSWORD")
        token = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        self._auth = f"Basic {token}"

    def _url(self, rel: str) -> str:
        return self.base_url.rstrip("/") + "/" + urllib.parse.quote(rel.strip("/"))

    def _request(self, method: str, rel: str, data: bytes | None = None, headers: dict | None = None):
        req = urllib.request.Request(self._url(rel), data=data, method=method)
        req.add_header("Authorization", self._auth)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        return urllib.request.urlopen(req, timeout=self.timeout)

    def ensure(self, rel_dir: str) -> None:
        parts = [p for p in rel_dir.strip("/").split("/") if p]
        for i in range(1, len(parts) + 1):
            try:
                self._request("MKCOL", "/".join(parts[:i])).read()
            except urllib.error.HTTPError as exc:
                # 405 = already a collection, 423/409 = parent race or locked. Not fatal.
                if exc.code not in (405, 409, 423):
                    raise

    def put(self, rel: str, data: bytes) -> str:
        self.ensure(str(Path(rel).parent))
        with self._request("PUT", rel, data, {"Content-Type": "application/json"}) as resp:
            if resp.status not in (200, 201, 204):
                raise HandoffError(f"PUT {rel} returned HTTP {resp.status}")
            return resp.geturl()

    def get(self, rel: str) -> bytes:
        with self._request("GET", rel) as resp:
            return resp.read()

    def exists(self, rel: str) -> bool:
        try:
            with self._request("HEAD", rel) as resp:
                return resp.status == 200
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise


# --------------------------------------------------------------------------- #
# the job lifecycle
# --------------------------------------------------------------------------- #
def write_job(sink, rel_root: str, name: str, manifest: dict, artifacts: dict[str, bytes] | None = None) -> str:
    """Artifacts first, manifest last. Returns the job's relative folder path."""
    folder = f"{rel_root.rstrip('/')}/{name}"
    if sink.exists(f"{folder}/manifest.json"):
        # Deterministic naming means a repeat here is the SAME source bytes; n8n is
        # idempotent by uid, so bail out rather than re-emitting a delivered job.
        return folder
    sink.ensure(folder)
    for rel, data in (artifacts or {}).items():
        sink.put(f"{folder}/{rel.lstrip('/')}", data)
    sink.put(f"{folder}/manifest.json", (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return folder


def read_receipt(sink, folder: str) -> dict | None:
    path = f"{folder}/receipt.json"
    if not sink.exists(path):
        return None
    return json.loads(sink.get(path).decode("utf-8"))


def receipt_updates(receipt: dict) -> dict[str, str]:
    """uid -> graph_id, for the caller to merge into state.json (P4).

    This module deliberately never opens state.json: Python owns state, but the
    state layer owns its own writes, and n8n must never touch it.
    """
    out: dict[str, str] = {}
    for result in receipt.get("results", []):
        status, uid = result.get("status"), result.get("uid")
        if status not in STATUSES:
            raise HandoffError(f"{uid}: unknown receipt status {status!r}")
        if result.get("readback_ok") is False:
            # Graph accepted the create and stored the wrong thing. Loud, not silent.
            print(f"READBACK FAILED for {uid}; n8n logged what Graph actually stored")
        if status in ("created", "updated") and result.get("graph_id"):
            out[uid] = result["graph_id"]
        elif status == "suppressed":
            print(f"suppressed {uid} as duplicate of {result.get('duplicate_of')} "
                  f"(title match: {result.get('matched_title')!r})")
    return out


def mark_imported(sink, folder: str) -> None:
    """Step 3's handover token: tells n8n this folder may move to archive/."""
    sink.put(f"{folder}/imported", b"")

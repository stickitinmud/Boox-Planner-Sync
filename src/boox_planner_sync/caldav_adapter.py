"""CalDAV tasks work adapter (optional, off by default).

Work-route Top Priorities tasks as VTODO objects in one CalDAV
calendar collection -- the checklist backend that works when the
work tenant blocks Microsoft Graph app registration and Exchange
SMTP AUTH. Personal tasks stay on Google Tasks; this adapter only
ever sees tasks whose routes include "work" (plus work-route task
cancellations when the circled-X is erased / the route moves back
to personal, which DELETE the VTODO here).

Off unless BPS_CALDAV_URL + BPS_CALDAV_USER + BPS_CALDAV_PASSWORD
are all set (use a WebDAV app password, never the account password
in chat). BPS_CALDAV_LIST names the task list:

- BPS_CALDAV_URL = calendar-home, e.g.
  https://cloud.example.com/remote.php/dav/calendars/YOU/
  and BPS_CALDAV_LIST=planner-work  ->  collection .../YOU/planner-work/
- or BPS_CALDAV_URL = the full collection URL and LIST unset
  (a LIST already ending the URL is not appended twice).

A missing collection is created with MKCALENDAR
(supported-calendar-component-set = VTODO) on first upsert, so a
fresh list name in CalDAV tasks just appears. Verify setup with
``boox-planner-sync caldav-status`` (PROPFIND, read-only).

Identity is deterministic, same UID as Google/Graph tasks:
``planner-YYYY-MM-DD-task-N@boox-planner-sync``, stored as the
resource ``<uid>.ics`` in the collection, so revisions PUT over the
same resource (SEQUENCE bumped from the stored copy) instead of
duplicating. Checked tasks are STATUS:COMPLETED +
PERCENT-COMPLETE:100; unchecked NEEDS-ACTION. DUE is the planner
date (all-day). Every VTODO is tagged [boox-planner-sync] with the
UID tag line in DESCRIPTION for cleanup searches.

Failures never fail the poll: the day payload queues in
state["pending_caldav"] and retry_pending_caldav replays it, same
shape as the Google/Graph adapters. No CalDAV library dependency:
plain HTTPS via urllib with Basic auth, transport injectable for
tests: transport(method, url, headers, body|None) ->
(status, headers, body_bytes).
"""

from __future__ import annotations

import base64
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime

from .ics import PROJECT_TAG, _escape, _fold, tag_line

# transport(method, url, headers, body|None) -> (status, headers, body)
Transport = Callable[[str, str, dict, bytes | None], tuple[int, dict, bytes]]

_SEQUENCE_RE = re.compile(r"^SEQUENCE:(\d+)\s*$", re.MULTILINE)
_CREATED_RE = re.compile(r"^CREATED:(\S+)\s*$", re.MULTILINE)

_MKCALENDAR_BODY = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<C:mkcalendar xmlns:D="DAV:" '
    'xmlns:C="urn:ietf:params:xml:ns:caldav">'
    "<D:set><D:prop>"
    "<D:displayname>{name}</D:displayname>"
    "<C:supported-calendar-component-set>"
    '<C:comp name="VTODO"/>'
    "</C:supported-calendar-component-set>"
    "</D:prop></D:set></C:mkcalendar>"
)

_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
    "<D:prop><D:displayname/>"
    "<C:supported-calendar-component-set/></D:prop></D:propfind>"
)


class CaldavError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def task_uid(day: date, item) -> str:
    """Same deterministic task UID as the Google/Graph adapters."""
    return f"planner-{day.isoformat()}-task-{item}@boox-planner-sync"


@dataclass
class CaldavConfig:
    url: str | None = None  # calendar-home or full collection URL
    username: str | None = None
    password: str | None = None
    list_name: str | None = None  # BPS_CALDAV_LIST
    checklist_list_name: str | None = None  # BPS_CALDAV_CHECKLIST_LIST

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.username and self.password)

    @property
    def partial(self) -> bool:
        """Some but not all required settings: a config error, not off."""
        return bool(self.url or self.username or self.password) and not self.enabled

    @property
    def collection_url(self) -> str:
        """Collection URL with trailing slash, LIST appended once."""
        base = (self.url or "").strip().rstrip("/") + "/"
        name = (self.list_name or "").strip().strip("/")
        if name and not base.rstrip("/").endswith("/" + urllib.parse.quote(name)):
            # Compare unquoted too: user may paste the full collection
            # URL (already .../planner-work/) and still set LIST.
            if not base.rstrip("/").endswith("/" + name):
                base += urllib.parse.quote(name) + "/"
        return base

    @property
    def checklist_collection_url(self) -> str:
        name=(self.checklist_list_name or "planner-checklist").strip().strip("/")
        base=(self.url or "").strip().rstrip("/")+"/"
        # strip work list suffix if url already points at a collection
        work=(self.list_name or "").strip().strip("/")
        if work and base.rstrip("/").endswith("/"+work):
            base=base.rstrip("/")[:-(len(work)+1)]+"/"
        if base.rstrip("/").endswith("/"+name):
            return base
        return base+urllib.parse.quote(name)+"/"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CaldavConfig:
        env = os.environ if env is None else env
        return cls(
            url=(env.get("BPS_CALDAV_URL") or "").strip() or None,
            username=(env.get("BPS_CALDAV_USER") or "").strip() or None,
            # Password kept exactly as provided (no stripping).
            password=env.get("BPS_CALDAV_PASSWORD") or None,
            list_name=(env.get("BPS_CALDAV_LIST") or "").strip() or None,
            checklist_list_name=(env.get("BPS_CALDAV_CHECKLIST_LIST") or "planner-checklist").strip(),
        )


def _urllib_transport(method, url, headers, body):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


def build_vtodo(
    day: date,
    task: dict,
    sequence: int = 0,
    created: str | None = None,
    now: datetime | None = None,
) -> str:
    """One VTODO calendar object for a Top Priorities task record."""
    item = task.get("item", "?")
    uid = task_uid(day, item)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    checked = bool(task.get("checked"))
    title = (task.get("text") or "").strip()  # OCR only, no generic/UID
    description = ""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//boox-planner-sync//CalDAV Tasks//EN",
        "BEGIN:VTODO",
        f"UID:{uid}",
        f"DTSTAMP:{stamp}",
        f"CREATED:{created or stamp}",
        f"LAST-MODIFIED:{stamp}",
        f"SEQUENCE:{sequence}",
        f"SUMMARY:{_escape(title)}",
        f"DESCRIPTION:{_escape(description)}",
        f"DUE;VALUE=DATE:{day.strftime('%Y%m%d')}",
        f"STATUS:{'COMPLETED' if checked else 'NEEDS-ACTION'}",
        f"PERCENT-COMPLETE:{100 if checked else 0}",
    ]
    if checked:
        lines.append(f"COMPLETED:{stamp}")
    lines += ["END:VTODO", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def build_checklist_vtodo(task, sequence=0, created=None, now=None) -> str:
    uid=task["task_uid"]; stamp=(now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    done=task.get("state")=="done"; prov=task.get("provenance") or {}
    prov_text=" ".join(f"{k}={v}" for k,v in sorted(prov.items()) if v is not None)
    lines=["BEGIN:VCALENDAR","VERSION:2.0",
      "PRODID:-//boox-planner-sync//Checklist Tasks//EN","BEGIN:VTODO",
      f"UID:{uid}",f"DTSTAMP:{stamp}",f"CREATED:{created or stamp}",
      f"LAST-MODIFIED:{stamp}",f"SEQUENCE:{sequence}",
      f"SUMMARY:{_escape(task.get('title') or 'Checklist task')}",
      "DESCRIPTION:",
      f"STATUS:{'COMPLETED' if done else 'NEEDS-ACTION'}",
      f"PERCENT-COMPLETE:{100 if done else 0}"]
    due=str(prov.get("date","")).replace("-","")
    if len(due)==8: lines.append(f"DUE;VALUE=DATE:{due}")
    if done:
        comp=str(task.get("completed_at") or "")
        try:
            cdt=datetime.fromisoformat(comp.replace("Z","+00:00"))
            lines.append(f"COMPLETED:{cdt.strftime('%Y%m%dT%H%M%SZ')}")
        except ValueError:
            lines.append(f"COMPLETED:{stamp}")
    lines+=["END:VTODO","END:VCALENDAR"]
    return "\r\n".join(_fold(l) for l in lines)+"\r\n"


def parse_checklist_vtodo(text: str) -> dict:
    """UID/title/state from a VTODO (manual-completion read-back)."""
    unfolded=re.sub(r"\r?\n[ \t]","",text)
    out={}
    for line in unfolded.splitlines():
        if ":" not in line: continue
        k,v=line.split(":",1); k=k.split(";")[0].strip().upper()
        if k in ("UID","SUMMARY","STATUS","COMPLETED"):
            out[k.lower()]=v.strip().replace("\\,",",").replace("\\;",";")
    out["state"]="done" if out.get("status")=="COMPLETED" else "open"
    return out


class CaldavClient:
    def __init__(self, config: CaldavConfig, transport: Transport | None = None):
        self.config = config
        self.transport = transport or _urllib_transport
        self._collection_ready = False
        self._checklist_collection_ready = False

    def _headers(self, content_type: str | None = None) -> dict:
        token = base64.b64encode(f"{self.config.username}:{self.config.password}".encode()).decode()
        headers = {"Authorization": f"Basic {token}"}
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _call(
        self, method: str, url: str, body: bytes | None = None, content_type: str | None = None
    ) -> tuple[int, bytes]:
        if not self.config.enabled:
            raise CaldavError(
                "CalDAV adapter is off: set BPS_CALDAV_URL, BPS_CALDAV_USER and BPS_CALDAV_PASSWORD"
            )
        status, _headers, raw = self.transport(method, url, self._headers(content_type), body)
        return status, raw or b""

    def collection_url(self) -> str:
        return self.config.collection_url

    def resource_url(self, uid: str) -> str:
        return self.collection_url() + urllib.parse.quote(uid, safe="@.-_") + ".ics"

    def check_collection(self) -> bool:
        """True if the collection exists (PROPFIND Depth: 0)."""
        status, _raw = self._call(
            "PROPFIND",
            self.collection_url(),
            _PROPFIND_BODY.encode(),
            "application/xml; charset=utf-8",
        )
        if status in (200, 207):
            return True
        if status == 404:
            return False
        raise CaldavError(f"CalDAV PROPFIND failed: HTTP {status}", status)

    def ensure_collection(self) -> None:
        """Create the task-list collection (VTODO) if it is missing."""
        if self._collection_ready:
            return
        if not self.check_collection():
            name = self.config.list_name or "Planner"
            body = _MKCALENDAR_BODY.format(name=_xml_escape(name)).encode()
            status, _raw = self._call(
                "MKCALENDAR",
                self.collection_url(),
                body,
                "application/xml; charset=utf-8",
            )
            # 201 created; 405/409 = already there (race / server quirk).
            if status not in (200, 201, 204, 405, 409):
                raise CaldavError(
                    f"CalDAV MKCALENDAR failed: HTTP {status} "
                    "(create the task list on the server, or check "
                    "BPS_CALDAV_URL/BPS_CALDAV_LIST)",
                    status,
                )
        self._collection_ready = True

    def upsert_task(self, day: date, task: dict) -> str:
        """PUT the VTODO over its deterministic resource; returns UID."""
        if not (task.get("text") or "").strip():
            return ""  # no OCR text, no generic task
        uid = task_uid(day, task.get("item", "?"))
        url = self.resource_url(uid)
        self.ensure_collection()
        sequence, created = 0, None
        status, raw = self._call("GET", url)
        if status == 200:
            text = raw.decode(errors="replace")
            match = _SEQUENCE_RE.search(text)
            if match:
                sequence = int(match.group(1)) + 1
            match = _CREATED_RE.search(text)
            if match:
                created = match.group(1)
        elif status not in (404, 410):
            raise CaldavError(f"CalDAV GET failed: HTTP {status}", status)
        body = build_vtodo(day, task, sequence=sequence, created=created).encode()
        status, _raw = self._call("PUT", url, body, "text/calendar; charset=utf-8")
        if status not in (200, 201, 204):
            raise CaldavError(f"CalDAV PUT failed: HTTP {status}", status)
        return uid

    def checklist_collection_url(self): return self.config.checklist_collection_url
    def checklist_resource_url(self, uid):
        return self.checklist_collection_url()+urllib.parse.quote(uid,safe="@.-_")+".ics"
    def ensure_checklist_collection(self):
        if self._checklist_collection_ready: return
        status,_=self._call("PROPFIND",self.checklist_collection_url(),
            _PROPFIND_BODY.encode(),"application/xml; charset=utf-8")
        if status not in (200,207):
            name=self.config.checklist_list_name or "planner-checklist"
            status,_=self._call("MKCALENDAR",self.checklist_collection_url(),
                _MKCALENDAR_BODY.format(name=_xml_escape(name)).encode(),
                "application/xml; charset=utf-8")
            if status not in (200,201,204,405,409):
                raise CaldavError(f"CalDAV checklist MKCALENDAR failed: HTTP {status}",status)
        self._checklist_collection_ready=True
    def get_checklist_task(self, uid):
        status,raw=self._call("GET",self.checklist_resource_url(uid))
        if status==200: return parse_checklist_vtodo(raw.decode(errors="replace"))
        if status in (404,410): return None
        raise CaldavError(f"CalDAV checklist GET failed: HTTP {status}",status)
    def upsert_checklist_task(self, task):
        """Upsert; server COMPLETED (manual, OQ-8) wins over open."""
        uid=task["task_uid"]; url=self.checklist_resource_url(uid)
        self.ensure_checklist_collection()
        sequence,created=0,None
        status,raw=self._call("GET",url)
        if status==200:
            text=raw.decode(errors="replace")
            m=_SEQUENCE_RE.search(text)
            if m: sequence=int(m.group(1))+1
            m=_CREATED_RE.search(text)
            if m: created=m.group(1)
            if parse_checklist_vtodo(text)["state"]=="done" and task.get("state")!="done":
                task=dict(task); task["state"]="done"
                task["completed_at"]=task.get("completed_at") or datetime.now(UTC).isoformat()
        elif status not in (404,410):
            raise CaldavError(f"CalDAV checklist GET failed: HTTP {status}",status)
        status,_=self._call("PUT",url,build_checklist_vtodo(task,sequence,created).encode(),
                            "text/calendar; charset=utf-8")
        if status not in (200,201,204):
            raise CaldavError(f"CalDAV checklist PUT failed: HTTP {status}",status)
        return task

    def delete_checklist_task(self, task_uid) -> bool:
        """DELETE a checklist VTODO by uid (duplicate suppression);
        absent is success."""
        url = self.checklist_resource_url(task_uid)
        status, _raw = self._call("DELETE", url)
        if status in (200, 202, 204):
            return True
        if status in (404, 410):
            return False
        raise CaldavError(f"CalDAV DELETE failed: HTTP {status}", status)

    def delete_task(self, day: date, item) -> bool:
        """DELETE the task's VTODO; absent is success (route moved)."""
        url = self.resource_url(task_uid(day, item))
        status, _raw = self._call("DELETE", url)
        if status in (200, 202, 204):
            return True
        if status in (404, 410):
            return False
        raise CaldavError(f"CalDAV DELETE failed: HTTP {status}", status)


def _xml_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _routes_of(obj) -> list[str]:
    routes = getattr(obj, "routes", None)
    if routes:
        return list(routes)
    route = getattr(obj, "route", None)
    return [route] if route else ["personal"]  # unrouted means personal


def _day_payloads(days) -> list[dict]:
    """Serializable work-task payloads: work tasks + work task cancels.

    Event cancellations are not CalDAV's job (email/Google/Graph
    carry those); only kind == "task" route moves delete here.
    """
    payloads = []
    for day in days or []:
        if getattr(day, "skipped_erasure", False):
            continue
        tasks = [
            dict(task) for task in day.tasks if "work" in (task.get("routes") or _routes_of(day))
        ]
        cancellations = [
            c
            for c in (getattr(day, "cancellations", None) or [])
            if c.get("route") == "work" and c.get("kind") == "task"
        ]
        if not tasks and not cancellations:
            continue
        payloads.append(
            {
                "date": day.date.isoformat(),
                "key": day.date.isoformat(),
                "routes": ["work"],
                "tasks": tasks,
                "cancellations": cancellations,
            }
        )
    return payloads


def has_work_tasks(day) -> bool:
    """Whether *day* needs CalDAV delivery (outbox requirement gate)."""
    return bool(_day_payloads([day]))


def sync_payloads(client: CaldavClient, payloads: list[dict]) -> int:
    count = 0
    for payload in payloads:
        for cancel in payload.get("cancellations", []):
            client.delete_task(date.fromisoformat(cancel["date"]), cancel["item"])
            count += 1
        day = date.fromisoformat(payload["date"])
        for task in payload.get("tasks", []):
            if client.upsert_task(day, task):
                count += 1
    return count


def _queue_payload(state, payload: dict) -> None:
    queue = state.data.setdefault("pending_caldav", [])
    identity = payload.get("key") or payload.get("date")
    attempts = payload.get("attempts", 0)
    kept = []
    for record in queue:
        if identity and (record.get("key") or record.get("date")) == identity:
            attempts = max(attempts, record.get("attempts", 0))
        else:
            kept.append(record)
    kept.append({**payload, "attempts": attempts + 1})
    state.data["pending_caldav"] = kept


def _sync_or_queue_detailed(config, payloads, state, client) -> tuple[int, set[str]]:
    delivered_dates: set[str] = set()
    count = 0
    if not payloads:
        return count, delivered_dates
    caldav = client or CaldavClient(config)
    for payload in payloads:
        try:
            count += sync_payloads(caldav, [payload])
            if payload.get("date"):
                delivered_dates.add(payload["date"])
        except Exception as exc:  # never fail the poll; retry next poll
            print(f"caldav sync failed, queued for retry: {exc}", file=sys.stderr)
            if state is not None:
                _queue_payload(state, payload)
    return count, delivered_dates


def sync_caldav(config, days, state=None, client=None) -> int:
    """Best-effort work-task sync; failures queue in pending_caldav."""
    if config is None or not config.enabled:
        return 0
    return _sync_or_queue_detailed(config, _day_payloads(days), state, client)[0]


def sync_caldav_detailed(config, days, state=None, client=None) -> set[str]:
    """Delivered day ISO dates (whole task payload succeeded)."""
    if config is None or not config.enabled:
        return set()
    return _sync_or_queue_detailed(config, _day_payloads(days), state, client)[1]


def retry_pending_caldav(config, state, client=None) -> int:
    """Replay state['pending_caldav']; still-failing payloads re-queue."""
    if config is None or not config.enabled or state is None:
        return 0
    pending = state.data.get("pending_caldav") or []
    if not pending:
        return 0
    state.data["pending_caldav"] = []
    return _sync_or_queue_detailed(config, pending, state, client)[0]

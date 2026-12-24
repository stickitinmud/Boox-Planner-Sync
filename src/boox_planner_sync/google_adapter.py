"""Google Calendar + Google Tasks adapter (optional, off by default).

Off unless BPS_GOOGLE_TOKEN_FILE points at an OAuth token JSON file:
{"access_token": ..., "refresh_token": ..., "client_id": ...,
 "client_secret": ..., "expiry": "2026-...Z"} (the shape google-auth
writes). An expired/missing access token is refreshed against
https://oauth2.googleapis.com/token and written back. No Google SDK
dependency: plain HTTPS JSON via urllib, transport injectable for tests.

Route moves: when a day's routing glyph changes (circled-X added or
erased), the payload carries cancellations for the personal route and
the same deterministic UIDs are deleted here while the work adapter
creates its copies -- and vice versa. Task copies move the same way.

Calendar: events go to ONE separate calendar, resolved by exact name
(BPS_GOOGLE_CALENDAR_NAME, default "ONYX Calendar") or explicit
BPS_GOOGLE_CALENDAR_ID -- never silently to primary. Every event is
tagged [boox-planner-sync], carries its planner UID in the description
and in private extended properties, and gets a deterministic Google
event id derived from the UID, so revisions upsert the same event.
`google-cleanup` deletes only events carrying that tag/property.

Tasks: Top Priorities records upsert into one task list
(BPS_GOOGLE_TASKS_LIST name or id; default list when unset), deduped
by a marker line in the task notes, checked tasks completed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .ics import PROJECT_TAG

CAL_BASE = "https://www.googleapis.com/calendar/v3"
TASKS_BASE = "https://tasks.googleapis.com/tasks/v1"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TAG_PROPERTY = "booxPlannerSync"

# transport(method, url, headers, json_body|None) -> (status, parsed_json)
Transport = Callable[[str, str, dict, dict | None], tuple[int, dict]]


class GoogleError(RuntimeError):
    pass


@dataclass
class GoogleConfig:
    token_file: str | None = None
    calendar_id: str | None = None
    calendar_name: str = "ONYX Calendar"
    tasks_list: str | None = None
    checklist_tasks_list: str = "planner-checklist"  # BPS_GOOGLE_CHECKLIST_LIST
    timezone: str = "UTC"

    @property
    def enabled(self) -> bool:
        return bool(self.token_file)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GoogleConfig:
        env = os.environ if env is None else env
        return cls(
            token_file=env.get("BPS_GOOGLE_TOKEN_FILE") or None,
            calendar_id=env.get("BPS_GOOGLE_CALENDAR_ID") or None,
            calendar_name=env.get("BPS_GOOGLE_CALENDAR_NAME") or "ONYX Calendar",
            tasks_list=env.get("BPS_GOOGLE_TASKS_LIST") or None,
            checklist_tasks_list=(env.get("BPS_GOOGLE_CHECKLIST_LIST") or "planner-checklist").strip(),
            timezone=env.get("BPS_GOOGLE_TIMEZONE") or "UTC",
        )


def _urllib_transport(method, url, headers, body):
    data = None
    headers = dict(headers)
    if body is not None:
        if "_form" in body:  # token refresh is form-encoded
            data = urllib.parse.urlencode(body["_form"]).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else {}
        except ValueError:
            return exc.code, {"error": raw.decode(errors="replace")[:500]}


def google_event_id(uid: str) -> str:
    """Deterministic Google event id from a planner UID.

    Google ids allow [a-v0-9], 5-1024 chars; hex digest fits."""
    return "bps" + hashlib.sha256(uid.encode()).hexdigest()


def parse_ics_events(text: str) -> list[dict]:
    """Minimal VEVENT parser for our own ICS (unfold, split props)."""
    unfolded = text.replace("\r\n ", "").replace("\n ", "")
    events, current = [], None
    for line in unfolded.splitlines():
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT" and current is not None:
            events.append(current)
            current = None
        elif current is not None and ":" in line:
            name_params, value = line.split(":", 1)
            name = name_params.split(";")[0]
            current[name] = value.replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";")
            if "VALUE=DATE" in name_params:
                current[name + "_IS_DATE"] = "1"
    return events


class GoogleClient:
    def __init__(self, config: GoogleConfig, transport: Transport | None = None):
        self.config = config
        self.transport = transport or _urllib_transport
        self._calendar_id: str | None = config.calendar_id
        self._tasks_list_id: str | None = None
        self._checklist_tasks_list_id: str | None = None
        self._checklist_cache: list | None = None

    # -- auth ---------------------------------------------------------
    def _access_token(self) -> str:
        path = Path(self.config.token_file)
        try:
            token = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise GoogleError(f"cannot read BPS_GOOGLE_TOKEN_FILE: {exc}") from None
        expiry = token.get("expiry") or token.get("expires_at")
        expired = True
        if token.get("access_token") and expiry:
            try:
                exp = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                expired = exp <= datetime.now(UTC) + timedelta(seconds=60)
            except ValueError:
                expired = True
        elif token.get("access_token") and not expiry:
            expired = False
        if not expired:
            return token["access_token"]
        if not (token.get("refresh_token") and token.get("client_id")):
            raise GoogleError(
                "Google access token expired and token file lacks "
                "refresh_token/client_id to refresh it"
            )
        status, body = self.transport(
            "POST",
            TOKEN_URL,
            {},
            {
                "_form": {
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                    "client_id": token["client_id"],
                    "client_secret": token.get("client_secret", ""),
                }
            },
        )
        if status != 200 or not body.get("access_token"):
            raise GoogleError(f"Google token refresh failed: HTTP {status}")
        token["access_token"] = body["access_token"]
        if body.get("expires_in"):
            token["expiry"] = (
                datetime.now(UTC) + timedelta(seconds=int(body["expires_in"]))
            ).isoformat()
        try:
            path.write_text(json.dumps(token, indent=1))
            path.chmod(0o600)
        except OSError:
            pass  # refreshed token still usable this run
        return token["access_token"]

    def _call(self, method: str, url: str, body: dict | None = None) -> dict:
        status, parsed = self.transport(
            method, url, {"Authorization": f"Bearer {self._access_token()}"}, body
        )
        if status >= 400:
            msg = parsed.get("error", {})
            detail = msg.get("message") if isinstance(msg, dict) else str(msg)
            raise GoogleError(f"Google API {method} failed: HTTP {status} {detail or ''}".strip())
        return parsed

    # -- calendar -------------------------------------------------------
    def calendar_id(self) -> str:
        if self._calendar_id:
            return self._calendar_id
        data = self._call("GET", f"{CAL_BASE}/users/me/calendarList?maxResults=250")
        for item in data.get("items", []):
            if item.get("summary") == self.config.calendar_name:
                self._calendar_id = item["id"]
                return self._calendar_id
        raise GoogleError(
            f"calendar named {self.config.calendar_name!r} not found; "
            "create it or set BPS_GOOGLE_CALENDAR_ID"
        )

    def find_existing_event(self, uid: str, body: dict) -> dict | None:
        """Existing ONYX-calendar copy of this event, if any.

        The deterministic-id upsert dedupes our own copies, but an
        emailed invite accepted into the same calendar (or a manual
        copy) carries a different Google id -- creating ours beside
        it duplicates the bracket block. Look up the event window
        and match by planner UID (extended property / iCalUID /
        description tag) or by exact bracket time + tagged summary.
        """
        start = body.get("start") or {}
        end = body.get("end") or {}
        if "date" in start:
            day = date.fromisoformat(start["date"])
            time_min = f"{day - timedelta(days=1)}T00:00:00Z"
            time_max = f"{day + timedelta(days=2)}T00:00:00Z"
        else:
            start_dt = datetime.fromisoformat(start["dateTime"])
            end_dt = datetime.fromisoformat(end["dateTime"])
            time_min = (start_dt - timedelta(hours=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
            time_max = (end_dt + timedelta(hours=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cal = urllib.parse.quote(self.calendar_id(), safe="")
        params = {
            "timeMin": time_min,
            "timeMax": time_max,
            "singleEvents": "true",
            "maxResults": "250",
        }
        data = self._call(
            "GET", f"{CAL_BASE}/calendars/{cal}/events?" + urllib.parse.urlencode(params)
        )
        for item in data.get("items", []):
            if item.get("status") == "cancelled":
                continue
            props = (item.get("extendedProperties") or {}).get("private") or {}
            text = f"{item.get('summary', '')}\n{item.get('description', '')}"
            if (
                props.get("plannerUid") == uid
                or item.get("iCalUID") == uid
                or f"UID: {uid}" in text
            ):
                return item
            # Exact bracket time + same tagged summary: same block,
            # however it got into the calendar.
            if (
                item.get("summary") == body.get("summary")
                and self._same_moment(item.get("start") or {}, start)
                and self._same_moment(item.get("end") or {}, end)
            ):
                return item
        return None

    @staticmethod
    def _same_moment(a: dict, b: dict) -> bool:
        if "date" in a or "date" in b:
            return a.get("date") == b.get("date")
        try:
            da = datetime.fromisoformat(str(a.get("dateTime", "")).replace("Z", "+00:00"))
            db = datetime.fromisoformat(str(b.get("dateTime", "")).replace("Z", "+00:00"))
        except ValueError:
            return False
        # Compare wall-clock components: planner times are floating
        # local, Google returns them with an offset.
        return da.replace(tzinfo=None) == db.replace(tzinfo=None)

    def upsert_event(self, ics_event: dict) -> str:
        uid = ics_event["UID"]
        summary = ics_event.get("SUMMARY", "Planner")
        if PROJECT_TAG not in summary:
            summary = f"{PROJECT_TAG} {summary}"
        body: dict = {
            "id": google_event_id(uid),
            "summary": summary,
            "description": ics_event.get("DESCRIPTION", ""),
            "extendedProperties": {"private": {TAG_PROPERTY: "1", "plannerUid": uid}},
        }
        for key, field in (("DTSTART", "start"), ("DTEND", "end")):
            raw = ics_event[key]
            if ics_event.get(key + "_IS_DATE") or len(raw) == 8:
                body[field] = {"date": f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"}
            else:  # floating local YYYYMMDDTHHMMSS -> configured timezone
                stamp = datetime.strptime(raw.rstrip("Z"), "%Y%m%dT%H%M%S")
                body[field] = {
                    "dateTime": stamp.isoformat(),
                    "timeZone": "UTC" if raw.endswith("Z") else self.config.timezone,
                }
        cal = urllib.parse.quote(self.calendar_id(), safe="")
        eid = body["id"]
        try:
            self._call("GET", f"{CAL_BASE}/calendars/{cal}/events/{eid}")
        except GoogleError as exc:
            if "404" not in str(exc) and "410" not in str(exc):
                raise
            existing = self.find_existing_event(uid, body)
            if existing is not None and existing.get("id"):
                # Adopt the copy already in the calendar (accepted
                # email invite / manual copy) instead of duplicating
                # the bracket block beside it.
                adopted = {**body, "id": existing["id"]}
                self._call("PUT", f"{CAL_BASE}/calendars/{cal}/events/{existing['id']}", adopted)
                return existing["id"]
            self._call("POST", f"{CAL_BASE}/calendars/{cal}/events", body)
            return eid
        self._call("PUT", f"{CAL_BASE}/calendars/{cal}/events/{eid}", body)
        return eid

    def delete_event(self, uid: str) -> bool:
        """Delete the deterministic event for *uid*; absent is success."""
        cal = urllib.parse.quote(self.calendar_id(), safe="")
        eid = google_event_id(uid)
        try:
            self._call("DELETE", f"{CAL_BASE}/calendars/{cal}/events/{eid}")
        except GoogleError as exc:
            if "404" not in str(exc) and "410" not in str(exc):
                raise
            # An adopted copy (accepted invite) has another id;
            # delete it by its planner UID tag.
            for item in self.tagged_events():
                props = (item.get("extendedProperties") or {}).get("private") or {}
                text = f"{item.get('summary', '')}\n{item.get('description', '')}"
                if props.get("plannerUid") == uid or f"UID: {uid}" in text:
                    self._call("DELETE", f"{CAL_BASE}/calendars/{cal}/events/{item['id']}")
                    return True
            return False
        return True

    def tagged_events(self) -> list[dict]:
        cal = urllib.parse.quote(self.calendar_id(), safe="")
        events, page_token = [], None
        while True:
            params = {
                "privateExtendedProperty": f"{TAG_PROPERTY}=1",
                "maxResults": "250",
                "singleEvents": "false",
            }
            if page_token:
                params["pageToken"] = page_token
            url = f"{CAL_BASE}/calendars/{cal}/events?" + urllib.parse.urlencode(params)
            data = self._call("GET", url)
            for item in data.get("items", []):
                props = item.get("extendedProperties", {}).get("private", {})
                text = f"{item.get('summary', '')}\n{item.get('description', '')}"
                if props.get(TAG_PROPERTY) == "1" or PROJECT_TAG in text:
                    events.append(item)
            page_token = data.get("nextPageToken")
            if not page_token:
                return events

    def cleanup(self, dry_run: bool = True) -> list[str]:
        """Delete ONLY tagged events on the target calendar."""
        cal = urllib.parse.quote(self.calendar_id(), safe="")
        removed = []
        for item in self.tagged_events():
            removed.append(item["id"])
            if not dry_run:
                self._call("DELETE", f"{CAL_BASE}/calendars/{cal}/events/{item['id']}")
        return removed

    # -- tasks ------------------------------------------------------------
    def tasks_list_id(self) -> str:
        if self._tasks_list_id:
            return self._tasks_list_id
        wanted = self.config.tasks_list
        if not wanted:
            self._tasks_list_id = "@default"
            return self._tasks_list_id
        data = self._call("GET", f"{TASKS_BASE}/users/@me/lists?maxResults=100")
        for item in data.get("items", []):
            if wanted in (item.get("id"), item.get("title")):
                self._tasks_list_id = item["id"]
                return self._tasks_list_id
        raise GoogleError(f"task list {wanted!r} not found")

    def checklist_tasks_list_id(self) -> str:
        if self._checklist_tasks_list_id: return self._checklist_tasks_list_id
        wanted=self.config.checklist_tasks_list
        data=self._call("GET",f"{TASKS_BASE}/users/@me/lists?maxResults=100")
        for item in data.get("items",[]):
            if wanted in (item.get("id"),item.get("title")):
                self._checklist_tasks_list_id=item["id"]; return item["id"]
        created=self._call("POST",f"{TASKS_BASE}/users/@me/lists",{"title":wanted})
        if not created.get("id"): raise GoogleError(f"could not create checklist list {wanted!r}")
        self._checklist_tasks_list_id=created["id"]; return created["id"]
    def _list_tasks(self, lst):
        """All tasks in a list, following pagination.

        Google Tasks returns one page (default 20) unless
        maxResults/pageToken are used. After the 2026-12-24
        flood the Boox-Planner list held far more than a page,
        so existing tasks (Jan 14 "123", "Task task task")
        fell off page 1: known-id and title+due lookup missed
        and upsert POSTed duplicates."""
        items, token = [], None
        while True:
            url=(f"{TASKS_BASE}/lists/{lst}/tasks?showCompleted=true"
                 f"&showHidden=true&maxResults=100")
            if token:
                url += "&pageToken=" + urllib.parse.quote(token, safe="")
            data=self._call("GET",url)
            items.extend(data.get("items") or [])
            token=data.get("nextPageToken")
            if not token:
                return items
    def list_checklist_tasks(self):
        if self._checklist_cache is not None:
            return self._checklist_cache
        lst=urllib.parse.quote(self.checklist_tasks_list_id(),safe="")
        self._checklist_cache=self._list_tasks(lst)
        return self._checklist_cache
    @staticmethod
    def _norm_title(text) -> str:
        """Whitespace/case-insensitive title key, mirroring
        checklist.normalize_task_title: "1 23" == "123" ==
        "1 2 3 " (2026-12-24 screenshot: exact-match here let
        whitespace variants survive as separate Google tasks
        and blocked duplicate healing)."""
        return "".join((text or "").casefold().split()).rstrip(".,;:!?")

    def _delete_duplicate_tasks(self, lst, items, keeper, title, due):
        """Delete normalized-title+due copies beyond *keeper* so
        duplicates already in Google heal on next sync."""
        for f in list(items):
            if f is keeper or f.get("id")==keeper.get("id"):
                continue
            if self._norm_title(f.get("title"))==self._norm_title(title) and \
                    (not due or (f.get("due") or "")[:10]==due[:10]):
                self._call("DELETE",
                           f"{TASKS_BASE}/lists/{lst}/tasks/{f['id']}")
                items.remove(f)
    def _find_task(self, items, title, due, known_id=None, legacy_marker=None):
        """Hidden dedupe: stored Google id first, then normalized
        title+due. Legacy UID-in-notes tasks are adopted (and
        their notes cleared on PATCH) so old flood entries heal
        instead of duplicating. No UID is ever written visibly."""
        if known_id:
            for f in items:
                if f.get("id")==known_id: return f
        if legacy_marker:
            for f in items:
                if legacy_marker in (f.get("notes") or ""): return f
        for f in items:
            if self._norm_title(f.get("title"))==self._norm_title(title) and (not due or (f.get("due") or "")[:10]==due[:10]):
                return f
        return None
    def upsert_checklist_task(self, task) -> str:
        title=(task.get("title") or "").strip()
        if not title: raise GoogleError("checklist task without OCR title not delivered")
        prov=task.get("provenance") or {}
        due=f"{prov['date']}T00:00:00.000Z" if prov.get("date") else None
        body={"title":title,"notes":"",
          "status":"completed" if task.get("state")=="done" else "needsAction"}
        if due: body["due"]=due
        lst=urllib.parse.quote(self.checklist_tasks_list_id(),safe="")
        items=self.list_checklist_tasks()
        # Plus-on-checkbox force-add: a deliberate duplicate.
        # Without a known Google id it must POST a new task, not
        # merge into the identical title+due original.
        if task.get("force_add") and not task.get("google_task_id"):
            created=self._call("POST",f"{TASKS_BASE}/lists/{lst}/tasks",body)
            if created.get("id"): items.append({**body,"id":created["id"]})
            return created.get("id","")
        found=self._find_task(items,title,due,task.get("google_task_id"),
                              f"UID: {task['task_uid']}")
        if found:
            self._call("PATCH",f"{TASKS_BASE}/lists/{lst}/tasks/{found['id']}",body)
            found.update(body)
            if not task.get("_preserve_duplicates"):
                self._delete_duplicate_tasks(lst,items,found,title,due)
            return found["id"]
        created=self._call("POST",f"{TASKS_BASE}/lists/{lst}/tasks",body)
        if created.get("id"): items.append({**body,"id":created["id"]})
        return created.get("id","")
    def delete_checklist_task(self, task_uid, title=None, google_task_id=None,
                              due=None) -> bool:
        lst=urllib.parse.quote(self.checklist_tasks_list_id(),safe="")
        items=self.list_checklist_tasks()
        found=self._find_task(items,title or "",due,google_task_id,
                              f"UID: {task_uid}")
        if not found: return False
        self._call("DELETE",f"{TASKS_BASE}/lists/{lst}/tasks/{found['id']}")
        items.remove(found); return True

    def upsert_task(self, day: date, task: dict) -> str:
        title=(task.get("text") or "").strip()
        if not title: return ""  # no OCR text, no generic task
        due=f"{day.isoformat()}T00:00:00.000Z"
        body={"title":title,"notes":"","due":due,
              "status":"completed" if task.get("checked") else "needsAction"}
        lst=urllib.parse.quote(self.tasks_list_id(),safe="")
        items=self._list_tasks(lst)
        legacy=f"UID: planner-{day.isoformat()}-task-{task.get('item','?')}@boox-planner-sync"
        found=self._find_task(items,title,due,task.get("google_task_id"),legacy)
        if found:
            self._call("PATCH",f"{TASKS_BASE}/lists/{lst}/tasks/{found['id']}",body)
            found.update(body)
            self._delete_duplicate_tasks(lst,items,found,title,due)
            return found["id"]
        created=self._call("POST",f"{TASKS_BASE}/lists/{lst}/tasks",body)
        return created.get("id","")

    def delete_task(self, day: date, item, title=None) -> bool:
        lst=urllib.parse.quote(self.tasks_list_id(),safe="")
        legacy=f"UID: planner-{day.isoformat()}-task-{item}@boox-planner-sync"
        found=self._find_task(self._list_tasks(lst),title or "",day.isoformat(),None,legacy)
        if not found: return False
        self._call("DELETE",f"{TASKS_BASE}/lists/{lst}/tasks/{found['id']}")
        return True


def _day_payloads(days, pages) -> list[dict]:
    """Serializable sync payloads (ICS texts + tasks) for queueing."""
    payloads = []
    for day in days:
        if getattr(day, "skipped_erasure", False):
            continue
        # Google is the personal route. A payload is needed when the
        # event is personal, any task is personal-routed, or a route
        # move away from personal must delete the copies here.
        event_personal = "personal" in (getattr(day, "routes", None) or ["personal"])
        tasks = [
            t
            for t in day.tasks
            if "personal" in (t.get("routes") or getattr(day, "routes", None) or ["personal"])
        ]
        cancellations = [
            c for c in (getattr(day, "cancellations", None) or []) if c.get("route") == "personal"
        ]
        if not event_personal and not tasks and not cancellations:
            continue
        ics_texts = []
        if event_personal:
            per_bracket = getattr(day, "timed_ics_routes", None) or {}
            timed = [
                t
                for t in day.timed_ics_paths
                if not per_bracket or "personal" in (per_bracket.get(Path(t).name) or [])
            ]
            route_ics = (getattr(day, "route_ics_paths", None) or {}).get("personal")
            for path in [route_ics or day.ics_path, *timed]:
                if path is not None and Path(path).exists():
                    ics_texts.append(Path(path).read_text())
        payloads.append(
            {
                "date": day.date.isoformat(),
                "ics": ics_texts,
                "tasks": tasks,
                "cancellations": cancellations,
            }
        )
    for page in pages or []:
        page_ics = list(page.range_ics_paths) + list(getattr(page, "entry_ics_paths", []) or [])
        ics_texts = [Path(p).read_text() for p in page_ics if Path(p).exists()]
        if ics_texts:
            payloads.append(
                {"date": None, "ics": ics_texts, "tasks": [], "key": f"page-{page.page + 1}"}
            )
    return payloads


def sync_payloads(client: GoogleClient, payloads: list[dict]) -> int:
    count = 0
    for payload in payloads:
        # Deletions first: a moved UID must not be recreated then removed.
        for cancel in payload.get("cancellations", []):
            if cancel.get("kind") == "task":
                client.delete_task(date.fromisoformat(cancel["date"]), cancel["item"])
            else:
                client.delete_event(cancel["uid"])
            count += 1
        for text in payload.get("ics", []):
            for event in parse_ics_events(text):
                client.upsert_event(event)
                count += 1
        if payload.get("date"):
            day = date.fromisoformat(payload["date"])
            for task in payload.get("tasks", []):
                if client.upsert_task(day, task):
                    count += 1
    return count


def sync_google(config, days, pages=None, state=None, client=None) -> int:
    """Best-effort sync; failures queue in state['pending_google']."""
    if config is None or not config.enabled:
        return 0
    payloads = _day_payloads(days, pages)
    return _sync_or_queue(config, payloads, state, client)


def retry_pending_google(config, state, client=None) -> int:
    if config is None or not config.enabled or state is None:
        return 0
    pending = state.data.get("pending_google") or []
    if not pending:
        return 0
    state.data["pending_google"] = []
    return _sync_or_queue(config, pending, state, client)


def _sync_or_queue(config, payloads, state, client) -> int:
    return _sync_or_queue_detailed(config, payloads, state, client)[0]


def _sync_or_queue_detailed(config, payloads, state, client):
    """Per-payload delivery: successes are not re-queued with failures."""
    delivered_dates: set[str] = set()
    delivered_pages: set[str] = set()
    count = 0
    google = client or GoogleClient(config)
    for payload in payloads:
        try:
            count += sync_payloads(google, [payload])
            if payload.get("date"):
                delivered_dates.add(payload["date"])
            if payload.get("key"):
                delivered_pages.add(payload["key"])
        except Exception as exc:
            print(f"google sync failed, queued for retry: {exc}", file=sys.stderr)
            if state is not None:
                queue = state.data.setdefault("pending_google", [])
                queue.append({**payload, "attempts": payload.get("attempts", 0) + 1})
    return count, delivered_dates, delivered_pages


def sync_google_detailed(config, days, pages=None, state=None, client=None):
    """Returns (count, delivered_day_dates, delivered_page_keys)."""
    if config is None or not config.enabled:
        return 0, set(), set()
    return _sync_or_queue_detailed(config, _day_payloads(days, pages), state, client)


KEEP_BASE = "https://keep.googleapis.com/v1"


def sync_keep_notes(config, pages, state=None, client=None) -> int:
    """Untied notes -> Google Keep, ONLY when BPS_KEEP_ENABLED=1.

    Research (2026-12): Keep API is Google Workspace enterprise only,
    domain-wide delegation, not available to personal Gmail accounts,
    and notes cannot be edited (create/delete only). So this is off
    by default; untied notes stay on the WebDAV server regardless.
    """
    import os

    if os.environ.get("BPS_KEEP_ENABLED") not in ("1", "true", "yes"):
        return 0
    if config is None or not config.enabled:
        return 0
    google = client or GoogleClient(config)
    delivered = set()
    if state is not None:
        delivered = set(state.data.setdefault("keep_delivered", []))
    count = 0
    for page in pages or []:
        if page.kind not in ("note", "notes-index"):
            continue
        if "personal" not in (getattr(page, "routes", None) or ["personal"]):
            continue
        key = f"note-page-{page.page + 1}"
        if key in delivered:
            continue
        title = f"{PROJECT_TAG} Planner note page {page.page + 1}"
        body = {
            "title": title,
            "body": {
                "text": {
                    "text": f"{title}\nExtract stays on server: "
                    f"{page.extract_path.name if page.extract_path else ''}"
                }
            },
        }
        try:
            google._call("POST", f"{KEEP_BASE}/notes", body)
            delivered.add(key)
            count += 1
        except Exception as exc:
            print(f"keep note failed (stays on server): {exc}", file=sys.stderr)
    if state is not None:
        state.data["keep_delivered"] = sorted(delivered)
    return count

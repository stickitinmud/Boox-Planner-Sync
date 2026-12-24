"""Microsoft Graph work adapter (optional, off by default).

Off unless BPS_GRAPH_TOKEN_FILE points at an OAuth token JSON file:
{"access_token": ..., "refresh_token": ..., "client_id": ...,
 "tenant": ..., "expiry": "2026-...Z"} (aliases access/refresh/
tenant_id/expires_at are accepted; client_secret and scope are used
when present). An expired/missing access token - or a 401 from Graph -
is refreshed against
https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token and the
rotated tokens are written back. Delegated scopes needed:
Mail.Send, Calendars.ReadWrite, Tasks.ReadWrite, Notes.Create,
offline_access. Create the token with `boox-planner-sync graph-auth`
(device-code flow, see graph_auth.py). Work-route email is then sent
via Graph sendMail instead of Exchange SMTP (email_delivery.py).
No Microsoft SDK dependency: plain HTTPS via urllib, transport
injectable for tests, same shape as google_adapter:
transport(method, url, headers, body) -> (status, parsed_json), where
body is a JSON dict, {"_form": {...}} for the token refresh, or
{"_html": "..."} for a OneNote page.

This is the WORK route only, mirroring google_adapter as the personal
route: sync_graph takes days/pages whose routes include "work" and
nothing else (no route recorded means personal, never work). Route
moves carry cancellations: adding the circled-X deletes the personal
copies and creates work copies here; erasing it deletes the work
copies here (events and To Do tasks, same deterministic UIDs) while
Google recreates the personal ones. Reflect content reaches work
only when the circled-X is drawn on the reflect page itself (the
pipeline encodes that in routes/work_kinds); a day-level glyph alone
never sends reflect to work.

Calendar: events go to ONE separate calendar, resolved by exact name
(BPS_GRAPH_CALENDAR_NAME, default "Planner") or explicit
BPS_GRAPH_CALENDAR_ID - never silently to the primary/default
calendar; a missing or ambiguous name is an error. Every event is
tagged [boox-planner-sync] in subject and description and carries
its planner UID as iCalUId (plus a deterministic transactionId), so
revisions upsert the same event. Existing events are matched by
iCalUId, falling back to the UID tag line in the body in case the
server rewrote iCalUId.

Tasks: Top Priorities records upsert into one Microsoft To Do list
(BPS_GRAPH_TASKS_LIST name or id; the well-known default list when
unset - a configured name that is not found is an error, never a
silent fallback), deduped by a marker line in the task body, checked
tasks completed.

OneNote: untied note/notes-index pages routed work become pages in
one section (BPS_GRAPH_ONENOTE_SECTION_ID, BPS_GRAPH_ONENOTE_SECTION_
NAME, or BPS_GRAPH_ONENOTE_SECTION as id-or-name). OneNote pages
cannot be upserted by marker through Graph, so create_note dedupes
against a caller-owned set of delivered markers (persisted by
sync_graph in state["graph_onenote_delivered"]).

Failures never fail the poll: the payload queues in
state["pending_graph"] and retry_pending_graph replays it.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .google_adapter import parse_ics_events
from .ics import PROJECT_TAG, tag_line
from .routing import NEVER_WORK_KINDS

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
NOTE_KINDS = ("note", "notes-index")
DELIVERED_NOTES_KEY = "graph_onenote_delivered"

# transport(method, url, headers, body|None) -> (status, parsed_json)
Transport = Callable[[str, str, dict, dict | None], tuple[int, dict]]

_UID_TAG_RE = re.compile(r"\[boox-planner-sync\] UID: ([A-Za-z0-9._%+\-@]+)")


class GraphError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class GraphConfig:
    token_file: str | None = None
    calendar_name: str = "Planner"
    calendar_id: str | None = None  # explicit id overrides name lookup
    tasks_list_name: str | None = None  # name or id; None = default list
    onenote_section_id: str | None = None
    onenote_section_name: str | None = None
    onenote_section: str | None = None  # id-or-name, BPS_GRAPH_ONENOTE_SECTION
    timezone: str = "UTC"
    tenant: str | None = None  # overrides the token file's tenant

    @property
    def enabled(self) -> bool:
        return bool(self.token_file)

    @property
    def tasks_list(self) -> str | None:
        return self.tasks_list_name

    @tasks_list.setter
    def tasks_list(self, value: str | None) -> None:
        self.tasks_list_name = value

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GraphConfig:
        env = os.environ if env is None else env

        def get(*names: str) -> str | None:
            for name in names:
                if env.get(name):
                    return env[name]
            return None

        return cls(
            token_file=get("BPS_GRAPH_TOKEN_FILE"),
            calendar_name=get("BPS_GRAPH_CALENDAR_NAME") or "Planner",
            calendar_id=get("BPS_GRAPH_CALENDAR_ID"),
            tasks_list_name=get("BPS_GRAPH_TASKS_LIST_NAME", "BPS_GRAPH_TASKS_LIST"),
            onenote_section_id=get("BPS_GRAPH_ONENOTE_SECTION_ID"),
            onenote_section_name=get("BPS_GRAPH_ONENOTE_SECTION_NAME"),
            onenote_section=get("BPS_GRAPH_ONENOTE_SECTION"),
            timezone=get("BPS_GRAPH_TIMEZONE") or "UTC",
            tenant=get("BPS_GRAPH_TENANT", "BPS_GRAPH_TENANT_ID"),
        )


def _urllib_transport(method, url, headers, body):
    data = None
    headers = dict(headers)
    if body is not None:
        if "_form" in body:  # token refresh is form-encoded
            data = urllib.parse.urlencode(body["_form"]).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif "_html" in body:  # OneNote page creation is raw HTML
            data = body["_html"].encode()
            headers["Content-Type"] = "text/html"
        elif "_raw" in body:
            data = body["_raw"].encode() if isinstance(body["_raw"], str) else body["_raw"]
            headers["Content-Type"] = body.get("_content_type", "application/octet-stream")
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, _parse_body(raw)
    except urllib.error.HTTPError as exc:
        return exc.code, _parse_body(exc.read())


def _parse_body(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"error": raw.decode(errors="replace")[:500]}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _error_detail(parsed: dict) -> str:
    msg = parsed.get("error", {})
    if isinstance(msg, dict):
        return " ".join(str(msg[k]) for k in ("code", "message") if msg.get(k))
    return str(msg) if msg else ""


def _tagged(text: str) -> str:
    return text if PROJECT_TAG in text else f"{PROJECT_TAG} {text}"


def _body_text(item: dict) -> str:
    body = item.get("body") or {}
    return body.get("content") or "" if isinstance(body, dict) else ""


def _marker_uid(text: str) -> str | None:
    match = _UID_TAG_RE.search(text or "")
    return match.group(1) if match else None


class GraphClient:
    def __init__(self, config: GraphConfig, transport: Transport | None = None):
        self.config = config
        self.transport = transport or _urllib_transport
        self._calendar_id: str | None = config.calendar_id
        self._tasks_list_id: str | None = None
        self._section_id: str | None = config.onenote_section_id
        self._event_index: dict[str, str] | None = None  # planner UID -> event id
        self._task_index: dict[str, str] | None = None  # marker UID -> task id

    # -- auth ---------------------------------------------------------
    def _access_token(self, force_refresh: bool = False) -> str:
        if not self.config.token_file:
            raise GraphError("Graph adapter is off: BPS_GRAPH_TOKEN_FILE is not set")
        path = Path(self.config.token_file)
        try:
            token = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise GraphError(f"cannot read BPS_GRAPH_TOKEN_FILE: {exc}") from None
        if not isinstance(token, dict):
            raise GraphError("BPS_GRAPH_TOKEN_FILE must contain a JSON object")
        access = token.get("access_token") or token.get("access")
        expiry = token.get("expiry") or token.get("expires_at") or token.get("expires_on")
        expired = True
        if access and expiry:
            try:
                if isinstance(expiry, (int, float)):
                    exp = datetime.fromtimestamp(expiry, UTC)
                else:
                    exp = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                    if exp.tzinfo is None:
                        exp = exp.replace(tzinfo=UTC)
                expired = exp <= datetime.now(UTC) + timedelta(seconds=60)
            except (ValueError, OverflowError, OSError):
                expired = True
        elif access and not expiry:
            expired = False
        if access and not expired and not force_refresh:
            return access
        refresh = token.get("refresh_token") or token.get("refresh")
        tenant = (
            self.config.tenant
            or token.get("tenant")
            or token.get("tenant_id")
            or token.get("tenantId")
        )
        missing = [
            name
            for name, value in (
                ("refresh_token", refresh),
                ("client_id", token.get("client_id")),
                ("tenant", tenant),
            )
            if not value
        ]
        if missing:
            raise GraphError(
                "Graph access token expired and token file lacks "
                + "/".join(missing)
                + " to refresh it"
            )
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": token["client_id"],
        }
        scope = token.get("scope") or token.get("scopes")
        if scope:
            form["scope"] = " ".join(scope) if isinstance(scope, list) else str(scope)
        if token.get("client_secret"):
            form["client_secret"] = token["client_secret"]
        url = TOKEN_URL.format(tenant=urllib.parse.quote(str(tenant), safe=""))
        status, body = self.transport("POST", url, {}, {"_form": form})
        if status != 200 or not body.get("access_token"):
            detail = body.get("error") or ""
            raise GraphError(f"Graph token refresh failed: HTTP {status} {detail}".strip(), status)
        token["access_token"] = body["access_token"]
        if body.get("refresh_token"):  # Microsoft rotates refresh tokens
            token["refresh_token"] = body["refresh_token"]
        if body.get("expires_in"):
            token["expiry"] = (
                datetime.now(UTC) + timedelta(seconds=int(body["expires_in"]))
            ).isoformat()
        self._write_token(path, token)
        return token["access_token"]

    @staticmethod
    def _write_token(path: Path, token: dict) -> None:
        try:
            fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as fh:
                    json.dump(token, fh, indent=1)
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
        except OSError:
            pass  # refreshed token still usable this run

    def _call(self, method: str, url: str, body: dict | None = None) -> dict:
        status, parsed = self.transport(
            method,
            url,
            {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"},
            body,
        )
        if status == 401:  # token revoked early: refresh once, retry once
            try:
                fresh = self._access_token(force_refresh=True)
            except GraphError:
                fresh = None
            if fresh:
                status, parsed = self.transport(
                    method,
                    url,
                    {"Authorization": f"Bearer {fresh}", "Accept": "application/json"},
                    body,
                )
        if status >= 400:
            raise GraphError(
                f"Graph API {method} failed: HTTP {status} {_error_detail(parsed)}".strip(),
                status,
            )
        return parsed

    def _list(self, url: str) -> list[dict]:
        """GET a Graph collection, following @odata.nextLink pages."""
        items: list[dict] = []
        while url:
            data = self._call("GET", url)
            items.extend(data.get("value") or data.get("items") or [])
            url = data.get("@odata.nextLink") or ""
        return items

    @staticmethod
    def _resolve(items: list[dict], wanted: str, what: str, name_key: str) -> str:
        matches = [i for i in items if i.get(name_key) == wanted or i.get("id") == wanted]
        if not matches:
            raise GraphError(f"{what} {wanted!r} not found")
        if len(matches) > 1:
            raise GraphError(f"{what} {wanted!r} is ambiguous ({len(matches)} matches)")
        return matches[0]["id"]

    # -- calendar -------------------------------------------------------
    def calendar_id(self) -> str:
        """Id of the named Planner calendar; never the primary silently."""
        if self._calendar_id:
            return self._calendar_id
        calendars = self._list(f"{GRAPH_BASE}/me/calendars?$top=100")
        named = [c for c in calendars if c.get("name") == self.config.calendar_name]
        if not named:
            raise GraphError(
                f"calendar named {self.config.calendar_name!r} not found; "
                "create it or set BPS_GRAPH_CALENDAR_NAME/BPS_GRAPH_CALENDAR_ID "
                "(refusing to fall back to the primary calendar)"
            )
        if len(named) > 1:
            raise GraphError(
                f"calendar named {self.config.calendar_name!r} is ambiguous "
                f"({len(named)} matches); set BPS_GRAPH_CALENDAR_ID"
            )
        self._calendar_id = named[0]["id"]
        return self._calendar_id

    def _events_url(self) -> str:
        cal = urllib.parse.quote(self.calendar_id(), safe="")
        return f"{GRAPH_BASE}/me/calendars/{cal}/events"

    def _load_event_index(self) -> dict[str, str]:
        if self._event_index is None:
            self._event_index = {}
            for event in self._list(f"{self._events_url()}?$top=100"):
                uid = event.get("iCalUId") or _marker_uid(_body_text(event))
                if uid and event.get("id"):
                    self._event_index.setdefault(uid, event["id"])
        return self._event_index

    def _graph_datetime(self, raw: str, is_date: bool) -> tuple[dict, date | datetime]:
        if is_date or len(raw) == 8:
            day = datetime.strptime(raw, "%Y%m%d").date()
            return {
                "dateTime": f"{day.isoformat()}T00:00:00",
                "timeZone": self.config.timezone,
            }, day
        stamp = datetime.strptime(raw.rstrip("Z"), "%Y%m%dT%H%M%S")
        return {
            "dateTime": stamp.isoformat(),
            "timeZone": "UTC" if raw.endswith("Z") else self.config.timezone,
        }, stamp

    def upsert_event(self, ics_event: dict) -> str:
        """Create or update the Graph event for one parsed ICS VEVENT dict."""
        uid = ics_event.get("UID")
        if not uid or not ics_event.get("DTSTART") or not ics_event.get("DTEND"):
            raise GraphError(f"ICS event lacks UID/DTSTART/DTEND: {sorted(ics_event)}")
        subject = _tagged(ics_event.get("SUMMARY") or "Planner")
        description = ics_event.get("DESCRIPTION") or ""
        if tag_line(uid) not in description:
            description = f"{description}\n{tag_line(uid)}".strip()
        start, start_key = self._graph_datetime(
            ics_event["DTSTART"], bool(ics_event.get("DTSTART_IS_DATE"))
        )
        end, end_key = self._graph_datetime(
            ics_event["DTEND"], bool(ics_event.get("DTEND_IS_DATE"))
        )
        is_all_day = isinstance(start_key, date) and not isinstance(start_key, datetime)
        if is_all_day and end_key <= start_key:  # Graph all-day end is exclusive
            end_day = start_key + timedelta(days=1)
            end = {"dateTime": f"{end_day.isoformat()}T00:00:00", "timeZone": self.config.timezone}
        body: dict = {
            "subject": subject,
            "body": {"contentType": "Text", "content": description},
            "start": start,
            "end": end,
            "isAllDay": is_all_day,
        }
        index = self._load_event_index()
        existing = index.get(uid)
        if existing:
            # iCalUId/transactionId are create-time identity; PATCH the rest.
            self._call(
                "PATCH",
                f"{self._events_url()}/{urllib.parse.quote(existing, safe='')}",
                body,
            )
            return existing
        created = self._call(
            "POST",
            self._events_url(),
            {
                **body,
                "iCalUId": uid,
                "transactionId": str(uuid.uuid5(uuid.NAMESPACE_URL, uid)),
            },
        )
        event_id = created.get("id", "")
        if event_id:
            index[uid] = event_id
        return event_id

    def send_mail(self, msg) -> None:
        """Send an EmailMessage via POST /me/sendMail (Mail.Send).

        Delegated send as the signed-in work user -- the Exchange
        SMTP AUTH replacement. Attachments ride as fileAttachment
        contentBytes; X- headers are preserved. Raises GraphError on
        failure so email delivery queues/retries like SMTP failures.
        """
        # Graph takes one body: plain when present, else the HTML
        # part as HTML (GUI email-part toggles can send HTML-only).
        body_part = None
        content_type = "Text"
        if msg.is_multipart():
            parts = [p for p in msg.walk()
                     if p.get_content_type() in ("text/plain", "text/html")
                     and p.get_content_disposition() != "attachment"]
            body_part = next(
                (p for p in parts if p.get_content_type() == "text/plain"),
                parts[0] if parts else None)
        else:
            body_part = msg
        if body_part is not None and \
                body_part.get_content_type() == "text/html":
            content_type = "HTML"
        content = ""
        if body_part is not None:
            payload = body_part.get_payload(decode=True)
            content = payload.decode(errors="replace") if payload else str(body_part.get_payload())
        recipients = []
        for header in ("To", "Cc"):
            for addr in (msg.get(header) or "").split(","):
                addr = addr.strip()
                if addr:
                    recipients.append(
                        {"emailAddress": {"address": addr.split("<")[-1].strip("> ")}}
                    )
        if not recipients:
            raise GraphError("Graph sendMail: message has no recipients")
        attachments = []
        for part in msg.iter_attachments() if msg.is_multipart() else []:
            data = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": part.get_filename() or "attachment",
                    "contentType": part.get_content_type(),
                    "contentBytes": base64.b64encode(data).decode(),
                }
            )
        message = {
            "subject": msg.get("Subject") or "",
            "body": {"contentType": content_type, "content": content},
            "toRecipients": recipients,
            "attachments": attachments,
        }
        headers = [
            {"name": name, "value": str(value)}
            for name, value in msg.items()
            if name.lower().startswith("x-")
        ]
        if headers:
            message["internetMessageHeaders"] = headers
        self._call(
            "POST", f"{GRAPH_BASE}/me/sendMail", {"message": message, "saveToSentItems": True}
        )

    def delete_event(self, uid: str) -> bool:
        """Delete the event carrying planner *uid*; absent is success."""
        index = self._load_event_index()
        existing = index.get(uid)
        if not existing:
            return False
        try:
            self._call(
                "DELETE",
                f"{self._events_url()}/{urllib.parse.quote(existing, safe='')}",
            )
        except GraphError as exc:
            if exc.status not in (404, 410):
                raise
        index.pop(uid, None)
        return True

    # -- To Do tasks ------------------------------------------------------
    def tasks_list_id(self) -> str:
        if self._tasks_list_id:
            return self._tasks_list_id
        lists = self._list(f"{GRAPH_BASE}/me/todo/lists?$top=100")
        wanted = self.config.tasks_list_name
        if wanted:
            self._tasks_list_id = self._resolve(lists, wanted, "To Do list", "displayName")
        else:
            default = [lst for lst in lists if lst.get("wellknownListName") == "defaultList"]
            if not default:
                raise GraphError(
                    "no default To Do list found; set BPS_GRAPH_TASKS_LIST to a list name"
                )
            self._tasks_list_id = default[0]["id"]
        return self._tasks_list_id

    def _tasks_url(self) -> str:
        lst = urllib.parse.quote(self.tasks_list_id(), safe="")
        return f"{GRAPH_BASE}/me/todo/lists/{lst}/tasks"

    def _load_task_index(self) -> dict[str, str]:
        if self._task_index is None:
            self._task_index = {}
            for task in self._list(f"{self._tasks_url()}?$top=100"):
                if not task.get("id"):
                    continue
                uid = _marker_uid(_body_text(task))  # legacy adoption
                if uid:
                    self._task_index.setdefault(uid, task["id"])
                due = str((task.get("dueDateTime") or {}).get("dateTime") or "")[:10]
                self._task_index.setdefault(
                    f"{task.get('title') or ''}|{due}", task["id"])
        return self._task_index

    def upsert_task(self, day: date, task: dict) -> str:
        item = task.get("item", "?")
        uid = f"planner-{day.isoformat()}-task-{item}@boox-planner-sync"
        marker = tag_line(uid)
        title = (task.get("text") or "").strip()
        if not title:
            return ""  # no OCR text, no generic task
        body = {
            "title": title,
            "body": {
                "contentType": "text",
                "content": "",
            },
            "dueDateTime": {
                "dateTime": f"{day.isoformat()}T00:00:00",
                "timeZone": self.config.timezone,
            },
            "status": "completed" if task.get("checked") else "notStarted",
        }
        index = self._load_task_index()
        existing = index.get(f"{title}|{day.isoformat()}") or index.get(uid)
        if existing:
            self._call(
                "PATCH", f"{self._tasks_url()}/{urllib.parse.quote(existing, safe='')}", body
            )
            return existing
        created = self._call("POST", self._tasks_url(), body)
        task_id = created.get("id", "")
        if task_id:
            index[f"{title}|{day.isoformat()}"] = task_id
        return task_id

    def delete_task(self, day: date, item) -> bool:
        """Delete the marker-tagged To Do task; absent is success."""
        uid = f"planner-{day.isoformat()}-task-{item}@boox-planner-sync"
        index = self._load_task_index()
        existing = index.get(uid)
        if not existing:
            return False
        try:
            self._call("DELETE", f"{self._tasks_url()}/{urllib.parse.quote(existing, safe='')}")
        except GraphError as exc:
            if exc.status not in (404, 410):
                raise
        index.pop(uid, None)
        return True

    # -- OneNote ------------------------------------------------------------
    def onenote_section_id(self) -> str:
        if self._section_id:
            return self._section_id
        wanted = self.config.onenote_section_name or self.config.onenote_section
        if not wanted:
            raise GraphError(
                "no OneNote section configured; set BPS_GRAPH_ONENOTE_SECTION_ID, "
                "BPS_GRAPH_ONENOTE_SECTION_NAME or BPS_GRAPH_ONENOTE_SECTION"
            )
        sections = self._list(f"{GRAPH_BASE}/me/onenote/sections?$top=100")
        self._section_id = self._resolve(sections, wanted, "OneNote section", "displayName")
        return self._section_id

    def create_note(
        self,
        title: str,
        body_html: str | None = None,
        marker: str | None = None,
        delivered: set[str] | None = None,
        *,
        body_text: str | None = None,
    ) -> str | None:
        """Create a OneNote page in the configured section.

        *delivered* is the caller's set of already-delivered markers:
        a marker already in it returns None without any API call, and
        a successful create adds the marker to it (the caller persists
        the set). *body_html* may be a full HTML document, a fragment,
        or plain text; *body_text* is escaped into paragraphs.
        Returns the new page id, or None when deduped.
        """
        if marker and delivered is not None and marker in delivered:
            return None
        section = urllib.parse.quote(self.onenote_section_id(), safe="")
        page_html = _note_html(_tagged(title), body_html, body_text, marker)
        created = self._call(
            "POST", f"{GRAPH_BASE}/me/onenote/sections/{section}/pages", {"_html": page_html}
        )
        if marker and delivered is not None:
            delivered.add(marker)
        return created.get("id", "")


def _note_html(title: str, body_html: str | None, body_text: str | None, marker: str | None) -> str:
    marker_p = f"<p>{html.escape(marker)}</p>" if marker else ""
    if body_html and "<html" in body_html.lower():
        if marker and marker not in body_html:
            if "</body>" in body_html.lower():
                pos = body_html.lower().rindex("</body>")
                return body_html[:pos] + marker_p + body_html[pos:]
            return body_html + marker_p
        return body_html
    if body_html and body_html.strip().startswith("<"):
        content = body_html
    else:
        text = body_text if body_text is not None else (body_html or "")
        content = "".join(
            f"<p>{html.escape(line)}</p>" if line.strip() else "<p><br/></p>"
            for line in text.splitlines()
        )
    if marker and marker not in content:
        content += marker_p
    return (
        "<!DOCTYPE html><html><head>"
        f"<title>{html.escape(title)}</title></head>"
        f"<body>{content}</body></html>"
    )


def _routes_of(obj) -> list[str]:
    routes = getattr(obj, "routes", None)
    if routes:
        return list(routes)
    route = getattr(obj, "route", None)
    return [route] if route else ["personal"]  # unrouted means personal, never work


def _note_payload(page) -> dict:
    meta = getattr(page, "meta", None) or {}
    page_no = page.page + 1
    if page.kind == "notes-index" and meta.get("note_from") and meta.get("note_to"):
        title = f"Planner Notes Index {meta['note_from']}-{meta['note_to']} (page {page_no})"
    elif page.kind == "note" and meta.get("note_number"):
        title = f"Planner Note {meta['note_number']} (page {page_no})"
    else:
        title = f"Planner {page.kind} page {page_no}"
    lines = [title]
    extract = getattr(page, "extract_path", None)
    if extract is not None:
        lines.append(f"Extract stays on server: {Path(extract).name}")
    for record in getattr(page, "index_records", None) or []:
        number = record.get("number", "?")
        state = "title written" if record.get("has_title_ink") else "no title ink"
        lines.append(f"Note {number}: {state}")
    provenance = getattr(page, "provenance", None) or {}
    if provenance:
        lines.append("Provenance: " + " ".join(f"{k}={v}" for k, v in sorted(provenance.items())))
    marker = tag_line(f"planner-note-page-{page_no}@boox-planner-sync")
    return {
        "date": None,
        "key": f"page-{page_no}",
        "routes": ["work"],
        "ics": [],
        "tasks": [],
        "notes": [{"title": title, "body_text": "\n".join(lines), "marker": marker}],
    }


def _day_payloads(days, pages) -> list[dict]:
    """Serializable work-route payloads (ICS texts + tasks + notes)."""
    payloads = []
    for day in days or []:
        if getattr(day, "skipped_erasure", False):
            continue
        # Graph is the work route. Payload needed when the event is
        # work-routed, any task is work-routed, or a move away from
        # work must delete the copies here. Reflect-only content is
        # refused unless the pipeline marked reflect itself work
        # (circled-X on the reflect page -> work_kinds has reflect).
        event_work = "work" in _routes_of(day)
        kinds = list(getattr(day, "kinds", None) or [])
        work_kinds = list(getattr(day, "work_kinds", None) or [])
        if (
            event_work
            and kinds
            and all(kind in NEVER_WORK_KINDS for kind in kinds)
            and not any(kind in NEVER_WORK_KINDS for kind in work_kinds)
        ):
            event_work = False
        tasks = [
            dict(task) for task in day.tasks if "work" in (task.get("routes") or _routes_of(day))
        ]
        cancellations = [
            c for c in (getattr(day, "cancellations", None) or []) if c.get("route") == "work"
        ]
        ics_texts = []
        if event_work:
            per_bracket = getattr(day, "timed_ics_routes", None) or {}
            timed = [
                t
                for t in day.timed_ics_paths
                if not per_bracket or "work" in (per_bracket.get(Path(t).name) or [])
            ]
            route_ics = (getattr(day, "route_ics_paths", None) or {}).get("work")
            for path in [route_ics or day.ics_path, *timed]:
                if path is not None and Path(path).exists():
                    ics_texts.append(Path(path).read_text())
        if not ics_texts and not tasks and not cancellations:
            continue
        payloads.append(
            {
                "date": day.date.isoformat(),
                "key": day.date.isoformat(),
                "routes": ["work"],
                "ics": ics_texts,
                "tasks": tasks,
                "notes": [],
                "cancellations": cancellations,
            }
        )
    for page in pages or []:
        if getattr(page, "kind", None) not in NOTE_KINDS:
            continue
        if "work" not in _routes_of(page):
            continue
        payload = _note_payload(page)
        entry_ics = [
            Path(p).read_text()
            for p in getattr(page, "entry_ics_paths", []) or []
            if Path(p).exists()
        ]
        if entry_ics:
            payload["ics"] = entry_ics
        payloads.append(payload)
    return payloads


def sync_payloads(
    client: GraphClient, payloads: list[dict], delivered_notes: set[str] | None = None
) -> int:
    count = 0
    for payload in payloads:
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
        for note in payload.get("notes", []):
            created = client.create_note(
                note["title"],
                note.get("body_html"),
                note.get("marker"),
                delivered_notes,
                body_text=note.get("body_text"),
            )
            if created is not None:
                count += 1
    return count


def _queue_payload(state, payload: dict) -> None:
    queue = state.data.setdefault("pending_graph", [])
    identity = payload.get("key") or payload.get("date")
    attempts = payload.get("attempts", 0)
    kept = []
    for record in queue:
        if identity and (record.get("key") or record.get("date")) == identity:
            attempts = max(attempts, record.get("attempts", 0))
        else:
            kept.append(record)
    kept.append({**payload, "attempts": attempts + 1})
    state.data["pending_graph"] = kept


def _sync_or_queue_detailed(config, payloads, state, client) -> tuple[int, set[str]]:
    """Per-payload delivery: successes are not re-queued with failures."""
    delivered_dates: set[str] = set()
    count = 0
    if not payloads:
        return count, delivered_dates
    graph = client or GraphClient(config)
    delivered_notes: set[str] = set()
    if state is not None:
        delivered_notes = set(state.data.get(DELIVERED_NOTES_KEY) or [])
    try:
        for payload in payloads:
            try:
                count += sync_payloads(graph, [payload], delivered_notes)
                if payload.get("date"):
                    delivered_dates.add(payload["date"])
            except Exception as exc:  # never fail the poll; retry next poll
                print(f"graph sync failed, queued for retry: {exc}", file=sys.stderr)
                if state is not None:
                    _queue_payload(state, payload)
    finally:
        if state is not None and delivered_notes:
            state.data[DELIVERED_NOTES_KEY] = sorted(delivered_notes)
    return count, delivered_dates


def sync_graph(config, days, pages=None, state=None, client=None) -> int:
    """Best-effort work-route sync; failures queue in state['pending_graph'].

    Returns the number of objects upserted/created (events + tasks +
    notes). Off (returns 0, no calls) unless config is enabled.
    """
    if config is None or not config.enabled:
        return 0
    return _sync_or_queue_detailed(config, _day_payloads(days, pages), state, client)[0]


def sync_graph_detailed(config, days, pages=None, state=None, client=None) -> set[str]:
    """Like sync_graph, but returns the set of delivered day ISO dates.

    A date is in the set only when its whole payload (events + tasks)
    succeeded; failed payloads queue in state['pending_graph'].
    """
    if config is None or not config.enabled:
        return set()
    return _sync_or_queue_detailed(config, _day_payloads(days, pages), state, client)[1]


def retry_pending_graph(config, state, client=None) -> int:
    """Replay state['pending_graph']; still-failing payloads re-queue."""
    if config is None or not config.enabled or state is None:
        return 0
    pending = state.data.get("pending_graph") or []
    if not pending:
        return 0
    state.data["pending_graph"] = []
    return _sync_or_queue_detailed(config, pending, state, client)[0]

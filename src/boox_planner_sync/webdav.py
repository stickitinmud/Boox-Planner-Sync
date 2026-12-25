"""WebDAV poller: the boring, robust trigger.

Polls the planner file(s)' ETags on the WebDAV server. BPS_PLANNER_PATH
may list several comma-separated planners (e.g. last year's and this
year's during the transition); each is diffed against its own
baseline/profile/etag, outputs merge by date/UID. On a
stable change it downloads the file, runs the pipeline, uploads extracts
+ ICS files, and only then records the new ETag -- failures leave state
untouched and are retried on the next poll. No webhooks, no admin rights.

Transient WebDAV failures (connection errors, HTTP 429/5xx) are retried
within a poll with exponential backoff; other 4xx responses fail at once.
Config comes from the environment and is validated up front: incomplete or
invalid config fails fast, naming the offending variable (values, above all
the password, are never echoed). Status lines are plain text by default, or
one JSON object per line with BPS_LOG_FORMAT=json.

The client is injectable so the poller is fully testable without a server.
Credentials come from the environment (use a WebDAV app password).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, TypeVar

from .caldav_adapter import (
    CaldavConfig,
    has_work_tasks,
    retry_pending_caldav,
    sync_caldav_detailed,
)
from .email_delivery import (
    SmtpConfig,
    SmtpFactory,
    deliver_days_detailed,
    retry_pending_deliveries,
)
from .google_adapter import (
    GoogleConfig,
    retry_pending_google,
    sync_google_detailed,
    sync_keep_notes,
)
from .graph_adapter import GraphConfig, retry_pending_graph, sync_graph_detailed
from .ocr import OCR_OFF_VALUES, OCR_ON_VALUES, ocr_disabled
from .outbox import (
    OutboxConfig,
    add_entry,
    clearable_entries,
    mark_delivered,
    reconcile,
    remove_entry,
    retireable_entries,
    required_adapters,
)
from .pagemap import PAGEMAP_VERSION, PageMapError
from .pipeline import DEFAULT_MAX_DAYS_PER_RUN, FloodGuardError, RunResult, process
from . import stats as _stats
from .sent_log import mirror_sent_log
from .retention import RetentionConfig, parse_propfind, prune_history, prune_local, prune_webdav
from .state import State

logger = logging.getLogger(__name__)

T = TypeVar("T")

LOG_FORMATS = ("text", "json")


def status_line(message: str, log_format: str = "text", level: str = "info", **fields) -> str:
    """One poller status line.

    Text format returns the message unchanged (CLI output stays compatible);
    JSON format returns a single-line object with timestamp, level, message
    and any extra fields.
    """
    if log_format == "json":
        record = {
            "ts": datetime.now(UTC).isoformat(),
            "level": level,
            "msg": message,
            **fields,
        }
        return json.dumps(record)
    return message


def parse_planner_routes(raw: str | None) -> dict[str, tuple[str, str]]:
    """BPS_PLANNER_ROUTES: per-planner work-email override.

    Entries separated by ";", each ``name:address``,
    ``name:work:address`` or ``name:all:address`` where *name* is a
    planner basename or full path. ``work`` (default): that planner's
    circled-X (work-route) email goes to *address* instead of
    BPS_EMAIL_TO_WORK. ``all``: dedicated planner -- schedule/notes/
    tasks are work-routed without a circled-X and emailed to
    *address*; reflect stays personal unless circled-X is drawn on
    the reflect page itself. Google/Graph delivery is unchanged.
    """
    routes: dict[str, tuple[str, str]] = {}
    for entry in (raw or "").split(";"):
        entry = entry.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split(":")]
        if len(parts) == 2:
            name, mode, address = parts[0], "work", parts[1]
        elif len(parts) == 3 and parts[1] in ("work", "all"):
            name, mode, address = parts
        else:
            raise ValueError(
                "BPS_PLANNER_ROUTES entry must be name:address, "
                "name:work:address or name:all:address"
            )
        if not name or "@" not in address or any(c.isspace() for c in address):
            raise ValueError("BPS_PLANNER_ROUTES entry has a bad name or address")
        routes[name.strip("/")] = (mode, address)
    return routes


def planner_stem(path: str) -> str:
    """Output subfolder name for a planner: its filename stem,
    sanitized to one safe path segment (dots kept, so variant names
    stay readable; anything else becomes "-")."""
    name = path.strip("/").rsplit("/", 1)[-1]
    stem = name[:-4] if name.lower().endswith(".pdf") else name
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")
    return stem or "planner"


def output_prefixes(paths: list[str]) -> dict[str, str]:
    """{planner path: output subfolder} for multi/folder mode.

    Normally the planner stem; when two planners share a stem (same
    filename in different folders) each gets a short hash of its full
    path appended, so the mapping is stable no matter which other
    planners are present."""
    stems = [planner_stem(path) for path in paths]
    prefixes = {}
    for path, stem in zip(paths, stems, strict=True):
        if stems.count(stem) > 1:
            digest = hashlib.sha256(path.encode()).hexdigest()[:8]
            prefixes[path] = f"{stem}-{digest}"
        else:
            prefixes[path] = stem
    return prefixes


@dataclass
class Config:
    webdav_url: str  # e.g. https://cloud.example.com/remote.php/dav/files/USER
    username: str
    password: str  # WebDAV app password
    planner_path: str = ""  # path(s)/folder(s), comma-separated; folder = trailing /
    planner_dir: str | None = None  # BPS_PLANNER_DIR: auto-discover PDFs in folder
    planner_routes: str | None = None  # BPS_PLANNER_ROUTES, see parse_planner_routes
    output_path: str = "Planner/Extracts"  # upload target under webdav_url
    extract_base_url: str | None = None
    poll_interval: int = 120
    stability_wait: int = 30
    # Flood guard: max distinct days emitted across ALL planners in
    # one poll (BPS_MAX_DAYS_PER_POLL, default 10). Over the cap the
    # planner aborts before sending anything; baseline/ETag do not
    # advance, so it stays queued. Historical ink on first
    # registration / template swap is suppressed unless
    # BPS_ALLOW_BACKFILL=on (explicit opt-in only).
    max_days_per_poll: int = DEFAULT_MAX_DAYS_PER_RUN
    allow_backfill: bool = False
    ocr_cmd: str | None = None  # BPS_OCR_CMD; None = tesseract default
    ocr_enabled: bool = True  # BPS_OCR=off (or BPS_OCR_CMD=off/none) disables OCR
    glyph_ocr: str | None = None  # BPS_GLYPH_OCR; None = plus
    webdav_retries: int = 3  # BPS_WEBDAV_RETRIES; retries after 1st attempt
    log_format: str = "text"  # BPS_LOG_FORMAT; text | json
    # Optional ICS+PDF email delivery (BPS_SMTP_*/BPS_EMAIL_*); disabled
    # unless host + recipient are set. Personal mailbox only -- extracts
    # can contain personal/reflect pages.
    email: SmtpConfig | None = None
    google: GoogleConfig | None = None
    graph: GraphConfig | None = None
    caldav: CaldavConfig | None = None
    outbox: OutboxConfig | None = None
    retention: RetentionConfig | None = None

    @property
    def planner_paths(self) -> list[str]:
        """Explicit BPS_PLANNER_PATH entries, deduped.

        An entry ending in "/" is a folder: every PDF directly in it
        is auto-discovered each poll (see Poller._discover)."""
        seen: dict[str, None] = {}
        for part in self.planner_path.split(","):
            part = part.strip().lstrip("/")
            if part.strip("/"):
                seen.setdefault(part)
        return list(seen)

    @property
    def planner_folders(self) -> list[str]:
        folders = [p.rstrip("/") for p in self.planner_paths if p.endswith("/")]
        if self.planner_dir and self.planner_dir.strip("/"):
            folders.append(self.planner_dir.strip().strip("/"))
        return list(dict.fromkeys(folders))

    @property
    def planner_files(self) -> list[str]:
        return [p for p in self.planner_paths if not p.endswith("/")]

    def planner_route_for(self, path: str) -> tuple[str, str] | None:
        """(mode, address) override for *path*, matched by full path
        or basename; mode is "work" or "all"."""
        routes = parse_planner_routes(self.planner_routes)
        return routes.get(path) or routes.get(path.rsplit("/", 1)[-1])

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        """Build config from *env* (default: os.environ), failing fast.

        Every problem found is reported at once, naming the variable.
        Values are never echoed for the password or URLs (a URL could
        embed credentials), so error messages are safe to log/share.
        """
        env = os.environ if env is None else env
        errors: list[str] = []

        required = (
            "BPS_WEBDAV_URL",
            "BPS_WEBDAV_USER",
            "BPS_WEBDAV_PASSWORD",
        )
        if (
            not (env.get("BPS_PLANNER_PATH") or "").strip()
            and not (env.get("BPS_PLANNER_DIR") or "").strip()
        ):
            errors.append(
                "missing required env var(s): BPS_PLANNER_PATH or BPS_PLANNER_DIR "
                "(see .env.example)"
            )
        missing = [name for name in required if not (env.get(name) or "").strip()]
        if missing:
            errors.append(
                "missing required env var(s): " + ", ".join(missing) + " (see .env.example)"
            )

        def check_url(name: str, value: str | None) -> str | None:
            """Return the stripped URL, or None after recording an error."""
            if value is None or not value.strip():
                return None
            url = value.strip()
            try:
                parts = urllib.parse.urlparse(url)
                # Accessing .port/.hostname raises on malformed authorities.
                host = parts.hostname
                _ = parts.port
                embedded = parts.username or parts.password
            except ValueError:
                parts, host, embedded = None, None, None
            if (
                parts is None
                or parts.scheme not in ("http", "https")
                or not host
                or any(c.isspace() for c in url)
            ):
                errors.append(
                    f"{name} is not a valid http(s) URL "
                    "(expected e.g. https://cloud.example.com/dav)"
                )
                return None
            if embedded:
                errors.append(
                    f"{name} must not embed credentials; "
                    "use BPS_WEBDAV_USER/BPS_WEBDAV_PASSWORD instead"
                )
                return None
            return url

        def parse_int(name: str, default: int, minimum: int) -> int:
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError:
                errors.append(f"{name} must be an integer (got {raw!r})")
                return default
            if value < minimum:
                errors.append(f"{name} must be >= {minimum} (got {value})")
                return default
            return value

        raw_planners = (env.get("BPS_PLANNER_PATH") or "").strip()
        if raw_planners and any(not p.strip() for p in raw_planners.split(",")):
            errors.append(
                "BPS_PLANNER_PATH has an empty entry "
                "(comma-separated planner paths, e.g. Planner/2026.pdf,Planner/2027.pdf)"
            )

        try:
            parse_planner_routes(env.get("BPS_PLANNER_ROUTES"))
        except ValueError as exc:
            errors.append(str(exc))

        webdav_url = check_url("BPS_WEBDAV_URL", env.get("BPS_WEBDAV_URL"))
        caldav_url = check_url("BPS_CALDAV_URL", env.get("BPS_CALDAV_URL"))
        caldav_set = [
            name
            for name in ("BPS_CALDAV_URL", "BPS_CALDAV_USER", "BPS_CALDAV_PASSWORD")
            if (env.get(name) or "").strip()
        ]
        if caldav_set and len(caldav_set) < 3:
            errors.append(
                "CalDAV tasks adapter needs BPS_CALDAV_URL, BPS_CALDAV_USER "
                "and BPS_CALDAV_PASSWORD together (BPS_CALDAV_LIST optional)"
            )
        extract_base_url = check_url("BPS_EXTRACT_BASE_URL", env.get("BPS_EXTRACT_BASE_URL"))
        poll_interval = parse_int("BPS_POLL_INTERVAL", 120, minimum=1)
        stability_wait = parse_int("BPS_STABILITY_WAIT", 30, minimum=0)
        max_days_per_poll = parse_int(
            "BPS_MAX_DAYS_PER_POLL", DEFAULT_MAX_DAYS_PER_RUN, minimum=1
        )
        backfill_raw = (env.get("BPS_ALLOW_BACKFILL") or "").strip().lower()
        if backfill_raw and backfill_raw not in (
            "on", "off", "true", "false", "1", "0", "yes", "no"
        ):
            errors.append("BPS_ALLOW_BACKFILL must be on or off")
        allow_backfill = backfill_raw in ("on", "true", "1", "yes")
        webdav_retries = parse_int("BPS_WEBDAV_RETRIES", 3, minimum=0)

        ocr_switch = (env.get("BPS_OCR") or "").strip().lower()
        if ocr_switch and ocr_switch not in OCR_OFF_VALUES | OCR_ON_VALUES:
            errors.append("BPS_OCR must be on or off (got " + repr(ocr_switch) + ")")

        log_format = (env.get("BPS_LOG_FORMAT") or "text").strip().lower()
        if log_format not in LOG_FORMATS:
            errors.append(
                "BPS_LOG_FORMAT must be one of " + "|".join(LOG_FORMATS) + f" (got {log_format!r})"
            )
            log_format = "text"

        if errors:
            raise SystemExit("config error: " + "; ".join(errors))

        return cls(
            webdav_url=webdav_url.rstrip("/"),
            username=env["BPS_WEBDAV_USER"].strip(),
            # Password kept exactly as provided (no stripping).
            password=env["BPS_WEBDAV_PASSWORD"],
            planner_path=(env.get("BPS_PLANNER_PATH") or "").strip(),
            planner_dir=(env.get("BPS_PLANNER_DIR") or "").strip() or None,
            planner_routes=(env.get("BPS_PLANNER_ROUTES") or "").strip() or None,
            output_path=(env.get("BPS_OUTPUT_PATH") or "").strip() or "Planner/Extracts",
            extract_base_url=extract_base_url,
            poll_interval=poll_interval,
            stability_wait=stability_wait,
            max_days_per_poll=max_days_per_poll,
            allow_backfill=allow_backfill,
            ocr_cmd=env.get("BPS_OCR_CMD") or None,
            ocr_enabled=not ocr_disabled(env=env),
            glyph_ocr=env.get("BPS_GLYPH_OCR") or None,
            webdav_retries=webdav_retries,
            log_format=log_format,
            email=SmtpConfig.from_env(env),
            google=GoogleConfig.from_env(env),
            graph=GraphConfig.from_env(env),
            caldav=CaldavConfig(
                url=caldav_url,
                username=(env.get("BPS_CALDAV_USER") or "").strip() or None,
                password=env.get("BPS_CALDAV_PASSWORD") or None,
                list_name=(env.get("BPS_CALDAV_LIST") or "").strip() or None,
            ),
            outbox=OutboxConfig.from_env(env),
            retention=RetentionConfig.from_env(env),
        )


def _is_retryable(exc: BaseException) -> bool:
    """Transient failures only: connection errors, HTTP 429 and 5xx."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code <= 599
    # URLError covers DNS/refused/reset/timeout at connect; ConnectionError
    # and TimeoutError cover drops mid-request (incl. RemoteDisconnected).
    return isinstance(exc, (urllib.error.URLError, ConnectionError, TimeoutError))


def _retry_after_seconds(exc: BaseException) -> float | None:
    """Server-provided Retry-After delay in seconds, if parseable."""
    headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except AttributeError:
        return None
    try:
        return max(0.0, float(raw)) if raw is not None else None
    except (TypeError, ValueError):
        return None  # HTTP-date form: fall back to plain backoff


def _describe(exc: BaseException) -> str:
    """Short, secret-free description of a failed request."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    return type(exc).__name__


def call_with_retries(
    fn: Callable[[], T],
    *,
    retries: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[BaseException, int, float], None] | None = None,
) -> T:
    """Call *fn*, retrying transient WebDAV failures with backoff.

    *retries* is the number of retries after the first attempt (0 = single
    attempt). Delay doubles per retry, capped at *max_delay*; a parseable
    Retry-After header overrides the computed delay (still capped).
    Non-retryable errors (e.g. HTTP 404/401) raise immediately, as does
    the last error once retries are exhausted. *sleep* is injectable
    for tests.
    """
    retries = max(0, retries)
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            if attempt >= retries or not _is_retryable(exc):
                raise
            delay = min(max_delay, base_delay * 2**attempt)
            retry_after = _retry_after_seconds(exc)
            if retry_after is not None:
                delay = min(max_delay, retry_after)
            attempt += 1
            if on_retry is not None:
                on_retry(exc, attempt, delay)
            sleep(delay)


class DavClient(Protocol):
    def etag(self, path: str) -> str | None: ...
    def download(self, path: str, dest: Path) -> None: ...
    def upload(self, src: Path, path: str) -> None: ...
    def delete(self, path: str) -> None: ...
    def list_recursive(self, path: str) -> list[dict]: ...
    def list_dir(self, path: str) -> list[str]: ...


class HttpDavClient:
    def __init__(
        self,
        config: Config,
        sleep: Callable[[float], None] = time.sleep,
        urlopen: Callable | None = None,
    ):
        self.config = config
        self._sleep = sleep
        self._urlopen = urlopen or urllib.request.urlopen
        token = base64.b64encode(f"{config.username}:{config.password}".encode()).decode()
        self._auth = f"Basic {token}"

    def _url(self, path: str) -> str:
        """Absolute URL for a server-relative path, each segment
        percent-encoded. Variant planner filenames carry many dots
        (rm2_ddvk_lh.mos.lined.default.ampm.dailycal.2027.pdf) plus
        underscores -- unreserved, kept as-is -- while spaces or other
        specials in a name must not break the request line."""
        quoted = "/".join(
            urllib.parse.quote(segment, safe="") for segment in path.strip("/").split("/")
        )
        return f"{self.config.webdav_url}/{quoted}"

    def _request_once(self, method: str, path: str, data: bytes | None = None):
        """One attempt; returns (headers, body) with the body fully read,
        so a connection drop mid-body is also retryable."""
        req = urllib.request.Request(
            self._url(path),
            data=data,
            method=method,
            headers={"Authorization": self._auth},
        )
        with self._urlopen(req, timeout=120) as resp:
            return resp.headers, resp.read()

    def _request(self, method: str, path: str, data: bytes | None = None):
        def warn(exc: BaseException, attempt: int, delay: float) -> None:
            logger.warning(
                "WebDAV %s failed (%s); retry %d/%d in %.1fs",
                method,
                _describe(exc),
                attempt,
                self.config.webdav_retries,
                delay,
            )

        return call_with_retries(
            lambda: self._request_once(method, path, data),
            retries=self.config.webdav_retries,
            sleep=self._sleep,
            on_retry=warn,
        )

    def etag(self, path: str) -> str | None:
        headers, _ = self._request("HEAD", path)
        return headers.get("ETag")

    def download(self, path: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _, body = self._request("GET", path)
        dest.write_bytes(body)

    def upload(self, src: Path, path: str) -> None:
        # Parent collections must exist (create them once on the WebDAV server);
        # MKCOL errors for existing collections are ignored by callers.
        parts = path.strip("/").split("/")[:-1]
        for i in range(1, len(parts) + 1):
            try:
                self._request("MKCOL", "/".join(parts[:i]))
            except Exception:
                pass
        self._request("PUT", path, data=src.read_bytes())

    def delete(self, path: str) -> None:
        self._request("DELETE", path)

    def list_dir(self, path: str) -> list[str]:
        """Direct-child file paths under folder *path* (PROPFIND depth 1)."""
        folder = path.strip("/")
        _, body = self._propfind(folder, "1")
        names = []
        for entry in parse_propfind(body):
            if entry.get("is_dir"):
                continue
            href = urllib.parse.unquote(entry["href"]).strip("/")
            marker = folder + "/"
            rel = href.split(marker, 1)[1] if marker in href else href.rsplit("/", 1)[-1]
            if rel and "/" not in rel:
                names.append(f"{folder}/{rel}")
        return sorted(names)

    def list_recursive(self, path: str) -> list[dict]:
        # Depth: infinity PROPFIND; some servers refuse it, then walk.
        try:
            _, body = self._propfind(path, "infinity")
            return parse_propfind(body)
        except Exception:
            entries, stack, seen = [], [path.strip("/")], set()
            while stack:
                current = stack.pop()
                if current in seen:
                    continue
                seen.add(current)
                _, body = self._propfind(current, "1")
                for entry in parse_propfind(body):
                    href = entry["href"].strip("/")
                    if href == current or href.endswith("/" + current):
                        continue
                    entries.append(entry)
                    if entry["is_dir"]:
                        rel = href.split(current + "/", 1)[-1]
                        stack.append(f"{current}/{rel.strip('/')}")
            return entries

    def _propfind(self, path: str, depth: str):
        req = urllib.request.Request(
            self._url(path),
            data=b'<?xml version="1.0"?><propfind xmlns="DAV:"><prop>'
            b"<getlastmodified/><getcontentlength/><resourcetype/></prop></propfind>",
            method="PROPFIND",
            headers={
                "Authorization": self._auth,
                "Depth": depth,
                "Content-Type": "application/xml",
            },
        )

        def once():
            with self._urlopen(req, timeout=120) as resp:
                return resp.headers, resp.read()

        return call_with_retries(once, retries=self.config.webdav_retries, sleep=self._sleep)


class Poller:
    def __init__(
        self,
        config: Config,
        state: State,
        work_dir: Path,
        client: DavClient | None = None,
        sleep=time.sleep,
        log: Callable[[str], None] = print,
        smtp_factory: SmtpFactory | None = None,
        google_client=None,
        graph_client=None,
        caldav_client=None,
        notes_job_runner=None,
        now_fn=None,
    ):
        self.config = config
        self.state = state
        self.work_dir = Path(work_dir)
        self.client = client or HttpDavClient(config, sleep=sleep)
        self.sleep = sleep
        self.log = log
        self.smtp_factory = smtp_factory  # injectable for tests
        self.google_client = google_client
        self.graph_client = graph_client
        self.caldav_client = caldav_client
        # Async indexed-notes processor (notes_job.py): callable
        # (job_path) -> handle; default detached subprocess. Tests
        # inject a synchronous runner.
        self.notes_job_runner = notes_job_runner
        self._pending_notes_jobs: list = []
        # Injectable clock (planning reminders Monday 8:30 AM).
        self.now_fn = now_fn

    def _status(self, message: str, level: str = "info") -> None:
        self.log(status_line(message, self.config.log_format, level=level))

    def _configured_adapters(self) -> dict:
        email = self.config.email
        return {
            "email": bool(email and email.enabled and email.recipients_for("personal")),
            "email_work": bool(email and email.enabled and email.recipients_for("work")),
            "google": bool(self.config.google and self.config.google.enabled),
            "graph": bool(self.config.graph and self.config.graph.enabled),
            "caldav": bool(self.config.caldav and self.config.caldav.enabled),
        }

    def _clear_outbox(self) -> int:
        """Delete delivered objects from the WebDAV outbox (+local)."""
        configured = self._configured_adapters()
        # Entries ledgered when no adapter was configured got
        # required=[] and could never clear, even after the
        # adapter was configured later. Recompute from routes
        # (caldav excluded: its per-day task gate is not known
        # here, and requiring it could pin a task-free day).
        for entry in (self.state.data.get("outbox") or {}).values():
            if isinstance(entry, dict) and not entry.get("required") \
                    and entry.get("routes"):
                recomputed = required_adapters(
                    entry["routes"],
                    {k: v for k, v in configured.items() if k != "caldav"})
                if recomputed:
                    entry["required"] = recomputed
        reconcile(
            self.state,
            pending_email=self.state.data.get("pending_deliveries") or []
            if configured["email"] or configured["email_work"]
            else None,
            pending_google=self.state.data.get("pending_google") or []
            if configured["google"]
            else None,
            pending_graph=self.state.data.get("pending_graph") or []
            if configured["graph"]
            else None,
            pending_caldav=self.state.data.get("pending_caldav") or []
            if configured["caldav"]
            else None,
        )
        cleared = 0
        for entry in clearable_entries(self.state, self.config.outbox or OutboxConfig()):
            failed = []
            for rel in entry.get("files", []):
                try:
                    self.client.delete(f"{self.config.output_path}/{rel}")
                    cleared += 1
                except Exception as exc:
                    failed.append(rel)
                    print(f"outbox delete failed for {rel}: {exc}", file=sys.stderr)
            if failed:
                # Keep the entry (with the reason visible in the
                # GUI) instead of silently dropping the ledger
                # record for files still on the server.
                entry["last_error"] = f"delete failed: {', '.join(failed)}"
                continue
            entry.pop("last_error", None)
            for local in entry.get("local_files", []):
                try:
                    Path(local).unlink(missing_ok=True)
                except OSError:
                    pass
            remove_entry(self.state, entry["key"])
        # Delivered keep-server (notes) entries: files stay by
        # design, ledger entry retires so the count means pending.
        for entry in retireable_entries(self.state):
            remove_entry(self.state, entry["key"])
        if cleared:
            self._status(f"outbox: cleared {cleared} delivered object(s)")
        return cleared

    def _mirror_sent_log(self) -> None:
        """Append sent-object lines to the WebDAV plain-text log.
        Mirror only; local state is authoritative for dedupe."""
        try:
            n = mirror_sent_log(self.state, self.client,
                                self.config.output_path, self.work_dir)
            if n:
                self._status(f"sent-object log: mirrored {n} line(s)")
        except Exception as exc:
            print(f"sent-object log mirror failed: {exc}", file=sys.stderr)

    def _send_due_planning_reminders(self) -> None:
        """Monday 8:30 AM weekly/monthly planning reminders.

        The 2-minute poll is the scheduler (no extra daemon):
        future weeks hold in state until due, current ongoing
        week sends on the next poll, finished weeks never email. Runs even on no-change polls.
        """
        try:
            from .planning import send_due_reminders
            now = self.now_fn() if self.now_fn else None
            sent = send_due_reminders(
                self.state, self.config.email,
                smtp_factory=self.smtp_factory, now=now)
            if sent:
                _stats.record_emails(sent)
                self._status(
                    f"planning reminders: sent {sent} week-ahead email(s)")
                self.state.save()
        except Exception as exc:
            print(f"planning reminder send failed: {exc}",
                  file=sys.stderr)

    def poll_once(self) -> RunResult | None:
        """One poll, timed and counted (stats for nerds).

        The snapshot lands in state["last_run_stats"] for the GUI
        card even on no-change/error polls; counters are bumped
        in-memory by hooks (ocr.py, delivery below), so overhead
        is a state save the poll already does anyway.
        """
        run = _stats.start_run("poll")
        # Crop cache is per-poll: identical crops within the poll
        # dedupe, nothing carries into the next poll's ink.
        from .ocr import clear_ocr_cache
        clear_ocr_cache()
        try:
            result = self._poll_once()
        except BaseException:
            _stats.record_error()
            _stats.finish_run(self.state, outcome="error")
            raise
        if result is not None:
            run.pages_touched = len(result.changed)
            run.days_emitted = len(
                [d for d in result.days if not d.skipped_erasure])
            run.page_results = len(result.pages)
            # Glyph transcription tags are per route; count each
            # day's union once, kinds parsed from the tag text
            # ("✉ envelope [zone=...]" -> "envelope").
            for day in result.days:
                tags = {t for route_tags in (day.glyph_tags or {}).values()
                        for t in route_tags}
                _stats.record_glyphs(
                    t.split(" [", 1)[0].rsplit(" ", 1)[-1] for t in tags)
        _stats.finish_run(
            self.state,
            outcome="changed" if result is not None else "no-change")
        return result

    def _poll_once(self) -> RunResult | None:
        """One check of every configured planner.

        Returns the merged run result (days merged by date, later
        planner wins), or None if nothing changed. One planner failing
        (e.g. not uploaded yet) does not block the others; its etag is
        not advanced, so it retries next poll.
        """
        # Queued deliveries retry even when the planners are unchanged.
        retention = self.config.retention or RetentionConfig()
        self._send_due_planning_reminders()
        try:
            _stats.record_emails(retry_pending_deliveries(
                self.config.email, self.state, self.smtp_factory) or 0)
            _stats.record_retries(retry_pending_google(
                self.config.google, self.state, self.google_client) or 0)
            _stats.record_retries(retry_pending_graph(
                self.config.graph, self.state, self.graph_client) or 0)
            _stats.record_retries(retry_pending_caldav(
                self.config.caldav, self.state, self.caldav_client) or 0)
            self._clear_outbox()
            self._mirror_sent_log()
            prune_history(self.state, retention.log_days)
            self.state.save()
        except Exception as exc:
            print(f"pending-delivery retry failed: {exc}", file=sys.stderr)
        paths = list(self.config.planner_files)
        discovered_paths: set[str] = set()
        results: list[RunResult] = []
        errors: list[Exception] = []
        for folder in self.config.planner_folders:
            # Auto-discovery: every PDF directly in the folder, each
            # with its own scoped baseline. A deleted file simply
            # stops being polled; its state and delivered objects are
            # left untouched (re-adding it resumes its baseline).
            try:
                discovered = self.client.list_dir(folder)
            except Exception as exc:
                errors.append(exc)
                print(f"planner folder listing failed for {folder}: {exc}", file=sys.stderr)
                continue
            for path in discovered:
                # Folder mode only: direct-child PDFs, never the
                # Extracts output subtree (output may live inside
                # the planner folder) and never nested files.
                rel = path[len(folder) + 1 :] if path.startswith(folder + "/") else path
                output = self.config.output_path.strip("/")
                if (
                    not path.lower().endswith(".pdf")
                    or "/" in rel
                    or path == output
                    or path.startswith(output + "/")
                    or "extracts" in [part.lower() for part in rel.split("/")[:-1]]
                ):
                    continue
                discovered_paths.add(path)
                if path not in paths:
                    paths.append(path)
        # Single explicit planner keeps the historical top-level
        # state and flat Extracts layout; several planners (or folder
        # mode, even with one file today) each get a scoped
        # baseline/profile/etag and their own Extracts/<stem>/ tree.
        if _stats.current() is not None:
            _stats.current().planners_checked = len(paths)
        single = len(paths) == 1 and not self.config.planner_folders
        prefixes = {} if single else output_prefixes(paths)
        # Flood guard across planners: one poll emits at most
        # max_days_per_poll days total, and the same date/UID/route
        # is delivered once per poll no matter how many planner
        # variants carry it. Deferred planners keep their ETag, so
        # they retry next poll (queued, not lost, not flooded).
        emitted = 0
        seen_delivery: set = set()
        for path in paths:
            remaining = self.config.max_days_per_poll - emitted
            if remaining < 1:
                self._status(
                    f"flood guard: per-poll cap {self.config.max_days_per_poll} "
                    f"day(s) reached; deferring {path} to next poll",
                    level="error",
                )
                continue
            pstate = self.state if single else self.state.for_planner(path)
            try:
                result = self._poll_planner(
                    path,
                    pstate,
                    multi=not single,
                    output_prefix=prefixes.get(path),
                    ignore_nonplanner=path in discovered_paths,
                    max_days=remaining,
                    seen_delivery=seen_delivery,
                )
            except FloodGuardError as exc:
                errors.append(exc)
                self._status(f"flood guard: {path}: {exc}", level="error")
                if single:
                    raise
                continue
            except Exception as exc:
                if single:
                    raise
                errors.append(exc)
                print(f"poll failed for {path}, will retry: {exc}", file=sys.stderr)
                continue
            if result is not None:
                results.append(result)
                emitted += len([d for d in result.days if not d.skipped_erasure]) + len(
                    result.pages
                )
        # Newly scheduled past/current-week reminders send this
        # same poll, not the next one.
        self._send_due_planning_reminders()
        if not results:
            if errors and len(errors) == len(paths):
                raise errors[0]
            return None
        merged = RunResult(
            changed=[c for r in results for c in r.changed],
            days=list({d.date: d for r in results for d in r.days}.values()),
            pages=[pg for r in results for pg in r.pages],
            unmapped_changed=[c for r in results for c in r.unmapped_changed],
            initialized=all(r.initialized for r in results),
            swapped=any(r.swapped for r in results),
            profile=results[-1].profile,
        )
        merged.days.sort(key=lambda d: d.date)
        return merged

    def _checklist_clients(self):
        from .caldav_adapter import CaldavClient
        from .google_adapter import GoogleClient

        google = self.google_client or (
            GoogleClient(self.config.google)
            if self.config.google and self.config.google.enabled else None)
        caldav = self.caldav_client or (
            CaldavClient(self.config.caldav)
            if self.config.caldav and self.config.caldav.enabled else None)
        return google, caldav

    def _checklist_heal(self, pstate) -> None:
        """One sync-only pass after a heal-logic upgrade, even on
        a no-change poll: Pull+Poll with no new ink must still
        heal duplicate Google tasks / suppress plain duplicates
        (2026-12-24). Gated by CHECKLIST_HEAL_VERSION in state so
        ordinary no-change polls do no Google/CalDAV work."""
        from .checklist import ChecklistConfig
        from .checklist_sync import (CHECKLIST_HEAL_VERSION,
                                     checklist_state, sync_tasks)

        cfg = ChecklistConfig.from_env()
        if not cfg.enabled:
            return
        cs = checklist_state(pstate)
        if cs.get("heal_version") == CHECKLIST_HEAL_VERSION:
            return
        try:
            google, caldav = self._checklist_clients()
            synced = sync_tasks(pstate, cfg, caldav, google, force=True)
            cs["heal_version"] = CHECKLIST_HEAL_VERSION
            self.state.save()
            self._status(f"checklist heal v{CHECKLIST_HEAL_VERSION}: "
                         f"sync={synced}")
        except Exception as exc:
            self._status(f"checklist heal failed (planner unaffected): {exc}",
                         level="error")

    def _checklist_poll(self, staging, pstate, changed_pages=None) -> None:
        """Checklist reading+sync rides the poll (BPS_CHECKLIST=on).
        Never blocks planner delivery; failures log and retry next poll."""
        from .checklist import ChecklistConfig
        cfg = ChecklistConfig.from_env()
        if not cfg.enabled:
            return
        try:
            import pymupdf as _pm
            from .checklist_sync import (CHECKLIST_HEAL_VERSION,
                                         apply_observations, checklist_state,
                                         read_planner_checklist,
                                         read_todo_checklist, sync_tasks,
                                         write_mirrors)
            google, caldav = self._checklist_clients()
            titles = []
            if google is not None:
                try:
                    titles = [i.get("title","") for i in google.list_checklist_tasks()
                              if i.get("status") != "completed"]
                except Exception:
                    titles = []
            doc = _pm.open(staging)
            try:
                # OCR must actually run: without ocr_fn every
                # title was the generic fallback (2026-12-24 flood).
                from .notes_ocr import notes_ocr_mode
                from .ocr import ocr_disabled, ocr_fn_for_cmd
                ocr_fn = None
                if notes_ocr_mode() == "on" or not ocr_disabled(
                        cmd=self.config.ocr_cmd):
                    # Same cache key as the pipeline's closure:
                    # identical Top Priorities crops already read
                    # for the email checklist are not re-OCR'd.
                    ocr_fn = ocr_fn_for_cmd(self.config.ocr_cmd,
                                            force=True)
                obs = read_planner_checklist(
                    doc, cfg, ocr_fn=ocr_fn,
                    changed_pages=changed_pages)
            finally:
                doc.close()
            if cfg.todo_path:
                todo_local = self.work_dir / "staging" / "todo-checklist.pdf"
                try:
                    self.client.download(cfg.todo_path, todo_local)
                    stem = cfg.todo_path.rsplit("/",1)[-1].rsplit(".",1)[0]
                    tdoc = _pm.open(todo_local)
                    try:
                        obs += read_todo_checklist(tdoc, stem, cfg)
                    finally:
                        tdoc.close()
                except Exception as exc:
                    self._status(f"checklist to-do PDF read failed: {exc}", level="error")
            summary = apply_observations(
                pstate, obs, cfg, google_titles=titles,
                allow_backfill=self.config.allow_backfill)
            synced = sync_tasks(pstate, cfg, caldav, google)
            checklist_state(pstate)["heal_version"] = CHECKLIST_HEAL_VERSION
            _stats.record_tasks(google=synced.get("google", 0),
                                caldav=synced.get("caldav", 0),
                                skipped=synced.get("google_skipped", 0))
            mirrors = write_mirrors(pstate, cfg, self.client, self.work_dir)
            self.state.save()
            self._status(f"checklist: {summary} sync={synced} mirrors={mirrors}")
        except Exception as exc:
            self._status(f"checklist poll failed (planner unaffected): {exc}",
                         level="error")

    def _poll_planner(
        self,
        planner_path: str,
        pstate: State,
        multi: bool = False,
        output_prefix: str | None = None,
        ignore_nonplanner: bool = False,
        max_days: int | None = None,
        seen_delivery: set | None = None,
    ) -> RunResult | None:
        retention = self.config.retention or RetentionConfig()
        etag = self.client.etag(planner_path)
        # An ignored marker from an older classifier version does
        # not skip: detection may have learned this layout since
        # (e.g. MOS dailycal), so retry once after upgrading.
        ignored_current = (
            etag is not None
            and etag == pstate.data.get("ignored_etag")
            and pstate.data.get("ignored_version") == PAGEMAP_VERSION
        )
        if etag is None or etag == pstate.data.get("webdav_etag") or ignored_current:
            # No new ink, but a heal-logic upgrade still gets its
            # one sync-only pass (Pull+Poll healing duplicates).
            if etag is not None and not ignored_current:
                self._checklist_heal(pstate)
            return None
        # Stability wait: don't grab the file mid-upload from the BOOX.
        self.sleep(self.config.stability_wait)
        if self.client.etag(planner_path) != etag:
            return None  # still changing; next poll will catch it

        if multi:
            slug = "".join(c if c.isalnum() else "-" for c in planner_path).strip("-")
            staging = self.work_dir / "staging" / f"{slug}.pdf"
        else:
            staging = self.work_dir / "staging" / "planner.pdf"
        # Capture/replay fixture (fixture.py): when armed, the
        # pre-download staging file is the prior planner version --
        # preserve it before download overwrites it, then snapshot
        # planner + state-before before process() advances anything.
        from .fixture import armed_capture, capture_from_poll

        capture_baseline = None
        if armed_capture(self.state) is not None and staging.exists():
            capture_baseline = staging.with_suffix(".capture-baseline.pdf")
            capture_baseline.parent.mkdir(parents=True, exist_ok=True)
            capture_baseline.write_bytes(staging.read_bytes())
        self.client.download(planner_path, staging)
        out_dir = self.work_dir / "out"
        override = self.config.planner_route_for(planner_path)
        if armed_capture(self.state) is not None:
            try:
                captured = capture_from_poll(
                    self.state,
                    planner_path=planner_path,
                    staging_pdf=staging,
                    baseline_pdf=capture_baseline,
                    etag=etag,
                    output_prefix=output_prefix,
                    force_work=bool(override and override[0] == "all"),
                    allow_backfill=self.config.allow_backfill,
                    max_days_per_run=max_days or self.config.max_days_per_poll,
                )
                if captured is not None:
                    self._status(
                        f"fixture captured: {captured} "
                        f"(replay: boox-planner-sync fixture replay {captured})"
                    )
            except Exception as exc:  # capture must not block delivery
                self._status(
                    f"fixture capture failed (still armed): {exc}", level="error"
                )
        try:
            result = process(
                staging,
                out_dir,
                pstate,
                extract_base_url=self.config.extract_base_url,
                ocr_cmd=self.config.ocr_cmd,
                ocr_enabled=self.config.ocr_enabled,
                glyph_ocr=self.config.glyph_ocr,
                force_work=bool(override and override[0] == "all"),
                output_prefix=output_prefix,
                planner_name=planner_path,
                allow_backfill=self.config.allow_backfill,
                defer_note_ocr=True,
                max_days_per_run=max_days or self.config.max_days_per_poll,
            )
        except FloodGuardError:
            raise  # never an ignored non-planner; ETag stays queued
        except (PageMapError, RuntimeError) as exc:
            if not ignore_nonplanner:
                raise
            # Folder mode: a PDF that is not a planner (memo, extract,
            # random upload) is ignored, not an error every poll. Its
            # etag is remembered so it is not re-downloaded until it
            # changes; explicit planner paths still fail loudly.
            pstate.data["ignored_etag"] = etag
            pstate.data["ignored_reason"] = str(exc)
            pstate.data["ignored_version"] = PAGEMAP_VERSION
            self.state.save()
            self._status(
                f"ignoring non-planner PDF in planner folder: {planner_path} ({exc})"
            )
            return None
        # Changed pages only: whole-planner scans re-surfaced
        # historical ink as new tasks every poll after baseline.
        self._checklist_poll(
            staging, pstate,
            changed_pages=set(result.changed))
        # No duplicate same date/UID/route delivery in one poll:
        # several planner variants carrying the same ink deliver
        # once (the 99-email/66-date second-pass flood). First
        # planner wins delivery; duplicate copies still upload to
        # their own Extracts/<stem>/ tree and ledger in the outbox
        # (marked delivered below, since the first copy delivered),
        # and their baseline advanced in process(), so they do not
        # re-fire next poll.
        duplicate_day_ids: set[int] = set()
        duplicate_page_ids: set[int] = set()
        if seen_delivery is not None:
            for day in result.days:
                if day.skipped_erasure:
                    continue
                uids = list(getattr(day, "event_uids", None) or [])
                keys = {
                    (day.date.isoformat(), uid, route)
                    for uid in uids
                    for route in (day.routes or ["personal"])
                } or {(day.date.isoformat(), "", route) for route in (day.routes or ["personal"])}
                if keys and keys <= seen_delivery:
                    duplicate_day_ids.add(id(day))
                    self._status(
                        f"duplicate delivery suppressed this poll: {day.date.isoformat()} "
                        f"UID(s) {', '.join(uids) or '-'} already delivered "
                        f"from another planner ({planner_path})"
                    )
                    continue
                seen_delivery |= keys
            for page in result.pages:
                key = (
                    "page",
                    page.kind,
                    page.page,
                    tuple(page.routes or ["personal"]),
                    tuple((r.get("start", ""), r.get("end", "")) for r in page.ranges),
                )
                if key in seen_delivery:
                    duplicate_page_ids.add(id(page))
                    self._status(
                        f"duplicate page delivery suppressed this poll: {page.kind} "
                        f"page {page.page + 1} ({planner_path})"
                    )
                    continue
                seen_delivery.add(key)
        deliver_days = [d for d in result.days if id(d) not in duplicate_day_ids]
        deliver_pages = [pg for pg in result.pages if id(pg) not in duplicate_page_ids]
        email_config = self.config.email
        if override and email_config is not None:
            from dataclasses import replace as _replace

            email_config = _replace(email_config, email_to_work=override[1])
        # Upload to the outbox, ledger every object, then deliver.
        uploaded: set = set()
        configured = self._configured_adapters()
        if override:
            configured["email_work"] = bool(
                email_config and email_config.enabled and email_config.recipients_for("work")
            )

        def upload(local):
            if local is None or local in uploaded:
                return None
            uploaded.add(local)
            rel = local.relative_to(out_dir).as_posix()
            self.client.upload(local, f"{self.config.output_path}/{rel}")
            return rel

        for day in result.days:
            if day.skipped_erasure:
                continue
            locals_ = [
                day.extract_path,
                day.work_extract_path,
                day.ics_path,
                *getattr(day, "route_ics_paths", {}).values(),
                day.ocr_path,
                *day.timed_ics_paths,
                *day.session_extract_paths,
                *getattr(day, "cancellation_ics_paths", []),
            ]
            rels = [r for r in (upload(local) for local in locals_) if r]
            # Required adapters cover the new routes, per-task routes,
            # and removed routes whose copies must be cancelled/deleted
            # before the outbox entry may clear.
            all_routes = list(
                dict.fromkeys(
                    [
                        *day.routes,
                        *getattr(day, "removed_routes", []),
                        *[r for t in day.tasks for r in t.get("routes", [])],
                        *[c.get("route") for c in getattr(day, "cancellations", [])],
                    ]
                )
            )
            # CalDAV carries work tasks only: require it solely when
            # this day actually has work tasks / task cancellations,
            # else a task-free work day would pin the outbox forever.
            day_configured = dict(configured)
            if not has_work_tasks(day):
                day_configured["caldav"] = False
            add_entry(
                self.state,
                f"{output_prefix}:{day.date.isoformat()}"
                if output_prefix
                else day.date.isoformat(),
                files=rels,
                local_files=[str(local) for local in locals_ if local is not None],
                routes=all_routes,
                required=required_adapters(all_routes, day_configured),
            )
        for page in result.pages:
            locals_ = [
                page.extract_path,
                *page.range_ics_paths,
                *getattr(page, "entry_ics_paths", []),
            ]
            rels = [r for r in (upload(local) for local in locals_) if r]
            add_entry(
                self.state,
                f"{output_prefix}:page-{page.page + 1}"
                if output_prefix
                else f"page-{page.page + 1}",
                files=rels,
                local_files=[str(local) for local in locals_ if local is not None],
                routes=page.routes,
                required=required_adapters(page.routes, configured),
                # Untied notes stay on the server even after delivery.
                keep_server=page.kind in ("note", "notes-index"),
            )
        # Delivery after upload; failures queue and objects stay.
        try:
            detail = deliver_days_detailed(
                email_config,
                deliver_days,
                smtp_factory=self.smtp_factory,
                extract_base_url=self.config.extract_base_url,
                state=self.state,
            )
            _stats.record_emails(sum(
                1 for routes_sent in detail.values()
                for ok in routes_sent.values() if ok))
            # Indexed/general notes (Sean, 2026-12-25): ALL pages
            # touched in this poll dump into ONE aggregate email,
            # produced by a separate async processor job so long
            # full-page OCR never blocks the day job above. The
            # job is spawned after the final state save below
            # (detached subprocess; a thread would die with this
            # oneshot poll). Previously pages never emailed at all.
            if email_config is not None and email_config.enabled:
                from .notes_job import create_job
                try:
                    job_path = create_job(
                        staging, deliver_pages, self.state.path,
                        self.work_dir / "notes-jobs",
                        output_prefix=output_prefix or "")
                except Exception as exc:
                    job_path = None
                    print(f"indexed notes job creation failed: {exc}",
                          file=sys.stderr)
                if job_path is not None:
                    self._pending_notes_jobs.append(job_path)
                    self._status(
                        f"indexed notes: {len([p for p in deliver_pages if p.kind in ('note', 'notes-index')])} "
                        "page(s) queued to async notes job "
                        "(one aggregate email)")
            for iso, routes_sent in detail.items():
                # Invite + cancellation to the same route are one
                # adapter: delivered only when every job for it sent.
                by_route: dict[str, list[bool]] = {}
                for key, ok in routes_sent.items():
                    base = key.removeprefix("cancel:")
                    by_route.setdefault(base, []).append(ok)
                for route, oks in by_route.items():
                    if oks and all(oks):
                        key = f"{output_prefix}:{iso}" if output_prefix else iso
                        mark_delivered(self.state, key, f"email:{route}")
            _n, google_days, google_pages = sync_google_detailed(
                self.config.google,
                deliver_days,
                deliver_pages,
                state=self.state,
                client=self.google_client,
            )
            for key in google_days | google_pages:
                mark_delivered(
                    self.state, f"{output_prefix}:{key}" if output_prefix else key, "google"
                )
            sync_keep_notes(
                self.config.google, deliver_pages, state=self.state, client=self.google_client
            )
            for iso in sync_graph_detailed(
                self.config.graph,
                deliver_days,
                deliver_pages,
                state=self.state,
                client=self.graph_client,
            ):
                mark_delivered(
                    self.state, f"{output_prefix}:{iso}" if output_prefix else iso, "graph"
                )
            # Graph note pages: delivered markers mean page payload done.
            for page in deliver_pages:
                if page.kind in ("note", "notes-index") and "work" in page.routes:
                    if not any(
                        entry.get("key") == f"page-{page.page + 1}"
                        for entry in self.state.data.get("pending_graph") or []
                    ):
                        key = f"page-{page.page + 1}"
                        mark_delivered(
                            self.state,
                            f"{output_prefix}:{key}" if output_prefix else key,
                            "graph",
                        )
            for iso in sync_caldav_detailed(
                self.config.caldav,
                deliver_days,
                state=self.state,
                client=self.caldav_client,
            ):
                mark_delivered(
                    self.state, f"{output_prefix}:{iso}" if output_prefix else iso, "caldav"
                )
            # Duplicate copies: first copy delivered (or queued
            # once), so their outbox entries count as delivered and
            # clear normally instead of pinning the server copies.
            ledger = self.state.data.get("outbox") or {}
            for day in result.days:
                if id(day) in duplicate_day_ids:
                    key = (
                        f"{output_prefix}:{day.date.isoformat()}"
                        if output_prefix
                        else day.date.isoformat()
                    )
                    for adapter in (ledger.get(key) or {}).get("required", []):
                        mark_delivered(self.state, key, adapter)
            for page in result.pages:
                if id(page) in duplicate_page_ids:
                    key = (
                        f"{output_prefix}:page-{page.page + 1}"
                        if output_prefix
                        else f"page-{page.page + 1}"
                    )
                    for adapter in (ledger.get(key) or {}).get("required", []):
                        mark_delivered(self.state, key, adapter)
            self._clear_outbox()
        except Exception as exc:  # adapters already swallow per-item
            print(f"delivery failed: {exc}", file=sys.stderr)
        # Opt-in retention pruning (never fails the poll).
        try:
            removed = prune_local(out_dir, retention) + prune_webdav(
                self.client, self.config.output_path, retention
            )
            if removed:
                verb = "would prune" if retention.dry_run else "pruned"
                self._status(f"retention: {verb} {len(removed)} old output file(s)")
        except Exception as exc:
            print(f"retention pruning failed: {exc}", file=sys.stderr)
        # A planner that processes successfully is registered: drop
        # any stale ignored marker from an earlier bad upload, and
        # say so in the log -- in folder mode with many variant
        # files, "no change" alone cannot show which planners the
        # poller actually knows about.
        pstate.data.pop("ignored_etag", None)
        pstate.data.pop("ignored_reason", None)
        pstate.data.pop("ignored_version", None)
        if multi:
            if result.initialized:
                extra = (
                    f"; suppressed {result.suppressed_historical_days} historical "
                    f"day(s)/{result.suppressed_historical_pages} ink page(s), "
                    "no email (backfill is opt-in: BPS_ALLOW_BACKFILL=on)"
                    if result.suppressed_historical_pages
                    else ""
                )
                self._status(f"registered planner (baseline): {planner_path}{extra}")
            elif result.days or result.pages:
                # Touched pages only: never list the whole planner.
                touched = [str(p + 1) for p in result.changed]
                shown = ",".join(touched[:50])
                if len(touched) > 50:
                    shown += f",+{len(touched) - 50} more"
                self._status(
                    f"processed planner: {planner_path} "
                    f"(touched page(s) {shown or '-'}; "
                    f"{len(result.days)} day(s), {len(result.pages)} page(s))"
                )
            for day in result.days:
                if getattr(day, "conflict", None):
                    self._status(
                        f"conflict {day.date.isoformat()}: {day.conflict} ({planner_path})",
                        level="warning",
                    )
        self._mirror_sent_log()
        # Advance the trigger only after everything above succeeded.
        pstate.data["webdav_etag"] = etag
        self.state.save()
        # Spawn async indexed-notes jobs only now: the job loads
        # state itself to mark outbox delivery, so it must not
        # race this poll's final save.
        while self._pending_notes_jobs:
            job_path = self._pending_notes_jobs.pop(0)
            try:
                if self.notes_job_runner is not None:
                    self.notes_job_runner(job_path)
                else:
                    from .notes_job import spawn_job
                    spawn_job(job_path)
            except Exception as exc:
                # Spawn failure must not lose the notes: run inline
                # (slow, but correct) rather than dropping the job.
                print(f"notes job spawn failed, running inline: {exc}",
                      file=sys.stderr)
                try:
                    from .notes_job import run_job
                    run_job(job_path, smtp_factory=self.smtp_factory,
                            email_config=email_config)
                except Exception as inline_exc:
                    print(f"indexed notes job failed: {inline_exc}",
                          file=sys.stderr)
        return result

    def run_forever(self) -> None:
        while True:
            try:
                self.poll_once()
            except Exception as exc:  # keep polling; state was not advanced
                self._status(f"poll failed, will retry: {exc}", level="error")
            finally:
                # Model-once-per-poll: stop the persistent OCR
                # engine so it does not hold RAM between polls.
                from .ocr import close_ocr_engine
                close_ocr_engine(reset=True)
            self.sleep(self.config.poll_interval)

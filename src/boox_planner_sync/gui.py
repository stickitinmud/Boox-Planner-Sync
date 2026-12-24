"""Responsive LAN web GUI (stdlib only, no dependencies).

    boox-planner-sync gui            # http://<host>:8766/

One page, phone-friendly: status, big Pull+Poll / Poll Now buttons,
logs, pending queue, planner list, route info. Served by
http.server.ThreadingHTTPServer from the checkout on the poller box,
so it works from a phone browser on the same LAN -- no APK, no
Termux, no extra packages.

Config (env / .env):
    BPS_GUI_HOST   bind address   (default 0.0.0.0, LAN-visible)
    BPS_GUI_PORT   port           (default 8766)
    BPS_GUI_TOKEN  optional shared token; when set, every /api/*
                   call must send it (X-BPS-Token header). The page
                   shell itself carries no data and asks for the
                   token once, keeping it in localStorage.
    BPS_GUI_REPO   checkout path  (default: current directory)

Security notes: this is a LAN control panel, not an internet service.
It can run `git pull` + install + poll, so do not port-forward it.
Set BPS_GUI_TOKEN if the LAN is shared. POST actions additionally
require an X-BPS-GUI header, which a cross-site form cannot send.
Secrets are never returned: status uses an allowlist of config keys
and only reports whether adapters are configured.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import __version__
from .envfile import parse_env_file
from .stats import sanitize as _sanitize_stats

DEFAULT_HOST = "0.0.0.0"  # noqa: S104 - LAN panel by design; see docstring
DEFAULT_PORT = 8766

# Pending-delivery queues in state.json -> friendly adapter name.
PENDING_QUEUES = {
    "pending_deliveries": "email",
    "pending_google": "google",
    "pending_graph": "graph",
    "pending_caldav": "caldav",
}

# Config keys safe to show verbatim. Everything else is reported as
# a boolean "configured" flag only -- passwords/tokens never leave.
SAFE_CONFIG_KEYS = (
    "BPS_PLANNER_PATH",
    "BPS_PLANNER_DIR",
    "BPS_PLANNER_ROUTES",
    "BPS_OUTPUT_PATH",
    "BPS_EMAIL_TO",
    "BPS_EMAIL_TO_WORK",
    "BPS_EMAIL_FOLDER",
    "BPS_EMAIL_WORK_ONLY",
    "BPS_EMAIL_PLAIN",
    "BPS_EMAIL_HTML",
    "BPS_EMAIL_FORMAT",
    "BPS_GOOGLE_CALENDAR_NAME",
    "BPS_CALDAV_LIST",
    "BPS_OCR",
)

Runner = Callable[..., subprocess.CompletedProcess]

# A log line that counts as "the last known error" for the Copy
# Last Error button: explicit failures plus the non-planner
# rejection, which is how a planner silently not registering shows
# up in the journal.
ERROR_LINE_RE = re.compile(
    r"\b(error|failed|failure|fail|exception|traceback|denied|refused)\b"
    r"|ignoring non-planner",
    re.IGNORECASE,
)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# planner-task-2027-01-13-tp3@boox-planner-sync (tph = hand-drawn)
_UID_PROV_RE = re.compile(
    r"^planner-task-(\d{4}-\d{2}-\d{2})-tp(h?)(\d+)@")


def _mismatch_provenance(mismatch: dict, task: dict | None) -> dict:
    """Where the ink behind a mismatch is.

    New records carry provenance from read time. Old records
    backfill from the task record (provenance + source stored
    at creation), then from the task_uid itself (date + slot
    are encoded in it); page stays honestly unknown then --
    it was never recorded for those entries."""
    prov = dict(mismatch.get("provenance") or {})
    if not prov.get("date") and task:
        task_prov = task.get("provenance") or {}
        prov = {
            "date": task_prov.get("date"),
            "page": task_prov.get("page"),
            "slot": task_prov.get("slot", task_prov.get("row")),
            "section": {
                "planner-top-priorities": "Top Priorities",
                "todo-pdf": "To-do PDF",
            }.get(task.get("source"), task.get("source")),
            "source": task.get("source"),
            "box_source": task_prov.get("box_source"),
            "file_stem": task_prov.get("file_stem"),
        }
    if not prov.get("date"):
        match = _UID_PROV_RE.match(str(mismatch.get("task_uid") or ""))
        if match:
            prov = {"date": match.group(1), "page": None,
                    "slot": int(match.group(3)),
                    "section": "Top Priorities",
                    "source": "planner-top-priorities",
                    "box_source": "hand-drawn" if match.group(2)
                    else "printed",
                    "file_stem": None}
    # Allowlist + types: state is local, but never echo junk.
    def _int_or_none(value):
        return value if isinstance(value, int) \
            and not isinstance(value, bool) else None

    date = prov.get("date")
    return {
        "date": date if isinstance(date, str) and _DATE_RE.match(date)
        else None,
        "page": _int_or_none(prov.get("page")),
        "slot": _int_or_none(prov.get("slot")),
        "section": prov.get("section")
        if isinstance(prov.get("section"), str) else None,
        "source": prov.get("source")
        if isinstance(prov.get("source"), str) else None,
        "box_source": prov.get("box_source")
        if isinstance(prov.get("box_source"), str) else None,
        "file_stem": prov.get("file_stem")
        if isinstance(prov.get("file_stem"), str) else None,
    }


def last_error_excerpt(text: str) -> str:
    """Log lines from the last error/failure line through the end.

    Empty string when no line looks like an error.
    """
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if ERROR_LINE_RE.search(lines[index]):
            return "\n".join(lines[index:])
    return ""


def _run(argv: list[str], cwd: Path, timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
    )


class GuiApp:
    """All GUI logic, transport-independent (tests drive this + HTTP)."""

    def __init__(
        self,
        repo: Path | None = None,
        state_path: Path | None = None,
        environ: Mapping[str, str] | None = None,
        runner: Runner | None = None,
        dav_client=None,
    ) -> None:
        self.repo = (repo or Path.cwd()).resolve()
        self.state_path = state_path or (self.repo / "state" / "state.json")
        self.environ = dict(os.environ if environ is None else environ)
        self.runner: Runner = runner or _run
        self._action_lock = threading.Lock()
        self.last_action: dict | None = None
        # Identifies this GUI process. After a Pull+Poll restart the
        # page waits for a *different* boot id before reloading, so
        # it cannot reload into the old process still answering
        # during the restart delay.
        self.boot_id = uuid.uuid4().hex
        self._dav_client = dav_client

    # -- config / state -------------------------------------------------

    def config(self) -> dict[str, str]:
        """Effective BPS_* config: .env in the repo wins over environ."""
        cfg = {k: v for k, v in self.environ.items() if k.startswith("BPS_")}
        env_file = self.repo / ".env"
        if env_file.is_file():
            cfg.update(parse_env_file(env_file.read_text()))
        return cfg

    def set_work_email_only(self, enabled: bool) -> dict:
        """Persist BPS_EMAIL_WORK_ONLY in the repo .env.

        Other lines (secrets included) are preserved verbatim;
        the key is replaced in place or appended. The poller
        loads .env authoritatively, so the next poll respects it
        with no service restart. Refuses to enable without a
        work address -- that would silently drop all email.
        """
        if enabled and not (self.config().get("BPS_EMAIL_TO_WORK") or "").strip():
            return {
                "ok": False,
                "work_email_only": False,
                "error": "BPS_EMAIL_TO_WORK is not set; refusing to "
                "enable work-email-only (all email would be dropped)",
            }
        self._persist_env(
            {"BPS_EMAIL_WORK_ONLY": "on" if enabled else "off"})
        return {"ok": True, "work_email_only": enabled}

    def _persist_env(self, updates: dict[str, str]) -> None:
        """Replace/append keys in repo .env, other lines verbatim
        (secrets included). Poller loads .env authoritatively, so
        settings apply next poll with no restart."""
        env_file = self.repo / ".env"
        lines = env_file.read_text().splitlines() if env_file.is_file() else []
        remaining = dict(updates)
        out = []
        for line in lines:
            stripped = line.strip()
            key = stripped.removeprefix("export ").split("=", 1)[0].strip()
            if "=" in stripped and key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
            else:
                out.append(line)
        for key, value in remaining.items():
            out.append(f"{key}={value}")
        env_file.write_text("\n".join(out) + "\n")

    def set_email_parts(self, plain: bool, html: bool) -> dict:
        """Persist BPS_EMAIL_PLAIN / BPS_EMAIL_HTML (body-part
        checkboxes). Both on = multipart/alternative. Both off
        is allowed: body falls back to clean plain text.
        Presentation only; ICS/PDF and task delivery unaffected."""
        self._persist_env({
            "BPS_EMAIL_PLAIN": "on" if plain else "off",
            "BPS_EMAIL_HTML": "on" if html else "off",
        })
        return {"ok": True, "email_plain": plain, "email_html": html,
                "email_body_fallback": not plain and not html}

    def email_parts(self) -> tuple[bool, bool]:
        from .email_delivery import email_parts_mode

        return email_parts_mode(self.config())

    @property
    def token(self) -> str:
        return self.config().get("BPS_GUI_TOKEN", "").strip()

    def check_token(self, supplied: str | None) -> bool:
        expected = self.token
        if not expected:
            return True
        return bool(supplied) and hmac.compare_digest(supplied, expected)

    def _extract_roots(self) -> list[Path]:
        """Local dirs that may hold day extract PDFs.

        Poller writes <work-dir>/out/[<planner-prefix>/]extracts/
        YYYY/MM/YYYY-MM-DD.pdf with work-dir defaulting to
        state/work next to state.json. Only these roots are ever
        searched/served -- never a caller-supplied path."""
        roots = [
            self.state_path.parent / "work" / "out",
            self.repo / "state" / "work" / "out",
            self.repo / "out",
        ]
        seen: list[Path] = []
        for root in roots:
            resolved = root.resolve()
            if resolved not in seen:
                seen.append(resolved)
        return seen

    def find_extract_pdf(self, date: str | None) -> Path | None:
        """Local extract PDF for a planner date, or None.

        The date is the only input and must be YYYY-MM-DD; the
        filename is constructed here and the resolved path must
        stay inside an extract root (no traversal, no symlinks
        out). Extracts are an outbox -- after delivery/pruning
        the local copy may be gone, hence None is normal."""
        if not date or not _DATE_RE.match(date):
            return None
        rel = Path("extracts") / date[:4] / date[5:7] / f"{date}.pdf"
        for root in self._extract_roots():
            if not root.is_dir():
                continue
            candidates = [root / rel]
            # Per-planner prefix dirs: <prefix>/extracts/...
            candidates += sorted(root.glob(f"*/{rel.as_posix()}"))
            for candidate in candidates:
                try:
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if resolved.is_file() and resolved.is_relative_to(root):
                    return resolved
        return None

    def checklist_mismatches(self) -> dict:
        """FR-11: server vs Google mismatches, out-of-whack view.

        Each item is enriched with provenance (planner date,
        page, section, slot -- backfilled from the task record
        or task_uid for pre-provenance entries, page honestly
        unknown then), the ink-crop thumbnail captured at read
        time when present, and whether the day's extract PDF
        is still on this box. Allowlisted fields only."""
        state = self.load_state()
        # checklist may live top-level or per-planner scoped
        scopes = [state] + list((state.get("planners") or {}).values()) \
            if isinstance(state.get("planners"), dict) else [state]
        raw, tasks = [], {}
        for scope in scopes:
            cs = scope.get("checklist") or {}
            raw += [m for m in cs.get("mismatches") or []
                    if isinstance(m, dict)]
            tasks.update(cs.get("tasks") or {})
        try:
            threshold = float(self.config().get(
                "BPS_CHECKLIST_FUZZY_THRESHOLD", "0.75"))
        except ValueError:
            threshold = 0.75
        from .checklist import normalize_task_title
        from .tasklist import diagnose_title_match, plausible_floor
        cumulative = {}
        for scope in scopes:
            counts = (scope.get("checklist") or {}).get(
                "mismatch_diagnosis_counts") or {}
            for k, v in counts.items():
                if isinstance(v, int) and not isinstance(v, bool):
                    cumulative[str(k)[:48]] = cumulative.get(str(k)[:48], 0) + v
        mismatches = []
        for m in raw:
            task = tasks.get(m.get("task_uid"))
            prov = _mismatch_provenance(m, task)
            # Diagnosis: stored at queue time, else computed for
            # pre-diagnosis entries so every card says why.
            diag = m.get("diagnosis")
            if not (isinstance(diag, dict) and diag.get("plain_reason")):
                bleed = bool(
                    prov.get("box_source") == "hand-drawn"
                    and prov.get("date") and prov.get("slot") is not None
                    and any(
                        t is not task
                        and (t.get("provenance") or {}).get("date")
                        == prov["date"]
                        and isinstance((t.get("provenance") or {}).get("slot"), int)
                        and abs(t["provenance"]["slot"] - prov["slot"]) <= 1
                        and normalize_task_title(t.get("title"))
                        == normalize_task_title(m.get("ocr_text"))
                        for t in tasks.values() if isinstance(t, dict)))
                diag = diagnose_title_match(
                    m.get("ocr_text") or "",
                    [c for c in m.get("candidates") or []
                     if isinstance(c, str)],
                    threshold, slot_bleed=bleed)
                stored_score = m.get("best_score")
                if (isinstance(stored_score, (int, float))
                        and stored_score < plausible_floor(threshold)
                        and diag["action"] == "queue"):
                    # Stored best score is authoritative for old
                    # entries (candidate list was truncated).
                    diag = {**diag, "category":
                            "correct-no-existing-match",
                            "action": "auto-create-new",
                            "best_score": round(float(stored_score), 3),
                            "candidates": [],
                            "plain_reason":
                            "OCR reading has no plausible existing "
                            f"Google match (best score {stored_score:.3f}). "
                            "It should not have been queued; it will "
                            "auto-dismiss on the next poll."}
            diag = {k: diag.get(k) for k in (
                "category", "action", "plain_reason", "best_candidate",
                "best_score", "second_candidate", "second_score",
                "margin", "threshold", "plausible_floor",
                "ocr_confidence", "candidates")}
            thumb = m.get("ink_thumbnail_b64")
            # PNG magic in base64 starts iVBOR; cap the payload.
            if not (isinstance(thumb, str)
                    and thumb.startswith("iVBOR")
                    and len(thumb) <= 90_000):
                thumb = None
            extract = self.find_extract_pdf(prov["date"])
            mismatches.append({
                "task_uid": m.get("task_uid"),
                "ocr_text": m.get("ocr_text"),
                "best_score": m.get("best_score"),
                "candidates": [c["title"] for c in diag.get("candidates") or []
                               if isinstance(c, dict) and c.get("title")],
                "candidate_scores": diag.get("candidates") or [],
                "diagnosis": diag,
                "reason": diag.get("category") or m.get("reason"),
                "at": m.get("at"),
                "provenance": prov,
                "provenance_known": bool(prov["date"]),
                "ink_thumbnail_b64": thumb,
                "extract_available": extract is not None,
                "extract_name": extract.name if extract else None,
            })
        return {"enabled": (self.config().get("BPS_CHECKLIST") or "off")
                .strip().lower() == "on",
                "mismatches": mismatches,
                "open": sum(1 for t in tasks.values() if t.get("state")=="open"),
                "done": sum(1 for t in tasks.values() if t.get("state")=="done"),
                "fuzzy_threshold": self.config().get(
                    "BPS_CHECKLIST_FUZZY_THRESHOLD", "0.75"),
                "diagnosis_counts": {
                    k: sum(1 for m in mismatches
                           if (m.get("diagnosis") or {}).get("category") == k)
                    for k in sorted({(m.get("diagnosis") or {}).get("category")
                                     for m in mismatches} - {None})},
                "diagnosis_counts_cumulative": cumulative}

    def resolve_checklist_mismatch(self, task_uid: str, choice: str) -> dict:
        """Per-item decision: server | google:<title> | dismiss.
        Prioritize-all is choice applied per item by the caller/UI."""
        from .checklist_sync import resolve_mismatch
        from .state import State
        state = State(self.state_path)
        ok = resolve_mismatch(state, task_uid, choice)
        if ok:
            state.save()
        return {"ok": ok, "task_uid": task_uid, "choice": choice,
                **({} if ok else {"error": "mismatch not found "
                                  "in state (already resolved?)"})}

    def load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    # -- status ----------------------------------------------------------

    def _git(self, *args: str) -> str:
        try:
            proc = self.runner(["git", *args], self.repo, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def _systemctl(self, *args: str) -> str:
        try:
            proc = self.runner(["systemctl", "--user", *args], self.repo, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def planners(self, cfg: dict[str, str], state: dict) -> list[str]:
        seen: list[str] = []
        for key in ("BPS_PLANNER_DIR", "BPS_PLANNER_PATH"):
            for entry in (cfg.get(key) or "").split(","):
                entry = entry.strip()
                if entry and entry not in seen:
                    seen.append(entry)
        for entry in sorted((state.get("planners") or {}).keys()):
            if entry not in seen:
                seen.append(entry)
        return seen

    def planner_details(self, state: dict) -> list[dict]:
        """Per-planner registration state from scoped state: a
        planner with an etag is registered (baseline taken); one
        with ignored_reason was discovered but rejected as a
        non-planner -- the reason must be visible, not silent."""
        details = []
        for path in sorted((state.get("planners") or {}).keys()):
            scope = (state.get("planners") or {}).get(path) or {}
            details.append(
                {
                    "path": path,
                    "registered": bool(scope.get("webdav_etag")),
                    "ignored_reason": scope.get("ignored_reason"),
                }
            )
        return details

    def pending(self, state: dict) -> dict:
        queues: dict[str, dict] = {}
        total = 0
        for key, name in PENDING_QUEUES.items():
            records = state.get(key) or []
            if not isinstance(records, list):
                records = []
            total += len(records)
            items = []
            for record in records[:20]:
                if isinstance(record, dict):
                    items.append(
                        {
                            k: record[k]
                            for k in ("date", "route", "attempts", "uid", "kind")
                            if k in record
                        }
                    )
            queues[name] = {"count": len(records), "items": items}
        return {"total": total, "queues": queues}

    def route_info(self, cfg: dict[str, str]) -> dict:
        """Where ink goes, without leaking credentials."""
        from .email_delivery import email_parts_mode

        email_plain, email_html = email_parts_mode(cfg)
        return {
            "email_plain": email_plain,
            "email_html": email_html,
            "personal_email": cfg.get("BPS_EMAIL_TO") or None,
            "work_email": cfg.get("BPS_EMAIL_TO_WORK") or None,
            "email_folder": cfg.get("BPS_EMAIL_FOLDER") or None,
            "work_email_only": (cfg.get("BPS_EMAIL_WORK_ONLY") or "").strip().lower()
            in ("1", "true", "yes", "on"),
            "planner_routes": cfg.get("BPS_PLANNER_ROUTES") or None,
            "graph_status": (
                "configured"
                if cfg.get("BPS_GRAPH_TOKEN_FILE")
                else "not configured - no Graph calendar/tasks/OneNote sync "
                "(set BPS_GRAPH_TOKEN_FILE via graph-auth); work copies "
                "go by email/CalDAV only"
            ),
            "adapters": {
                "email": bool(cfg.get("BPS_SMTP_HOST") and cfg.get("BPS_EMAIL_TO")),
                "work_smtp": bool(cfg.get("BPS_SMTP_WORK_HOST")),
                "google": bool(cfg.get("BPS_GOOGLE_TOKEN_FILE")),
                "graph": bool(cfg.get("BPS_GRAPH_TOKEN_FILE")),
                "caldav": bool(cfg.get("BPS_CALDAV_URL")),
                "imap_drafts": bool(cfg.get("BPS_IMAP_HOST")),
            },
            "glyphs": {
                "circled_x": "work route",
                "empty_circle_or_none": "personal route",
                "bracket": "timed appointment block",
                "top_priorities": "tasks (Google personal / CalDAV work)",
            },
        }

    def outbox_items(self, state: dict, cfg: dict) -> list[dict]:
        """Outbox ledger entries with plain reason + age.

        The bare count never moved (keep-server notes entries
        accumulate by design), which read as stuck. Each entry
        now says why it is still there and how old it is.
        """
        from .outbox import OutboxConfig, describe_entries
        try:
            clear = OutboxConfig.from_env(cfg).clear
        except Exception:
            clear = True
        return describe_entries(state, clear_enabled=clear)

    def status(self) -> dict:
        cfg = self.config()
        state = self.load_state()
        history = state.get("history") or []
        timer = self._systemctl("is-active", "boox-planner-sync.timer")
        next_run = self._systemctl(
            "list-timers", "boox-planner-sync.timer", "--no-pager", "--no-legend"
        )
        return {
            "version": __version__,
            "gui_boot": self.boot_id,
            "repo": str(self.repo),
            "git_head": self._git("rev-parse", "--short", "HEAD"),
            "git_branch": self._git("rev-parse", "--abbrev-ref", "HEAD"),
            "git_dirty": bool(self._git("status", "--porcelain")),
            "timer_active": timer or "unknown",
            "timer_next": next_run.splitlines()[0].strip() if next_run else None,
            "planners": self.planners(cfg, state),
            "planner_details": self.planner_details(state),
            "output_path": cfg.get("BPS_OUTPUT_PATH") or None,
            "days_tracked": len(state.get("days") or {}),
            "outbox_objects": len(state.get("outbox") or {}),
            "outbox_items": self.outbox_items(state, cfg),
            "pending": self.pending(state),
            "routes": self.route_info(cfg),
            "config": {k: cfg[k] for k in SAFE_CONFIG_KEYS if cfg.get(k)},
            "recent_history": history[-10:] if isinstance(history, list) else [],
            # Stats for nerds: last poll's counts/timings only,
            # allowlist-sanitized (no bodies/secrets/OCR text).
            "last_run_stats": _sanitize_stats(state.get("last_run_stats")),
            "last_action": self.last_action,
            "auth_required": bool(self.token),
            "checklist_enabled": (cfg.get("BPS_CHECKLIST") or "off")
            .strip().lower() == "on",
        }

    def file_roots(self, cfg: dict[str, str]) -> list[str]:
        """Folders the browser may list: planner folder + output.

        Derived from config only (e.g. BooxCalendar and
        BooxCalendar/Extracts); a root inside another is dropped
        because the recursive listing already covers it.
        """
        roots: list[str] = []
        if cfg.get("BPS_PLANNER_DIR"):
            roots.append(cfg["BPS_PLANNER_DIR"].strip("/"))
        for entry in (cfg.get("BPS_PLANNER_PATH") or "").split(","):
            entry = entry.strip().strip("/")
            if not entry:
                continue
            roots.append(
                entry if entry.endswith("/") else entry.rsplit("/", 1)[0] if "/" in entry else entry
            )
        if cfg.get("BPS_OUTPUT_PATH"):
            roots.append(cfg["BPS_OUTPUT_PATH"].strip("/"))
        roots = [r for r in dict.fromkeys(roots) if r]
        return [r for r in roots if not any(r != o and r.startswith(o + "/") for o in roots)]

    def _dav(self, cfg: dict[str, str]):
        if self._dav_client is not None:
            return self._dav_client
        from .webdav import Config, HttpDavClient

        return HttpDavClient(Config.from_env(cfg))

    def files(self, path: str | None = None, limit: int = 500) -> dict:
        """Recursive WebDAV listing (names/sizes/mtimes), roots only.

        Credentials come from the existing BPS_WEBDAV_* config and
        are never returned; errors are scrubbed of config values.
        """
        cfg = self.config()
        roots = self.file_roots(cfg)
        if not roots:
            return {
                "roots": [],
                "path": None,
                "entries": [],
                "error": "no planner/output folder configured",
            }
        target = (path or roots[0]).strip("/")
        if ".." in target.split("/") or not any(
            target == r or target.startswith(r + "/") for r in roots
        ):
            return {
                "roots": roots,
                "path": target,
                "entries": [],
                "error": "path outside planner/output folders",
            }
        # Default view: every root (planner folder already contains
        # Extracts when output lives inside it).
        targets = roots if not path else [target]
        entries: list[dict] = []
        try:
            client = self._dav(cfg)
            for root in targets:
                for entry in client.list_recursive(root):
                    href = str(entry.get("href") or "").strip("/")
                    marker = root + "/"
                    rel = href.split(marker, 1)[1] if marker in href else href
                    if not rel or rel == root:
                        continue
                    modified = entry.get("modified")
                    entries.append(
                        {
                            "path": f"{root}/{rel}",
                            "name": rel.rsplit("/", 1)[-1],
                            "is_dir": bool(entry.get("is_dir")),
                            "size": entry.get("size"),
                            "modified": modified.isoformat()
                            if hasattr(modified, "isoformat")
                            else modified,
                        }
                    )
        except (Exception, SystemExit) as exc:  # scrub config values
            message = str(exc)
            for value in cfg.values():
                if value and len(value) > 3:
                    message = message.replace(value, "<redacted>")
            return {
                "roots": roots,
                "path": target,
                "entries": [],
                "error": f"WebDAV listing failed: {message}",
            }
        entries.sort(key=lambda e: (not e["is_dir"], e["path"].lower()))
        return {
            "roots": roots,
            "path": target if path else None,
            "entries": entries[:limit],
            "truncated": len(entries) > limit,
        }

    def logs(self, lines: int = 100) -> dict:
        lines = max(1, min(lines, 500))
        try:
            proc = self.runner(
                [
                    "journalctl",
                    "--user",
                    "-u",
                    "boox-planner-sync.service",
                    "-n",
                    str(lines),
                    "--no-pager",
                ],
                self.repo,
                timeout=20,
            )
            text = (proc.stdout or "").strip()
        except (OSError, subprocess.TimeoutExpired):
            text = ""
        if text:
            return {"source": "journal", "text": text, "last_error": last_error_excerpt(text)}
        history = self.load_state().get("history") or []
        rendered = "\n".join(json.dumps(h) for h in history[-lines:])
        rendered = rendered or "(no journal and no state history yet)"
        return {
            "source": "state-history",
            "text": rendered,
            "last_error": last_error_excerpt(rendered),
        }

    # -- actions -----------------------------------------------------------

    def _poll_argv(self) -> list[str]:
        exe = self.repo / ".venv" / "bin" / "boox-planner-sync"
        if exe.exists():
            return [str(exe), "poll", "--once"]
        return [sys.executable, "-m", "boox_planner_sync.cli", "poll", "--once"]

    def _pip_argv(self) -> list[str]:
        pip = self.repo / ".venv" / "bin" / "pip"
        if pip.exists():
            return [str(pip), "install", "-e", "."]
        return [sys.executable, "-m", "pip", "install", "-e", "."]

    GUI_UNIT = "boox-planner-sync-gui.service"

    def _gui_unit_active(self) -> tuple[bool, str]:
        active = self._systemctl("is-active", self.GUI_UNIT)
        if active == "active":
            return True, ""
        return False, (
            f"GUI unit not active ({active or 'unknown'}); "
            "restart it manually to load new code"
        )

    def schedule_gui_restart(self) -> dict:
        """Restart this GUI's systemd user service, delayed.

        The running process serves old code from memory after a
        pull+install, so Pull+Poll must restart it or new buttons
        never appear. A transient systemd-run timer lives outside
        this process's cgroup, so it survives the restart. The
        HTTP handler only calls this *after* the action response
        has been written and flushed (see run_action's
        defer_gui_restart): scheduling it before responding raced
        the restart against the response and the phone showed
        "TypeError: Failed to fetch" for a poll that had actually
        succeeded (Klopper, 2026-12-24 21:32). Manual
        (non-systemd) runs are reported, not restarted into a
        duplicate instance.
        """
        active, reason = self._gui_unit_active()
        if not active:
            return {"scheduled": False, "reason": reason}
        argv = [
            "systemd-run",
            "--user",
            "--on-active=2s",
            "--collect",
            "systemctl",
            "--user",
            "restart",
            self.GUI_UNIT,
        ]
        try:
            proc = self.runner(argv, self.repo, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"scheduled": False, "reason": str(exc)}
        if proc.returncode != 0:
            return {
                "scheduled": False,
                "reason": ((proc.stdout or "") + (proc.stderr or "")).strip()[-500:],
            }
        return {"scheduled": True, "reason": "GUI restarting; page reloads itself"}

    def action_commands(self, action: str) -> list[list[str]]:
        if action == "poll":
            return [self._poll_argv()]
        if action == "pull-poll":
            return [["git", "pull"], self._pip_argv(), self._poll_argv()]
        if action == "restart-gui":
            return []
        raise ValueError(f"unknown action: {action}")

    def run_action(
        self, action: str, *, defer_gui_restart: bool = False
    ) -> dict:
        """Run pull/poll steps in order; stop at the first failure.

        Pull+Poll auto-restarts the GUI when pull+install succeeded
        (even if the poll step failed), so the page the user is
        looking at picks up the new code without Termux. With
        defer_gui_restart the restart is only *decided* here
        (gui_restart scheduled/deferred in the result) and the
        caller must invoke schedule_gui_restart() after the HTTP
        response is flushed -- restarting first can kill the
        connection carrying the result.
        """
        commands = self.action_commands(action)
        if not self._action_lock.acquire(blocking=False):
            return {"action": action, "ok": False, "error": "another action is running"}
        steps = []
        ok = True
        try:
            for argv in commands:
                try:
                    proc = self.runner(argv, self.repo, timeout=900)
                    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
                    step_ok = proc.returncode == 0
                except (OSError, subprocess.TimeoutExpired) as exc:
                    output, step_ok = str(exc), False
                steps.append({"command": " ".join(argv), "ok": step_ok, "output": output[-4000:]})
                if not step_ok:
                    ok = False
                    break
        finally:
            self._action_lock.release()
        result = {"action": action, "ok": ok, "steps": steps}
        install_ok = action == "pull-poll" and len(steps) >= 2 and steps[1]["ok"]
        if action == "restart-gui" or install_ok:
            if defer_gui_restart:
                active, reason = self._gui_unit_active()
                result["gui_restart"] = {
                    "scheduled": active,
                    "deferred": active,
                    "reason": (
                        "GUI restarting after this response; "
                        "page reloads itself"
                        if active
                        else reason
                    ),
                }
            else:
                result["gui_restart"] = self.schedule_gui_restart()
            if action == "restart-gui":
                result["ok"] = bool(result["gui_restart"]["scheduled"])
        self.last_action = result
        return result


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>boox-planner-sync</title>
<style>
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;margin:0;padding:1rem;max-width:56rem;margin-inline:auto}
h1{font-size:1.25rem;margin:.2rem 0 1rem}
h2{font-size:1rem;margin:1.4rem 0 .5rem}
button{font-size:1.05rem;padding:.9rem 1rem;border-radius:.6rem;border:1px solid #888;
 background:#2563eb;color:#fff;flex:1;min-height:3.2rem;cursor:pointer}
button.secondary{background:transparent;color:inherit}
button:disabled{opacity:.5}
.row{display:flex;gap:.6rem;flex-wrap:wrap}
.card{border:1px solid #8884;border-radius:.6rem;padding:.8rem;margin:.5rem 0}
pre{white-space:pre-wrap;word-break:break-word;font-size:.8rem;max-height:22rem;overflow:auto}
.kv{display:grid;grid-template-columns:auto 1fr;gap:.25rem .8rem;font-size:.95rem}
.kv b{font-weight:600}
.muted{opacity:.7}.bad{color:#dc2626}.good{color:#16a34a}
@media (max-width:600px){.row{flex-direction:column}button{width:100%}}
</style></head><body>
<h1>boox-planner-sync <span class="muted" id="version"></span></h1>
<div class="row">
 <button id="pullpoll">Pull + Poll</button>
 <button id="poll" class="secondary">Poll Now</button>
 <button id="restart-gui" class="secondary">Restart GUI</button>
 <button id="refresh" class="secondary">Refresh</button>
</div>
<pre id="action" aria-live="polite"></pre>
<h2>Status</h2><div class="card kv" id="status">loading...</div>
<h2>Stats for nerds (last poll)</h2><div class="card kv" id="stats">loading...</div>
<h2>Pending queue</h2><div class="card" id="pending">loading...</div>
<h2>Outbox (Extracts ledger)</h2><div class="card" id="outbox">loading...</div>
<h2>Planners</h2><div class="card" id="planners">loading...</div>
<h2>Routes</h2><div class="card">
<label style="display:flex;gap:.6rem;align-items:center;font-size:1rem;padding:.4rem 0">
<input type="checkbox" id="work-email-only" style="width:1.4rem;height:1.4rem">
Work email only (don't deliver to Gmail inbox)</label>
<label style="display:flex;gap:.6rem;align-items:center;font-size:1rem;padding:.4rem 0">
<input type="checkbox" id="email-plain" style="width:1.4rem;height:1.4rem">
Email plain-text/Markdown part</label>
<label style="display:flex;gap:.6rem;align-items:center;font-size:1rem;padding:.4rem 0">
<input type="checkbox" id="email-html" style="width:1.4rem;height:1.4rem">
Email HTML part</label>
<p class="muted">Both on = multipart/alternative (client picks, usually
HTML). Both off = plain-text fallback body. Attachments and tasks
are unaffected either way.</p>
<pre id="routes">loading...</pre></div>
<h2>Checklist mismatches</h2><div class="card" id="checklist-card" hidden>
<label style="display:flex;gap:.6rem;align-items:center;padding:.2rem 0">
<input type="checkbox" id="checklist-show" style="width:1.2rem;height:1.2rem">
Show checklist mismatch card</label>
<div id="checklist-body" hidden>
<p class="muted">Tasks auto-merge when the fuzzy match is confident.
You only decide the ambiguous ones listed here. An item appears when
OCR text scores below the fuzzy threshold against Google, when several
Google titles match equally, or when server and Google state conflict.</p>
<div id="checklist-items">loading...</div></div></div>
<h2>Files (WebDAV)</h2><div class="card">
<div class="row"><button id="files-root" class="secondary">Planner + Extracts</button></div>
<pre id="files">loading...</pre></div>
<h2>Logs</h2><div class="card">
<div class="row"><button id="copy-error" class="secondary">Copy Last Error</button></div>
<pre id="logs">loading...</pre></div>
<script>
const $=id=>document.getElementById(id);
function token(){return localStorage.getItem('bps_gui_token')||''}
async function api(path,opts={}){
  opts.headers={...(opts.headers||{}),'X-BPS-GUI':'1','X-BPS-Token':token()};
  let r=await fetch(path,opts);
  if(r.status===401){
    const t=prompt('GUI token (BPS_GUI_TOKEN):');
    if(t){localStorage.setItem('bps_gui_token',t);
      opts.headers['X-BPS-Token']=t;r=await fetch(path,opts);}
  }
  return r.json();
}
function esc(s){const m={'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'};
  return String(s??'').replace(/[&<>"]/g,c=>m[c])}
function fmtSize(n){if(n==null)return '-';const u=['B','KB','MB','GB'];let i=0;
  while(n>=1024&&i<3){n/=1024;i++}return n.toFixed(i?1:0)+' '+u[i]}
async function loadFiles(path){
  const f=await api('/api/files'+(path?'?path='+encodeURIComponent(path):''));
  if(f.error){$('files').textContent=f.error;return}
  $('files').innerHTML=(f.entries||[]).map(e=>{
    const when=e.modified?new Date(e.modified).toLocaleString():'-';
    const label=(e.is_dir?'[dir] ':'')+e.path;
    const link=e.is_dir?`<a href="#" data-dir="${esc(e.path)}">${esc(label)}</a>`:esc(label);
    return `${link}  ${fmtSize(e.size)}  ${esc(when)}`}).join('\\n')||'(empty)';
  document.querySelectorAll('[data-dir]').forEach(a=>a.onclick=ev=>{
    ev.preventDefault();loadFiles(a.dataset.dir)});
}
function fmtSecs(v){return v==null?'-':(v<1?Math.round(v*1000)+' ms':v.toFixed(2)+' s')}
function fmtPct(v){return v==null?'-':Math.round(v*100)+'%'}
function renderStats(st){
  if(!st){$('stats').innerHTML='<span class="muted">no poll recorded yet</span>';return}
  const kinds=Object.entries(st.glyph_kinds||{}).map(([k,v])=>k+' x'+v).join(', ')||'-';
  const weak=st.weakest_token?("'"+st.weakest_token.text+"' "+fmtPct(st.weakest_token.probability)):'-';
  const rows=[
    ['Outcome',(st.outcome||'-')+' at '+(st.finished_at?new Date(st.finished_at).toLocaleString():'-')],
    ['Poll duration',fmtSecs(st.duration_seconds)],
    ['Planners checked',st.planners_checked??'-'],
    ['Pages touched',st.pages_touched??'-'],
    ['Days emitted',st.days_emitted??'-'],
    ['Glyphs detected',(st.glyphs_detected??'-')+' ('+kinds+')'],
    ['OCR crops (unique / cache hits)',(st.ocr_unique_crops??st.ocr_crops??'-')+
      ' / '+(st.ocr_cache_hits??0)+' of '+(st.ocr_crops??'-')+' requested'],
    ['OCR words / chars',(st.ocr_words??'-')+' / '+(st.ocr_chars??'-')],
    ['OCR time',fmtSecs(st.ocr_seconds)],
    ['Avg sequence confidence',fmtPct(st.ocr_avg_confidence)+
      (st.ocr_confidence_count?' over '+st.ocr_confidence_count+' crop(s)':'')],
    ['Low-confidence crops',st.ocr_low_confidence??'-'],
    ['Weakest token',weak],
    ['Engine starts',st.ocr_engine_starts??'-'],
    ['Engine first request (spawn+load+gen)',fmtSecs(st.ocr_engine_first_seconds)],
    ['Engine generation (later crops)',fmtSecs(st.ocr_engine_generation_seconds)],
    ['One-shot engine crops',(st.ocr_oneshot_count??0)+' ('+fmtSecs(st.ocr_oneshot_seconds)+')'],
    ['Emails sent',st.emails_sent??'-'],
    ['Deliveries retried',st.deliveries_retried??'-'],
    ['Checklist tasks synced (upserts)',(st.tasks_synced??'-')+
      ' (Google '+(st.tasks_synced_google??0)+', CalDAV '+(st.tasks_synced_caldav??0)+
      ', unchanged Google skipped '+(st.tasks_sync_skipped??0)+')'],
    ['Mismatch diagnoses',Object.entries(st.mismatch_diagnoses||{}).map(([k,v])=>k+' x'+v).join(', ')||'-'],
    ['Errors',st.errors??0]];
  $('stats').innerHTML=rows.map(r=>`<b>${esc(r[0])}</b><span>${esc(r[1])}</span>`).join('');
}
let guiBoot='';
async function refresh(){
  const s=await api('/api/status');
  guiBoot=s.gui_boot||guiBoot;
  $('version').textContent='v'+(s.version||'');
  const rows=[['Git',(s.git_branch||'?')+' '+(s.git_head||'')+(s.git_dirty?' (dirty)':'')],
    ['Timer',s.timer_active],['Next',s.timer_next||'-'],
    ['Days tracked',s.days_tracked],['Outbox entries',s.outbox_objects],
    ['Output',s.output_path||'-']];
  $('status').innerHTML=rows.map(r=>`<b>${esc(r[0])}</b><span>${esc(r[1])}</span>`).join('');
  renderStats(s.last_run_stats);
  const p=s.pending||{total:0,queues:{}};
  $('pending').innerHTML=p.total===0?'<span class="good">empty</span>':
    Object.entries(p.queues).filter(([,q])=>q.count)
      .map(([n,q])=>`<div class="bad">${esc(n)}: ${q.count}</div>`+
        `<pre>${esc(JSON.stringify(q.items,null,1))}</pre>`).join('');
  const ob=s.outbox_items||[];
  $('outbox').innerHTML=ob.length===0?'<span class="good">empty - everything delivered and cleared</span>':
    ob.map(e=>`<div><b>${esc(e.key)}</b> - ${esc(e.reason)}`+
      (e.age_seconds!=null?' <span class="muted">('+(e.age_seconds<3600?Math.round(e.age_seconds/60)+' min':(e.age_seconds/3600).toFixed(1)+' h')+' old)</span>':' <span class="muted">(age unknown, pre-timestamp entry)</span>')+
      `<div class="muted">${esc((e.files||[]).join(', ')||'no files')}</div></div>`).join('');
  $('planners').innerHTML=((s.planner_details&&s.planner_details.length)
    ?s.planner_details.map(d=>`<div>${esc(d.path)} - `+
      (d.ignored_reason?`<span class="bad">ignored: ${esc(d.ignored_reason)}</span>`
        :d.registered?'<span class="good">registered</span>':'not yet polled')+'</div>')
    :(s.planners||[]).map(x=>`<div>${esc(x)}</div>`)).join('')||'none configured';
  $('routes').textContent=JSON.stringify(s.routes,null,1);
  $('work-email-only').checked=!!(s.routes&&s.routes.work_email_only);
  $('email-plain').checked=!(s.routes&&s.routes.email_plain===false);
  $('email-html').checked=!(s.routes&&s.routes.email_html===false);
  const clShow=!!s.checklist_enabled||localStorage.getItem('bps_checklist_card')==='1';
  $('checklist-card').hidden=!clShow;
  if(clShow&&!$('checklist-show').dataset.init){
    $('checklist-show').dataset.init='1';
    $('checklist-show').checked=!!s.checklist_enabled;
    loadChecklist();
  }
  const l=await api('/api/logs?lines=100');
  $('logs').textContent=l.text||'';
  lastError=l.last_error||'';
  $('logs').scrollTop=$('logs').scrollHeight;
}
let lastError='';
async function copyText(text){
  // Clipboard API needs a secure context; the LAN page is plain
  // HTTP, so fall back to a temporary textarea + execCommand.
  if(navigator.clipboard&&window.isSecureContext){
    await navigator.clipboard.writeText(text);return;
  }
  const ta=document.createElement('textarea');
  ta.value=text;ta.style.position='fixed';ta.style.opacity='0';
  document.body.appendChild(ta);ta.focus();ta.select();
  try{if(!document.execCommand('copy'))throw new Error('copy refused')}
  finally{ta.remove()}
}
async function copyLastError(){
  const btn=$('copy-error');
  const label='Copy Last Error';
  if(!lastError){btn.textContent='No error in log';}
  else{
    try{await copyText(lastError);btn.textContent='Copied';}
    catch(e){btn.textContent='Copy failed';}
  }
  setTimeout(()=>{btn.textContent=label},2000);
}
async function waitForGuiRestart(oldBoot){
  // Wait for a *new* GUI process (different gui_boot) to answer,
  // then reload so new buttons/code appear. The old process may
  // still answer during the restart delay; reloading into it
  // would keep serving the old page.
  for(let i=0;i<45;i++){
    await new Promise(res=>setTimeout(res,1000));
    try{
      const s=await fetch('/api/status',{headers:{'X-BPS-Token':token()}});
      if(!s.ok)continue;
      const body=await s.json();
      if(!oldBoot||!body.gui_boot||body.gui_boot!==oldBoot){
        location.reload();return true;
      }
    }catch(e){/* GUI down mid-restart: keep waiting */}
  }
  return false;
}
async function act(name,btn){
  document.querySelectorAll('button').forEach(b=>b.disabled=true);
  $('action').textContent='running '+name+'...';
  const oldBoot=guiBoot;
  try{
    const r=await api('/api/'+name,{method:'POST'});
    $('action').textContent=(r.ok?'OK: ':'FAILED: ')+name+'\\n'+
      (r.steps||[]).map(s=>'$ '+s.command+'\\n'+s.output).join('\\n')+(r.error||'')+
      (r.gui_restart?'\\nGUI restart: '+(r.gui_restart.scheduled?'scheduled, reloading...'
        :'not scheduled - '+r.gui_restart.reason):'');
    if(r.gui_restart&&r.gui_restart.scheduled){
      if(await waitForGuiRestart(oldBoot))return;
      $('action').textContent+='\\nGUI did not come back; reload the page.';
    }
  }catch(e){
    // Pull+Poll / Restart GUI restart the GUI itself, which can
    // drop this very connection ("Failed to fetch") even though
    // the poll succeeded. That is not an error to scare the user
    // with: wait for the new GUI and reload. Only report a
    // failure if it never comes back.
    if(name==='pull-poll'||name==='restart-gui'){
      $('action').textContent='GUI restarting, waiting for it to come back...';
      if(await waitForGuiRestart(oldBoot))return;
      $('action').textContent=
        'error: GUI did not come back after restart ('+e+'). Reload the page.';
    }else{$('action').textContent='error: '+e}
  }
  document.querySelectorAll('button').forEach(b=>b.disabled=false);
  try{await refresh()}catch(e){/* page reload will sort it out */}
}
$('pullpoll').onclick=()=>act('pull-poll');
$('poll').onclick=()=>act('poll');
$('restart-gui').onclick=()=>act('restart-gui');
$('refresh').onclick=refresh;
$('files-root').onclick=()=>loadFiles();
$('checklist-show').onchange=ev=>{
  localStorage.setItem('bps_checklist_card',ev.target.checked?'1':'0');
  loadChecklist();
};
$('copy-error').onclick=copyLastError;
$('work-email-only').onchange=async ev=>{
  const box=ev.target;box.disabled=true;
  try{
    const r=await api('/api/settings/work-email-only',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({enabled:box.checked})});
    if(!r.ok){box.checked=!box.checked;
      $('action').textContent='FAILED: '+(r.error||'setting not saved')}
    else{$('action').textContent=
      'Work email only: '+(r.work_email_only?'on':'off')+' (next poll)'}
  }catch(e){box.checked=!box.checked;$('action').textContent='error: '+e}
  box.disabled=false;refresh();
};
async function emailPartsChanged(ev){
  const plain=$('email-plain'),html=$('email-html');
  plain.disabled=true;html.disabled=true;
  try{
    const r=await api('/api/settings/email-parts',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({plain:plain.checked,html:html.checked})});
    if(!r.ok){plain.checked=!!r.email_plain;html.checked=!!r.email_html;
      $('action').textContent='FAILED: '+(r.error||'setting not saved')}
    else{$('action').textContent='Email parts: plain '+
      (r.email_plain?'on':'off')+', HTML '+(r.email_html?'on':'off')+
      (r.email_body_fallback?' (plain-text fallback body)':'')+
      ' (next poll)'}
  }catch(e){$('action').textContent='error: '+e}
  plain.disabled=false;html.disabled=false;refresh();
}
$('email-plain').onchange=emailPartsChanged;
$('email-html').onchange=emailPartsChanged;

async function loadChecklist(){
  const show=$('checklist-show').checked;
  $('checklist-body').hidden=!show;
  if(!show)return;
  const d=await api('/api/checklist-mismatches');
  const items=d.mismatches||[];
  if(!items.length){
    $('checklist-items').innerHTML='<span class="good">No mismatches.</span> '+
    'Items appear here only when OCR text is below the fuzzy threshold ('+
    esc(d.fuzzy_threshold)+') against Google, several Google titles match '+
    'equally, or server/Google state conflicts. Everything else auto-merges.';
    return;
  }
  const agg=Object.entries(d.diagnosis_counts||{}).map(([k,v])=>k+' x'+v).join(', ');
  const cum=Object.entries(d.diagnosis_counts_cumulative||{}).map(([k,v])=>k+' x'+v).join(', ');
  $('checklist-items').innerHTML=(agg?`<div class="muted">Queued by diagnosis: ${esc(agg)}${cum?' - all-time: '+esc(cum):''}</div>`:'')+items.map(m=>{
    const p=m.provenance||{};
    // Date prominent first, bare score, no label fluff:
    // "2027-01-13 slot 4 - OCR: Let's . - 0.364 below threshold"
    const head=(m.provenance_known
      ? p.date+(p.slot!=null?' slot '+p.slot:'')
      : 'origin unknown')
      +' - OCR: '+(m.ocr_text||'(none)')
      +(m.best_score!=null?' - '+m.best_score+' below threshold':'');
    const diag=m.diagnosis||{};
    const why=diag.plain_reason?`<div><b>Why queued:</b> ${esc(diag.plain_reason)}</div>`:'';
    const where=[p.section,
      p.page!=null?'planner page '+p.page
        :(m.provenance_known?'page unknown (old entry)':null),
      p.box_source?p.box_source+' box':null].filter(Boolean).join(' - ');
    const thumb=m.ink_thumbnail_b64
      ? `<div><img alt="ink crop" style="max-width:100%;background:#fff;`+
        `border:1px solid #ccc" src="data:image/png;base64,${m.ink_thumbnail_b64}"></div>`
      : '<div class="muted">no ink crop saved for this entry</div>';
    const extract=m.extract_available
      ? `<button class="secondary" data-extract="${esc(p.date)}">`+
        `Open extract PDF (${esc(m.extract_name||p.date+'.pdf')})</button>`
      : '<span class="muted">extract PDF not on this box '+
        '(check email / WebDAV Extracts)</span>';
    const scores={};(m.candidate_scores||[]).forEach(c=>scores[c.title]=c.score);
    const cands=(m.candidates||[]).map(c=>
      `<button class="secondary" data-resolve="${esc(m.task_uid)}" `+
      `data-choice="google:${esc(c)}">This is existing Google task: ${esc(c)}</button>`).join(' ');
    return `<div class="card" data-mismatch="${esc(m.task_uid)}">`+
      `<div><b>${esc(head)}</b></div>`+
      (where?`<div class="muted">${esc(where)}</div>`:'')+why+thumb+
      `<div class="row" style="margin-top:.5rem">`+
      `<button class="secondary" data-resolve="${esc(m.task_uid)}" data-choice="server">`+
      `Keep OCR text: ${esc(m.ocr_text||'(none)')}</button>`+
      cands+
      `<button class="secondary" data-resolve="${esc(m.task_uid)}" data-choice="dismiss">Dismiss</button>`+
      `</div><div style="margin-top:.5rem">${extract}</div></div>`}).join('');
  document.querySelectorAll('[data-resolve]').forEach(b=>b.onclick=async()=>{
    b.disabled=true;
    try{
      const r=await api('/api/checklist/resolve',{method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({task_uid:b.dataset.resolve,choice:b.dataset.choice})});
      if(!r.ok)throw new Error(r.error||'resolve failed - entry kept');
      // Visible removal + feedback, not a silent reload.
      const card=b.closest('[data-mismatch]');
      if(card)card.remove();
      $('action').textContent='Resolved: '+b.textContent.trim();
      if(!document.querySelector('[data-mismatch]'))loadChecklist();
    }catch(e){
      $('action').textContent='FAILED: '+e.message;
      b.disabled=false;
    }
  });
  document.querySelectorAll('[data-extract]').forEach(b=>b.onclick=async()=>{
    // Fetch with the token header, open as blob: a plain link
    // cannot send X-BPS-Token.
    b.disabled=true;
    try{
      const r=await fetch('/api/checklist/extract?date='+
        encodeURIComponent(b.dataset.extract),
        {headers:{'X-BPS-Token':token()}});
      if(!r.ok)throw new Error('extract not available');
      const url=URL.createObjectURL(await r.blob());
      window.open(url,'_blank');
    }catch(e){$('action').textContent='error: '+e}
    b.disabled=false;
  });
}
refresh().catch(e=>{$('status').textContent='error: '+e});
loadFiles().catch(e=>{$('files').textContent='error: '+e});
</script></body></html>
"""


def make_handler(app: GuiApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "boox-planner-sync-gui"

        def log_message(self, *args):  # keep journal clean
            pass

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError):
                # Phone browser went away / GUI restarting: not a
                # server error, and a traceback in the journal for
                # it just looks like one (2026-12-24 21:32).
                self.close_connection = True

        def _json(self, code: int, payload: dict) -> None:
            self._send(code, json.dumps(payload).encode(), "application/json")

        def _authorized(self) -> bool:
            return app.check_token(self.headers.get("X-BPS-Token"))

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
                return
            if not self._authorized():
                self._json(401, {"error": "token required"})
                return
            try:
                self._api_get(parsed)
            except Exception as exc:  # never drop the connection
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _api_get(self, parsed) -> None:
            if parsed.path == "/api/checklist-mismatches":
                self._json(200, app.checklist_mismatches())
            elif parsed.path == "/api/checklist/extract":
                # Day extract PDF by date only; find_extract_pdf
                # constructs the path inside known roots. Auth
                # header already checked in do_GET; the page
                # fetches it as a blob (a plain link could not
                # send the token header).
                from urllib.parse import parse_qs

                date = (parse_qs(parsed.query).get("date") or [None])[0]
                pdf = app.find_extract_pdf(date)
                if pdf is None:
                    self._json(404, {"error": "no local extract PDF "
                                     "for that date"})
                else:
                    self._send(200, pdf.read_bytes(), "application/pdf")
            elif parsed.path == "/api/status":
                self._json(200, app.status())
            elif parsed.path == "/api/files":
                from urllib.parse import parse_qs

                query = parse_qs(parsed.query)
                self._json(200, app.files((query.get("path") or [None])[0]))
            elif parsed.path == "/api/logs":
                lines = 100
                for pair in parsed.query.split("&"):
                    if pair.startswith("lines="):
                        try:
                            lines = int(pair[6:])
                        except ValueError:
                            pass
                self._json(200, app.logs(lines))
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802 - http.server API
            parsed = urlparse(self.path)
            if self.headers.get("X-BPS-GUI") != "1":
                self._json(403, {"error": "missing X-BPS-GUI header"})
                return
            if not self._authorized():
                self._json(401, {"error": "token required"})
                return
            if parsed.path == "/api/checklist/resolve":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except (ValueError, TypeError):
                    self._json(400, {"ok": False, "error": "invalid JSON body"})
                    return
                result = app.resolve_checklist_mismatch(
                    str(payload.get("task_uid") or ""),
                    str(payload.get("choice") or "dismiss"))
                self._json(200 if result["ok"] else 404, result)
                return
            if parsed.path in ("/api/settings/work-email-only",
                               "/api/settings/email-parts"):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except (ValueError, TypeError):
                    self._json(400, {"ok": False, "error": "invalid JSON body"})
                    return
                if parsed.path.endswith("email-parts"):
                    result = app.set_email_parts(
                        bool(payload.get("plain")),
                        bool(payload.get("html")))
                else:
                    result = app.set_work_email_only(
                        bool(payload.get("enabled")))
                self._json(200 if result["ok"] else 400, result)
                return
            action = parsed.path.removeprefix("/api/")
            if action not in ("poll", "pull-poll", "restart-gui"):
                self._json(404, {"error": "not found"})
                return
            # Defer the GUI restart until the response below has
            # been written and flushed. Scheduling it inside
            # run_action raced the restart against this response:
            # the poll succeeded but the phone got "Failed to
            # fetch" (Klopper, 2026-12-24 21:32).
            result = app.run_action(action, defer_gui_restart=True)
            try:
                self._json(200 if result["ok"] else 500, result)
            finally:
                restart = result.get("gui_restart") or {}
                if restart.get("scheduled") and restart.get("deferred"):
                    app.schedule_gui_restart()

    return Handler


def make_server(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, app: GuiApp | None = None
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(app or GuiApp()))


def serve(
    host: str | None = None,
    port: int | None = None,
    repo: Path | None = None,
    state_path: Path | None = None,
) -> int:
    from .envfile import load_env_file

    load_env_file()
    app = GuiApp(
        repo=repo or Path(os.environ.get("BPS_GUI_REPO") or Path.cwd()), state_path=state_path
    )
    cfg = app.config()
    host = host or cfg.get("BPS_GUI_HOST") or DEFAULT_HOST
    port = port or int(cfg.get("BPS_GUI_PORT") or DEFAULT_PORT)
    server = make_server(host, port, app)
    print(f"boox-planner-sync GUI on http://{host}:{port}/ (repo {app.repo})", flush=True)
    if not app.token:
        print("warning: BPS_GUI_TOKEN unset; anyone on the LAN can pull/poll", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0

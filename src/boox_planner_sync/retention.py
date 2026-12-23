"""Retention: logs 3 days, output pruning opt-in.

- State history entries older than BPS_LOG_RETENTION_DAYS (default 3)
  are pruned each poll. Journald retention is deploy/README.md
  (MaxRetentionSec=3day); the app writes no log files of its own.
- Extracts/ICS/OCR pruning is OFF unless BPS_RETENTION_DAYS is set
  (>0). Only files under an extracts/, ics/ or ocr/ folder in the
  output tree (flat, or per-planner <stem>/extracts/... in
  multi/folder mode) are
  candidates, dated by filename date when present else mtime /
  WebDAV getlastmodified. Planner file and manifest are never touched.
  BPS_RETENTION_DRY_RUN=1 lists instead of deleting.
"""

from __future__ import annotations

import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_PRUNE_DIRS = ("extracts", "ics", "ocr")
_PRUNE_SUFFIXES = {".pdf", ".ics", ".txt"}


@dataclass
class RetentionConfig:
    log_days: int = 3
    days: int | None = None  # None = pruning off (opt-in)
    dry_run: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RetentionConfig:
        env = os.environ if env is None else env

        def parse(name, default):
            raw = (env.get(name) or "").strip().lower()
            if not raw or raw in ("off", "none", "0"):
                return default
            try:
                return int(raw)
            except ValueError:
                raise ValueError(f"{name} must be an integer number of days") from None

        days = parse("BPS_RETENTION_DAYS", None)
        return cls(
            log_days=parse("BPS_LOG_RETENTION_DAYS", 3) or 3,
            days=days if days and days > 0 else None,
            dry_run=(env.get("BPS_RETENTION_DRY_RUN") or "").strip().lower()
            in ("1", "true", "yes"),
        )


def _file_date(name: str, mtime: datetime | None) -> date | None:
    match = _DATE_RE.search(name)
    if match:
        try:
            return date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            pass
    return mtime.date() if mtime else None


def prune_history(state, log_days: int, today: date | None = None) -> int:
    """Drop state history older than log_days. Returns count dropped."""
    today = today or date.today()
    cutoff = today - timedelta(days=log_days)
    history = state.data.get("history") or []
    kept = []
    for entry in history:
        stamp = str(entry.get("at") or "")[:10]
        try:
            when = date.fromisoformat(stamp)
        except ValueError:
            kept.append(entry)
            continue
        if when >= cutoff:
            kept.append(entry)
    state.data["history"] = kept
    return len(history) - len(kept)


def prune_local(out_dir: Path, config: RetentionConfig, today: date | None = None) -> list[str]:
    if config.days is None:
        return []
    today = today or date.today()
    cutoff = today - timedelta(days=config.days)
    removed = []
    if not Path(out_dir).exists():
        return removed
    for path in sorted(Path(out_dir).rglob("*")):
        rel = path.relative_to(out_dir)
        if not path.is_file() or path.suffix.lower() not in _PRUNE_SUFFIXES:
            continue
        if not any(part in _PRUNE_DIRS for part in rel.parts[:-1]):
            continue
        mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        when = _file_date(path.name, mtime)
        if when is not None and when < cutoff:
            removed.append(rel.as_posix())
            if not config.dry_run:
                path.unlink()
    return removed


def parse_propfind(xml_bytes: bytes) -> list[dict]:
    """PROPFIND multistatus -> [{href, modified, is_dir, size}]."""
    entries = []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return entries
    ns = {"d": "DAV:"}
    for response in root.findall("d:response", ns):
        href = response.findtext("d:href", default="", namespaces=ns)
        modified_raw = response.findtext(
            "d:propstat/d:prop/d:getlastmodified", default="", namespaces=ns
        )
        is_dir = response.find("d:propstat/d:prop/d:resourcetype/d:collection", ns) is not None
        size_raw = response.findtext(
            "d:propstat/d:prop/d:getcontentlength", default="", namespaces=ns
        )
        try:
            size = int(size_raw) if size_raw else None
        except ValueError:
            size = None
        modified = None
        for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                modified = datetime.strptime(modified_raw, fmt).replace(tzinfo=UTC)
                break
            except (ValueError, TypeError):
                continue
        entries.append(
            {
                "href": urllib.parse.unquote(href),
                "modified": modified,
                "is_dir": is_dir,
                "size": size,
            }
        )
    return entries


def prune_webdav(client, output_path: str, config: RetentionConfig, today=None) -> list[str]:
    """Delete old extracts/ics/ocr on the server. Client needs
    list_recursive(path)->entries and delete(path); absent = no-op."""
    if config.days is None or not hasattr(client, "list_recursive"):
        return []
    today = today or date.today()
    cutoff = today - timedelta(days=config.days)
    removed = []
    base = output_path.strip("/")
    for entry in client.list_recursive(base):
        if entry.get("is_dir"):
            continue
        href = entry["href"].strip("/")
        # Path relative to output root; href may carry the DAV prefix.
        marker = base + "/"
        rel = href.split(marker, 1)[1] if marker in href else href
        parts = rel.split("/")
        if len(parts) < 2 or not any(part in _PRUNE_DIRS for part in parts[:-1]):
            continue
        if Path(parts[-1]).suffix.lower() not in _PRUNE_SUFFIXES:
            continue
        when = _file_date(parts[-1], entry.get("modified"))
        if when is not None and when < cutoff:
            removed.append(rel)
            if not config.dry_run:
                try:
                    client.delete(f"{base}/{rel}")
                except Exception as exc:  # pruning must never fail a poll
                    print(f"retention delete failed for {rel}: {exc}", file=sys.stderr)
    return removed

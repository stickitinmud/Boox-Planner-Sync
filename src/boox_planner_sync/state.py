"""Persistent pipeline state (one JSON file).

Holds the cached page map and planner profile for the current template
fingerprint, baseline page signatures, per-day event SEQUENCE/ink
totals, and an append-only history. State is the external memory that
makes runs idempotent and resumable; it advances only after a
successful processing run.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .diff import PageSignature
from .pagemap import PROFILE_VERSION, PageMap

_SCOPED_KEYS = (
    "fingerprint",
    "page_map",
    "profile",
    "baseline_signatures",
    "baseline_fingerprint",
    "webdav_etag",
    "notes_index",
)


def _scoped_defaults() -> dict:
    return {
        "fingerprint": None,
        "page_map": None,
        "profile": None,  # derive_planner_profile() for "fingerprint"
        "baseline_signatures": None,
        # Template the baseline signatures belong to. Tracked
        # separately from "fingerprint" (the adopted page map) so
        # a failed hot-swap run retried with the same State object
        # still detects the swap instead of diffing templates.
        "baseline_fingerprint": None,
        "webdav_etag": None,
    }


class State:
    def __init__(self, path: Path, _root: dict | None = None, _scope: dict | None = None):
        self.path = Path(path)
        if _root is not None:
            # Planner-scoped view: template/baseline/etag live in the
            # scope, days/history/outbox/pending stay shared in root
            # so outputs from several planners merge by date/UID.
            self._root = _root
            self.data = _scope if _scope is not None else _scoped_defaults()
            return
        self.data: dict = {
            **_scoped_defaults(),
            "days": {},  # iso date -> {sequence, ink_points, extract}
            "history": [],
            "planners": {},  # planner path -> scoped state (multi-planner)
        }
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text()))
        self._root = self.data

    def for_planner(self, key: str) -> State:
        """Scoped view for one planner file (multi-planner polling).

        The first planner scoped after single-planner use inherits the
        top-level baseline/etag/profile, so adding a second planner to
        BPS_PLANNER_PATH does not re-baseline (or re-emit) the first.
        """
        planners = self._root.setdefault("planners", {})
        if key not in planners:
            scope = _scoped_defaults()
            if not planners and (
                self._root.get("baseline_signatures") or self._root.get("webdav_etag")
            ):
                for name in _SCOPED_KEYS:
                    if name in self._root:
                        scope[name] = self._root.pop(name)
            planners[key] = scope
        return State(self.path, _root=self._root, _scope=planners[key])

    # -- current template -------------------------------------------------
    @property
    def fingerprint(self) -> str | None:
        """Template fingerprint of the planner the baseline belongs to."""
        return self.data.get("fingerprint")

    @property
    def profile(self) -> dict | None:
        """Planner profile recorded for the current fingerprint, if any."""
        profile = self.data.get("profile")
        return profile if isinstance(profile, dict) else None

    # -- page map / profile cache -----------------------------------------
    def cached_page_map(self, fingerprint: str) -> PageMap | None:
        if self.data.get("fingerprint") == fingerprint and self.data.get("page_map"):
            return PageMap.from_json(self.data["page_map"])
        return None

    def store_page_map(self, page_map: PageMap) -> None:
        if self.data.get("fingerprint") != page_map.fingerprint:
            # A different template: the old profile describes the old
            # file and must not be read as the new file's profile.
            self.data["profile"] = None
        self.data["fingerprint"] = page_map.fingerprint
        self.data["page_map"] = page_map.to_json()

    def cached_profile(self, fingerprint: str) -> dict | None:
        profile = self.profile
        if (
            self.data.get("fingerprint") == fingerprint
            and profile is not None
            and profile.get("fingerprint") == fingerprint
            # Stale-shape cache (pre-versioning / missing hour_rows)
            # must re-derive immediately, not wait for a hot-swap.
            and profile.get("profile_version") == PROFILE_VERSION
            and "hour_rows" in profile
        ):
            return profile
        return None

    def store_profile(self, profile: dict) -> None:
        self.data["profile"] = dict(profile)

    # -- baseline --------------------------------------------------------
    @property
    def baseline_fingerprint(self) -> str | None:
        """Template fingerprint the stored baseline signatures belong to.

        Falls back to the page-map fingerprint for state written
        before this was tracked separately; in such state the two
        always described the same template.
        """
        return self.data.get("baseline_fingerprint") or self.data.get("fingerprint")

    def baseline_signatures(self) -> list[PageSignature] | None:
        raw = self.data.get("baseline_signatures")
        if not raw:
            return None
        return [PageSignature.from_json(s) for s in raw]

    def store_baseline(
        self, signatures: list[PageSignature], fingerprint: str | None = None
    ) -> None:
        self.data["baseline_signatures"] = [s.to_json() for s in signatures]
        if fingerprint is not None:
            self.data["baseline_fingerprint"] = fingerprint

    # -- per-day event state ---------------------------------------------
    def day(self, iso_date: str) -> dict:
        return self._root.setdefault("days", {}).setdefault(
            iso_date, {"sequence": -1, "ink_points": 0, "extract": None}
        )

    def peek_day(self, iso_date: str) -> dict:
        """Existing day state without creating an entry for a blank day."""
        return dict((self._root.get("days") or {}).get(iso_date) or {})

    def record(self, entry: dict) -> None:
        self._root.setdefault("history", []).append(entry)

    # -- checklist state -------------------------------------------------
    @property
    def checklist(self) -> dict:
        return self._root.setdefault(
            "checklist",
            {
                "tasks": {},
                "carryover": {},
                "mismatches": {},
                "done_log": [],
                "pending_delivery": [],
            },
        )

    def checklist_task(self, task_uid: str) -> dict:
        return dict((self.checklist.get("tasks") or {}).get(task_uid) or {})

    def upsert_checklist_task(self, record: dict) -> dict:
        tasks = self.checklist.setdefault("tasks", {})
        uid = str(record["task_uid"])
        existing = tasks.get(uid)
        if existing:
            merged = dict(existing)
            merged.update(record)
            if existing.get("state") == "done":
                merged["state"] = "done"
            tasks[uid] = merged
        else:
            tasks[uid] = dict(record)
        return tasks[uid]

    def record_carryover(self, week: str, record: dict) -> None:
        self.checklist.setdefault("carryover", {})[week] = dict(record)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(self._root, fh, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

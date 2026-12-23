"""Persistent pipeline state (one JSON file).

Holds the cached page map, baseline page signatures, per-day event
SEQUENCE/ink totals, and an append-only history. State is the external
memory that makes runs idempotent and resumable; it advances only after
a successful processing run.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .diff import PageSignature
from .pagemap import PageMap


class State:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict = {
            "fingerprint": None,
            "page_map": None,
            "baseline_signatures": None,
            "webdav_etag": None,
            "days": {},  # iso date -> {sequence, ink_points, extract}
            "history": [],
        }
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text()))

    # -- page map cache -------------------------------------------------
    def cached_page_map(self, fingerprint: str) -> PageMap | None:
        if self.data.get("fingerprint") == fingerprint and self.data.get("page_map"):
            return PageMap.from_json(self.data["page_map"])
        return None

    def store_page_map(self, page_map: PageMap) -> None:
        self.data["fingerprint"] = page_map.fingerprint
        self.data["page_map"] = page_map.to_json()

    # -- baseline --------------------------------------------------------
    def baseline_signatures(self) -> list[PageSignature] | None:
        raw = self.data.get("baseline_signatures")
        if not raw:
            return None
        return [PageSignature.from_json(s) for s in raw]

    def store_baseline(self, signatures: list[PageSignature]) -> None:
        self.data["baseline_signatures"] = [s.to_json() for s in signatures]

    # -- per-day event state ---------------------------------------------
    def day(self, iso_date: str) -> dict:
        return self.data["days"].setdefault(
            iso_date, {"sequence": -1, "ink_points": 0, "extract": None}
        )

    def record(self, entry: dict) -> None:
        self.data["history"].append(entry)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(self.data, fh, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

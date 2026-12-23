"""WebDAV poller: the boring, robust trigger.

Polls one planner file's ETag on the WebDAV server (or any WebDAV server). On a
stable change it downloads the file, runs the pipeline, uploads extracts
+ ICS files, and only then records the new ETag -- failures leave state
untouched and are retried on the next poll. No webhooks, no admin rights.

The client is injectable so the poller is fully testable without a server.
Credentials come from the environment (use a WebDAV app password).
"""

from __future__ import annotations

import base64
import os
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .pipeline import RunResult, process
from .state import State


@dataclass
class Config:
    webdav_url: str  # e.g. https://cloud.example.com/remote.php/dav/files/USER
    username: str
    password: str  # WebDAV app password
    planner_path: str  # path under webdav_url, e.g. Planner/planner-2027.pdf
    output_path: str = "Planner/Extracts"  # upload target under webdav_url
    extract_base_url: str | None = None
    poll_interval: int = 120
    stability_wait: int = 30
    ocr_cmd: str | None = None  # BPS_OCR_CMD; None = tesseract default
    glyph_ocr: str | None = None  # BPS_GLYPH_OCR; None = plus

    @classmethod
    def from_env(cls) -> "Config":
        def req(name: str) -> str:
            value = os.environ.get(name)
            if not value:
                raise SystemExit(f"missing required env var {name}")
            return value

        return cls(
            webdav_url=req("BPS_WEBDAV_URL").rstrip("/"),
            username=req("BPS_WEBDAV_USER"),
            password=req("BPS_WEBDAV_PASSWORD"),
            planner_path=req("BPS_PLANNER_PATH"),
            output_path=os.environ.get("BPS_OUTPUT_PATH", "Planner/Extracts"),
            extract_base_url=os.environ.get("BPS_EXTRACT_BASE_URL"),
            poll_interval=int(os.environ.get("BPS_POLL_INTERVAL", "120")),
            stability_wait=int(os.environ.get("BPS_STABILITY_WAIT", "30")),
            ocr_cmd=os.environ.get("BPS_OCR_CMD") or None,
            glyph_ocr=os.environ.get("BPS_GLYPH_OCR") or None,
        )


class DavClient(Protocol):
    def etag(self, path: str) -> str | None: ...
    def download(self, path: str, dest: Path) -> None: ...
    def upload(self, src: Path, path: str) -> None: ...


class HttpDavClient:
    def __init__(self, config: Config):
        self.config = config
        token = base64.b64encode(
            f"{config.username}:{config.password}".encode()
        ).decode()
        self._auth = f"Basic {token}"

    def _request(self, method: str, path: str, data: bytes | None = None):
        req = urllib.request.Request(
            f"{self.config.webdav_url}/{path.lstrip('/')}",
            data=data,
            method=method,
            headers={"Authorization": self._auth},
        )
        return urllib.request.urlopen(req, timeout=120)

    def etag(self, path: str) -> str | None:
        with self._request("HEAD", path) as resp:
            return resp.headers.get("ETag")

    def download(self, path: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._request("GET", path) as resp:
            dest.write_bytes(resp.read())

    def upload(self, src: Path, path: str) -> None:
        # Parent collections must exist (create them once on the WebDAV server);
        # MKCOL errors for existing collections are ignored by callers.
        parts = path.strip("/").split("/")[:-1]
        for i in range(1, len(parts) + 1):
            try:
                self._request("MKCOL", "/".join(parts[:i])).close()
            except Exception:
                pass
        self._request("PUT", path, data=src.read_bytes()).close()


class Poller:
    def __init__(
        self,
        config: Config,
        state: State,
        work_dir: Path,
        client: DavClient | None = None,
        sleep=time.sleep,
    ):
        self.config = config
        self.state = state
        self.work_dir = Path(work_dir)
        self.client = client or HttpDavClient(config)
        self.sleep = sleep

    def poll_once(self) -> RunResult | None:
        """One check. Returns the run result, or None if nothing changed."""
        etag = self.client.etag(self.config.planner_path)
        if etag is None or etag == self.state.data.get("webdav_etag"):
            return None
        # Stability wait: don't grab the file mid-upload from the BOOX.
        self.sleep(self.config.stability_wait)
        if self.client.etag(self.config.planner_path) != etag:
            return None  # still changing; next poll will catch it

        staging = self.work_dir / "staging" / "planner.pdf"
        self.client.download(self.config.planner_path, staging)
        out_dir = self.work_dir / "out"
        result = process(
            staging,
            out_dir,
            self.state,
            extract_base_url=self.config.extract_base_url,
            ocr_cmd=self.config.ocr_cmd,
            glyph_ocr=self.config.glyph_ocr,
        )
        for day in result.days:
            if day.skipped_erasure:
                continue
            for local in (day.extract_path, day.ics_path, day.ocr_path):
                if local is not None:
                    rel = local.relative_to(out_dir).as_posix()
                    self.client.upload(
                        local, f"{self.config.output_path}/{rel}"
                    )
        # Advance the trigger only after everything above succeeded.
        self.state.data["webdav_etag"] = etag
        self.state.save()
        return result

    def run_forever(self) -> None:  # pragma: no cover - thin loop
        while True:
            try:
                self.poll_once()
            except Exception as exc:  # keep polling; state was not advanced
                print(f"poll failed, will retry: {exc}")
            self.sleep(self.config.poll_interval)

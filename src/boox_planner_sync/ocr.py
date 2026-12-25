"""Glyph-gated OCR of handwritten hour blocks.

Only blocks whose row carries the configured glyph (default: plus in
the left margin) are OCR'd; a row without the glyph is never sent to
the OCR engine. The engine is an external command (``BPS_OCR_CMD``,
default ``tesseract stdin stdout --psm 8``) receiving a 300 dpi PNG
crop on stdin and printing text on stdout, so a better handwriting
engine can be swapped in without code changes. Engines that speak
the serve protocol (scripts/trocr_ocr.py --serve: one base64-PNG
JSON line in, one JSON reading line out) are kept as ONE persistent
subprocess for the whole poll, so the TrOCR model loads once per
poll instead of once per crop; plain-text engines (tesseract) keep
the one-shot-per-crop path unchanged. OCR is best-effort:
a missing/failing command logs to stderr and yields None, never
crashing the pipeline -- the handwriting extract is still emitted.

OCR can be switched off entirely (``BPS_OCR=off``, or equivalently
``BPS_OCR_CMD=off``/``none``): no engine is invoked and no crop is
rendered; glyphs, extracts and ICS files are still emitted, with
generic titles where OCR would have supplied one.
"""

from __future__ import annotations

import atexit
import base64
import copy
import hashlib
import json
import os
import select
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import pymupdf

from . import stats as _stats
from .calibration import apply_personal, calibrated_confidence, personal_words
from .casegeom import restore_case
from .wordrank import dictionary_words, rerank_text, word_confidence
from .glyphs import (
    Glyph,
    HourRow,
    configured_ocr_glyph,
    page_glyphs,
    parse_time_labels,
    stroke_polylines,
    stroke_rects,
)

DEFAULT_OCR_CMD = "tesseract stdin stdout --psm 8"
OCR_OFF_VALUES = frozenset({"off", "none", "false", "no", "0", "disabled"})
OCR_ON_VALUES = frozenset({"on", "true", "yes", "1", "enabled"})


def ocr_disabled(cmd: str | None = None, env=None) -> bool:
    """True when OCR is switched off via BPS_OCR or BPS_OCR_CMD.

    ``BPS_OCR=off`` (also none/false/no/0/disabled) disables OCR, as
    does ``BPS_OCR_CMD=off``/``none`` (passed as *cmd* or in the
    environment). Any off value wins, so a stray ``BPS_OCR=on`` cannot
    resurrect an engine the command setting turned off.
    """
    env = os.environ if env is None else env
    switch = (env.get("BPS_OCR") or "").strip().lower()
    if switch in OCR_OFF_VALUES:
        return True
    command = cmd if cmd is not None else env.get("BPS_OCR_CMD")
    return (command or "").strip().lower() in OCR_OFF_VALUES


OCR_DPI = 300
# Writing block width right of the time label. On the owner's planner the
# label ends at x~65 and entries run to x~145; +105pt covers the block
# without reaching the neighbouring column.
BLOCK_WIDTH = 105.0
DESCENDER_ALLOWANCE = 6.0

# Injectable for tests: PNG bytes in, recognised text (or None) out.
OcrFn = Callable[[bytes], "str | dict | OcrResult | None"]


def _threshold(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def is_low_confidence(confidence, weakest_token=None) -> bool:
    """Sequence confidence low, OR one token very unlikely.

    A reading can average out fine while a single token is a coin
    flip (the ``0`` in ``0ver``); that token is where it is wrong,
    so it flags on its own. Thresholds: BPS_OCR_LOW_CONFIDENCE
    (sequence, default 0.70), BPS_OCR_LOW_TOKEN_CONFIDENCE
    (weakest token, default 0.50). No confidence data at all
    (plain-text engine) is not low confidence, just unknown.
    """
    if confidence is not None and confidence < _threshold(
            "BPS_OCR_LOW_CONFIDENCE", 0.70):
        return True
    prob = (weakest_token or {}).get("probability")
    return (prob is not None and prob < _threshold(
        "BPS_OCR_LOW_TOKEN_CONFIDENCE", 0.50))


def _clean_token(raw, position: int) -> dict | None:
    if not isinstance(raw, dict) or raw.get("text") is None:
        return None
    try:
        prob = (max(0.0, min(1.0, float(raw["probability"])))
                if raw.get("probability") is not None else None)
    except (TypeError, ValueError):
        prob = None
    def _int(v, default):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default
    return {"text": str(raw["text"]), "probability": prob,
            "position": _int(raw.get("position"), position),
            "char_offset": _int(raw.get("char_offset"), 0)}


def _weakest(tokens: list) -> dict | None:
    scored = [t for t in tokens if t.get("probability") is not None]
    return min(scored, key=lambda t: t["probability"]) if scored else None


@dataclass
class OcrResult:
    """One OCR reading with engine confidence, when the engine has any.

    Engines may print plain text (tesseract: confidence None) or one
    JSON object {"text", "confidence", "alternatives":
    [{"text", "confidence"}], "tokens": [{"text", "probability",
    "position", "char_offset"}], "weakest_token": {...}}
    (scripts/trocr_ocr.py: beam-search sequence confidence,
    runner-up readings, and the winning beam's per-token
    probabilities). ``confidence`` here is calibrated against
    correction samples (calibration.py); ``raw_confidence`` is what
    the engine claimed. ``tokens``/``weakest_token`` describe the
    engine's raw top reading, before dictionary/personal rerank.
    """
    text: str | None
    confidence: float | None = None
    raw_confidence: float | None = None
    alternatives: list = None
    tokens: list = None
    weakest_token: dict | None = None
    # True when ink geometry restored case the engine's
    # sentence-case prior had flattened (casegeom.py).
    case_restored: bool = False

    def __post_init__(self):
        if self.alternatives is None:
            self.alternatives = []
        if self.tokens is None:
            self.tokens = []
        if self.weakest_token is None:
            self.weakest_token = _weakest(self.tokens)

    @property
    def low_confidence(self) -> bool:
        return is_low_confidence(self.confidence, self.weakest_token)

    def report(self, context: str = "") -> dict:
        return {"context": context, "text": self.text,
                "confidence": self.confidence,
                "raw_confidence": self.raw_confidence,
                "alternatives": self.alternatives,
                "tokens": self.tokens,
                "weakest_token": self.weakest_token,
                "low_confidence": self.low_confidence,
                "case_restored": self.case_restored}


def parse_engine_output(raw) -> OcrResult:
    """Plain text, JSON text, dict, or OcrResult -> OcrResult."""
    if raw is None or isinstance(raw, OcrResult):
        return raw if raw is not None else OcrResult(None)
    if isinstance(raw, dict):
        data = raw
    else:
        text = " ".join(str(raw).split())
        if not text:
            return OcrResult(None)
        if not text.startswith("{"):
            return OcrResult(text)
        try:
            data = json.loads(text)
        except ValueError:
            return OcrResult(text)
        if not isinstance(data, dict) or "text" not in data:
            return OcrResult(text)
    def _conf(v):
        try:
            return max(0.0, min(1.0, float(v))) if v is not None else None
        except (TypeError, ValueError):
            return None
    alts = []
    for a in data.get("alternatives") or []:
        if isinstance(a, dict) and a.get("text"):
            alts.append({"text": " ".join(str(a["text"]).split()),
                         "confidence": _conf(a.get("confidence"))})
        elif isinstance(a, str) and a.strip():
            alts.append({"text": " ".join(a.split()), "confidence": None})
    tokens = [t for i, raw_t in enumerate(data.get("tokens") or [])
              if (t := _clean_token(raw_t, i)) is not None]
    weakest = _clean_token(data.get("weakest_token"), 0) \
        if isinstance(data.get("weakest_token"), dict) else None
    text = " ".join(str(data.get("text") or "").split()) or None
    return OcrResult(text, confidence=_conf(data.get("confidence")),
                     raw_confidence=_conf(data.get("confidence")),
                     alternatives=alts, tokens=tokens,
                     weakest_token=weakest)


def _finalize(result: OcrResult) -> OcrResult:
    """Personal lexicon + dictionary rerank + candidate choice.

    Beam alternatives are scored by engine confidence plus a
    dictionary/personal-lexicon prior; the winner is then
    substitution/dictionary corrected. Dictionary stays a prior,
    never a gate: a confident unknown word still wins.
    """
    if not result.text:
        return OcrResult(None, result.confidence,
                         result.raw_confidence, result.alternatives,
                         result.tokens, result.weakest_token)
    words = dictionary_words() | personal_words()
    candidates = [{"text": result.text,
                   "confidence": result.raw_confidence}]
    candidates += [a for a in result.alternatives
                   if a["text"] != result.text]
    def score(c):
        toks = c["text"].split()
        prior = (sum(word_confidence(t.strip(".,;:!?()[]{}"), words)
                     for t in toks) / len(toks)) if toks else 0.5
        conf = c["confidence"] if c["confidence"] is not None else 0.5
        return 0.75 * conf + 0.25 * prior
    best = max(candidates, key=score)
    # Only overrule the engine top choice on a clear margin.
    if best is not candidates[0] and score(best) - score(candidates[0]) < 0.05:
        best = candidates[0]
    text = rerank_text(apply_personal(best["text"]), words=words)
    raw_conf = best["confidence"]
    # Tokens describe the engine's top beam only. If a runner-up
    # won the rerank they describe a discarded reading: drop them
    # rather than attribute them to text they never produced.
    top_won = best is candidates[0]
    return OcrResult(" ".join(text.split()) or None,
                     confidence=calibrated_confidence(raw_conf),
                     raw_confidence=raw_conf,
                     alternatives=result.alternatives,
                     tokens=result.tokens if top_won else [],
                     weakest_token=(result.weakest_token
                                    if top_won else None))


@dataclass
class OcrEntry:
    row: HourRow
    glyph: Glyph
    text: str | None  # None when OCR was unavailable/failed
    confidence: float | None = None
    raw_confidence: float | None = None
    alternatives: list = None
    tokens: list = None
    weakest_token: dict | None = None

    def __post_init__(self):
        if self.alternatives is None:
            self.alternatives = []
        if self.tokens is None:
            self.tokens = []
        if self.weakest_token is None:
            self.weakest_token = _weakest(self.tokens)

    @property
    def line(self) -> str | None:
        """``1:00 PM text`` (12-hour), or None if there is no text."""
        if not self.text:
            return None
        return f"{self.row.display} {self.text}"



def _ocr_timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("BPS_OCR_TIMEOUT") or 120))
    except ValueError:
        return 120.0


def _serve_argv(argv: list) -> list | None:
    """Serve-mode argv for *argv*, or None to stay one-shot.

    BPS_OCR_PERSISTENT: auto (default) = persistent only when the
    command runs trocr_ocr.py, the engine that speaks the serve
    protocol; on = append --serve to any command (it must speak
    the protocol); off = always one-shot per crop. Plain-text
    engines such as tesseract therefore never see --serve in auto.
    """
    mode = (os.environ.get("BPS_OCR_PERSISTENT") or "auto").strip().lower()
    if mode in OCR_OFF_VALUES:
        return None
    if "--serve" in argv:
        return argv
    if mode in OCR_ON_VALUES:
        return argv + ["--serve"]
    if any(os.path.basename(a) == "trocr_ocr.py" for a in argv):
        return argv + ["--serve"]
    return None


class _PersistentEngine:
    """One serve-protocol OCR subprocess, reused for every crop.

    The model (TrOCR) loads on the first request and stays loaded
    for the process/poll; each later crop pays only generation.
    Requests are serialised with a lock. Any failure -- spawn,
    EOF, timeout, bad JSON, engine-reported error -- kills the
    subprocess and raises, so the caller can degrade to the
    one-shot path for that crop.
    """

    def __init__(self, argv: list):
        self.argv = argv
        self.proc = None
        self._buf = b""
        self._lock = threading.Lock()
        self.requests = 0

    def _spawn(self):
        self.proc = subprocess.Popen(
            self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=None, bufsize=0)  # stderr inherited: logs visible
        self._buf = b""

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass

    def _readline(self, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        fd = self.proc.stdout.fileno()
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"OCR engine {self.argv[0]!r} timed out "
                    f"after {timeout:.0f}s")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EOFError(
                    f"OCR engine {self.argv[0]!r} exited "
                    f"(code {self.proc.poll()})")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line

    def recognize(self, png: bytes) -> OcrResult:
        with self._lock:
            started = self.proc is None or self.proc.poll() is not None
            t0 = time.monotonic()
            try:
                if started:
                    self._spawn()
                request = json.dumps(
                    {"png_b64": base64.b64encode(png).decode()}) + "\n"
                self.proc.stdin.write(request.encode())
                self.proc.stdin.flush()
                line = self._readline(_ocr_timeout())
                data = json.loads(line.decode(errors="replace"))
                if not isinstance(data, dict) or data.get("error"):
                    raise ValueError(
                        f"OCR engine error: {data.get('error') if isinstance(data, dict) else line[:200]!r}")
                self.requests += 1
                return parse_engine_output(data)
            except Exception:
                self.close()
                raise
            finally:
                # First request = spawn + model load + generation;
                # later requests = generation + IPC (stats.py).
                _stats.record_engine(persistent=True, started=started,
                                     seconds=time.monotonic() - t0)


_engine: _PersistentEngine | None = None
_engine_key: tuple | None = None
_engine_broken: set = set()


def close_ocr_engine(reset: bool = False) -> None:
    """Stop the persistent OCR subprocess (end of poll/process).

    reset=True (end of poll) also forgets serve failures, so the
    next poll retries persistence instead of staying one-shot for
    the life of a long-running poll loop.
    """
    global _engine, _engine_key
    if _engine is not None:
        _engine.close()
    _engine, _engine_key = None, None
    if reset:
        _engine_broken.clear()
        clear_ocr_cache()


atexit.register(close_ocr_engine)


def _persistent_result(png: bytes, argv: list) -> OcrResult | None:
    """Serve-protocol result, or None to fall back to one-shot.

    A serve failure disables persistence for that command for the
    rest of the process (no respawn loop); the crop itself is
    retried one-shot by the caller, preserving old behaviour.
    """
    global _engine, _engine_key
    serve = _serve_argv(argv)
    if serve is None or tuple(serve) in _engine_broken:
        return None
    key = tuple(serve)
    if _engine is None or _engine_key != key:
        close_ocr_engine()
        _engine, _engine_key = _PersistentEngine(serve), key
    try:
        return _engine.recognize(png)
    except Exception as exc:
        print(f"boox-planner-sync: persistent OCR engine failed "
              f"({exc}); falling back to one-shot per crop",
              file=sys.stderr)
        _engine_broken.add(key)
        close_ocr_engine()
        return None


def default_ocr(png: bytes, cmd: str | None = None, force: bool = False) -> str | None:
    result = default_ocr_result(png, cmd=cmd, force=force)
    return result.text if result else None


def default_ocr_result(png: bytes, cmd: str | None = None,
                       force: bool = False) -> OcrResult | None:
    """Run the configured OCR command over *png*; None on any failure.

    Returns None without invoking anything when OCR is switched off
    (BPS_OCR=off or BPS_OCR_CMD=off/none). Serve-protocol engines
    (trocr_ocr.py) run as one persistent subprocess per poll --
    model loaded once; other engines are one-shot per crop.
    """
    if ocr_disabled(cmd=cmd) and not force:
        return None
    command = cmd or os.environ.get("BPS_OCR_CMD") or DEFAULT_OCR_CMD
    if command.strip().lower() in OCR_OFF_VALUES:
        command = DEFAULT_OCR_CMD
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        print(f"boox-planner-sync: bad BPS_OCR_CMD {command!r}: {exc}", file=sys.stderr)
        return None
    if not argv:
        print("boox-planner-sync: empty BPS_OCR_CMD", file=sys.stderr)
        return None
    persistent = _persistent_result(png, argv)
    if persistent is not None:
        return persistent
    t0 = time.monotonic()
    try:
        proc = subprocess.run(argv, input=png, capture_output=True,
                              timeout=_ocr_timeout())
    except (OSError, subprocess.TimeoutExpired) as exc:
        _stats.record_engine(persistent=False, started=True,
                             seconds=time.monotonic() - t0)
        print(
            f"boox-planner-sync: OCR command {argv[0]!r} unavailable: {exc}",
            file=sys.stderr,
        )
        return None
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()
        print(
            f"boox-planner-sync: OCR command {argv[0]!r} failed "
            f"(exit {proc.returncode}){': ' + detail if detail else ''}",
            file=sys.stderr,
        )
        _stats.record_engine(persistent=False, started=True,
                             seconds=time.monotonic() - t0)
        return None
    _stats.record_engine(persistent=False, started=True,
                         seconds=time.monotonic() - t0)
    return parse_engine_output(proc.stdout.decode(errors="replace"))


def ocr_fn_for_cmd(cmd: str | None = None,
                   force: bool = False) -> OcrFn:
    """OCR callable for a configured command, cache-keyed.

    Pipeline (email checklist/notes/schedule) and checklist sync
    build separate closures for the same engine command; tagging
    them with one cache key lets the per-poll crop cache dedupe
    identical PNGs across those paths instead of keying on the
    closure identity. Returns the full OcrResult (confidence,
    tokens, alternatives) -- the old ``default_ocr`` text-only
    lambda silently discarded all of it when BPS_OCR_CMD was set.
    *force* only bypasses the disabled gate; it does not change
    the reading, so it is not part of the key.
    """
    def _fn(png: bytes):
        return default_ocr_result(png, cmd=cmd, force=force)
    _fn._bps_cache_key = ("cmd", cmd or os.environ.get("BPS_OCR_CMD")
                          or DEFAULT_OCR_CMD)
    return _fn


def block_rect(row: HourRow, page_rect: pymupdf.Rect) -> pymupdf.Rect:
    """Crop rectangle for the handwritten block beside *row*."""
    x0 = row.label_rect.x1 + 2
    x1 = min(page_rect.x1, row.label_rect.x1 + BLOCK_WIDTH)
    y0 = max(page_rect.y0, row.center_y - row.spacing / 2)
    y1 = min(page_rect.y1, row.center_y + row.spacing / 2 + DESCENDER_ALLOWANCE)
    return pymupdf.Rect(x0, y0, x1, y1)


def tight_block_rect(page: pymupdf.Page, row: HourRow) -> pymupdf.Rect:
    """Block crop tightened to the ink actually in the row.

    Handwriting models resize the whole crop; a wide, mostly-empty
    block squashes the writing. Union the stroke bounds whose centers
    fall in the block, pad a little, fall back to the full block.
    """
    block = block_rect(row, page.rect)
    ink = [
        r
        for r in stroke_rects(page)
        if block.x0 <= (r.x0 + r.x1) / 2 <= block.x1 and block.y0 <= (r.y0 + r.y1) / 2 <= block.y1
    ]
    if not ink:
        return block
    pad = 5.0
    tight = pymupdf.Rect(
        min(r.x0 for r in ink) - pad,
        min(r.y0 for r in ink) - pad,
        max(r.x1 for r in ink) + pad,
        max(r.y1 for r in ink) + pad,
    )
    return tight & page.rect


INK_PAD = 6.0  # pt of white border around ink-only crops


def render_ink_png(page: pymupdf.Page, clip: pymupdf.Rect, dpi: int = OCR_DPI,
                   only: list[pymupdf.Rect] | None = None) -> bytes:
    """PNG of annotation ink inside *clip* only -- no printed page.

    Printed planner furniture (hour labels, ruled lines, checkbox
    outlines, headings) inside a crop reads as garbage characters to
    a handwriting engine, so crops are re-drawn from stroke
    polylines on white instead of rasterising the page. Strokes
    without recovered vertices fall back to their tight rect outline.

    *only* restricts rendering to those stroke rects (matched by
    exact bounds, duplicates counted). Per-line notes crops need
    this: tall handwriting lines overlap vertically, so "any
    stroke intersecting the clip" drags fragments of the lines
    above/below into a single-line engine's crop.
    """
    clip = clip & page.rect
    wanted = None
    if only is not None:
        from collections import Counter
        wanted = Counter((round(r.x0, 2), round(r.y0, 2),
                          round(r.x1, 2), round(r.y1, 2)) for r in only)
    doc = pymupdf.open()
    try:
        out = doc.new_page(width=clip.width + 2 * INK_PAD,
                           height=clip.height + 2 * INK_PAD)
        shape = out.new_shape()
        rects = stroke_rects(page)
        lines = stroke_polylines(page)
        for rect, points in zip(rects, lines, strict=True):
            if (rect & clip).is_empty:
                continue
            if wanted is not None:
                key = (round(rect.x0, 2), round(rect.y0, 2),
                       round(rect.x1, 2), round(rect.y1, 2))
                if not wanted.get(key):
                    continue
                wanted[key] -= 1
            if points and len(points) >= 2:
                pts = [(x - clip.x0 + INK_PAD, y - clip.y0 + INK_PAD)
                       for x, y in points]
            else:
                r = rect & clip
                pts = [(r.x0 - clip.x0 + INK_PAD, r.y0 - clip.y0 + INK_PAD),
                       (r.x1 - clip.x0 + INK_PAD, r.y0 - clip.y0 + INK_PAD),
                       (r.x1 - clip.x0 + INK_PAD, r.y1 - clip.y0 + INK_PAD),
                       (r.x0 - clip.x0 + INK_PAD, r.y1 - clip.y0 + INK_PAD),
                       (r.x0 - clip.x0 + INK_PAD, r.y0 - clip.y0 + INK_PAD)]
            shape.draw_polyline(pts)
            shape.finish(color=(0, 0, 0), width=1.5, closePath=False,
                         lineCap=1, lineJoin=1)
        shape.commit()
        return out.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY).tobytes("png")
    finally:
        doc.close()


def tight_ink_rect(page: pymupdf.Page, rect: pymupdf.Rect,
                   exclude: pymupdf.Rect | None = None) -> pymupdf.Rect | None:
    """*rect* tightened to ink inside it; None when there is no ink.

    Ink whose centre falls in *exclude* (e.g. a checkbox and its
    tick, left of the writing) does not count and does not widen
    the crop. Per-row crops: one checklist row / notes line at a
    time, tight to that row's writing, never the whole block.
    """
    ink = []
    for r in stroke_rects(page):
        cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        if not (rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1):
            continue
        if exclude is not None and exclude.x0 <= cx <= exclude.x1 \
                and exclude.y0 <= cy <= exclude.y1:
            continue
        ink.append(r)
    if not ink:
        return None
    pad = 3.0
    tight = pymupdf.Rect(min(r.x0 for r in ink) - pad,
                         min(r.y0 for r in ink) - pad,
                         max(r.x1 for r in ink) + pad,
                         max(r.y1 for r in ink) + pad)
    return tight & page.rect


def _ink_in(page, clip, only=None, exclude=None):
    """Stroke rects the crop shows: case-geometry evidence.

    Mirrors render_ink_png's selection (only-list, else strokes
    intersecting the clip) minus anything centred in *exclude*
    (the checkbox column), so geometry judges the same ink the
    engine read.
    """
    rects = list(only) if only is not None else [
        r for r in stroke_rects(page) if not (r & clip).is_empty]
    if exclude is not None:
        rects = [r for r in rects
                 if not (exclude.x0 <= (r.x0 + r.x1) / 2 <= exclude.x1
                         and exclude.y0 <= (r.y0 + r.y1) / 2
                         <= exclude.y1)]
    return rects


def ocr_row_result(page: pymupdf.Page, row: HourRow,
                   ocr_fn: OcrFn | None = None) -> OcrResult | None:
    if ocr_fn is None and ocr_disabled():
        return None
    clip = tight_block_rect(page, row)
    if clip.is_empty:
        return None
    return _run_ocr(render_ink_png(page, clip), ocr_fn,
                    ink_rects=_ink_in(page, clip))


def ocr_row(page: pymupdf.Page, row: HourRow, ocr_fn: OcrFn | None = None) -> str | None:
    """Render *row*'s block at 300 dpi and OCR it; None if unavailable."""
    result = ocr_row_result(page, row, ocr_fn)
    return result.text if result else None


# Per-poll crop cache. One changed page is read by several
# paths in a single poll -- pipeline OCRs every Top Priorities
# slot for the email checklist, then checklist sync re-reads
# the same slots for Google/CalDAV; bracket rows, plus-glyph
# rows and envelope-nearby rows can be the same schedule crop
# three times. On Klopper (T450, TrOCR beam search) each repeat
# is seconds of CPU for a bit-identical PNG (2026-12-24: one
# touched page, 7m48s service CPU). Keyed by PNG hash + engine
# identity + the finalize inputs (dictionary/lexicon), scoped
# to the poll: Poller clears it at poll start and
# close_ocr_engine(reset=True) clears it at poll end. Failures
# (None/exception) are never cached, so retry semantics stay.
_CROP_CACHE: dict = {}
_CROP_CACHE_MAX = 512


def clear_ocr_cache() -> None:
    _CROP_CACHE.clear()


def _crop_cache_key(png: bytes, ocr_fn: OcrFn | None):
    if ocr_fn is None:
        engine = ("cmd", os.environ.get("BPS_OCR_CMD")
                  or DEFAULT_OCR_CMD)
    else:
        engine = getattr(ocr_fn, "_bps_cache_key", None)
        if engine is None:
            # Injected callable with no declared engine identity:
            # do not cache. It may be stateful (tests) or a
            # different engine per call; production paths all
            # go through ocr_fn_for_cmd / the default command.
            return None
    # _finalize depends on dictionary + personal lexicon; if
    # either changes mid-process the cached reading is stale.
    try:
        from .calibration import lexicon_path
        lp = lexicon_path()
        lex = (str(lp), lp.stat().st_mtime_ns) if lp.exists() else None
    except Exception:
        lex = None
    finalize_env = (os.environ.get("BPS_OCR_DICTIONARY"),
                    os.environ.get("BPS_OCR_WORDLIST"), lex)
    return (engine, hashlib.sha256(png).digest(), finalize_env)


def _run_ocr(png: bytes, ocr_fn: OcrFn | None,
             ink_rects: list | None = None) -> OcrResult | None:
    # Stats for nerds: every crop funnels through here (schedule,
    # notes, checklist, index), so one hook counts them all.
    key = _crop_cache_key(png, ocr_fn)
    cached = _CROP_CACHE.get(key) if key is not None else None
    if cached is not None:
        _stats.record_ocr_cache_hit()
        # Copy: callers mutate text (case restoration below,
        # leading-glyph handling upstream). Case geometry is
        # applied per call, not cached: the same PNG can arrive
        # with different ink_rects (checkbox column excluded).
        result = copy.deepcopy(cached)
    else:
        t0 = time.monotonic()
        try:
            raw = ocr_fn(png) if ocr_fn is not None \
                else default_ocr_result(png)
        except Exception as exc:  # injected engines must not crash us
            print(f"boox-planner-sync: OCR function failed: {exc}",
                  file=sys.stderr)
            _stats.record_ocr(None, None, None, False, None,
                              time.monotonic() - t0)
            return None
        if raw is None:
            _stats.record_ocr(None, None, None, False, None,
                              time.monotonic() - t0)
            return None
        result = _finalize(parse_engine_output(raw))
        if key is not None:
            if len(_CROP_CACHE) >= _CROP_CACHE_MAX:
                _CROP_CACHE.pop(next(iter(_CROP_CACHE)))
            _CROP_CACHE[key] = copy.deepcopy(result)
        _stats.record_ocr(result.text, result.confidence,
                          result.raw_confidence, result.low_confidence,
                          result.weakest_token, time.monotonic() - t0)
    if result.text and ink_rects:
        restored = restore_case(result.text, ink_rects)
        if restored != result.text:
            result.text = restored
            result.case_restored = True
    return result if result.text else None


def ocr_rect_result(page: pymupdf.Page, rect: pymupdf.Rect,
                    ocr_fn: OcrFn | None = None,
                    only: list[pymupdf.Rect] | None = None,
                    exclude: pymupdf.Rect | None = None
                    ) -> OcrResult | None:
    if ocr_fn is None and ocr_disabled():
        return None
    clip = rect & page.rect
    if clip.is_empty:
        return None
    return _run_ocr(render_ink_png(page, clip, only=only), ocr_fn,
                    ink_rects=_ink_in(page, clip, only=only,
                                      exclude=exclude))


def ocr_rect(page: pymupdf.Page, rect: pymupdf.Rect, ocr_fn: OcrFn | None = None) -> str | None:
    """OCR one arbitrary crop (index title line, note heading)."""
    result = ocr_rect_result(page, rect, ocr_fn)
    return result.text if result else None


def ocr_ink_rect(page: pymupdf.Page, rect: pymupdf.Rect,
                 ocr_fn: OcrFn | None = None,
                 exclude: pymupdf.Rect | None = None) -> str | None:
    """OCR one row: crop tight to its ink, ink-only render.

    No ink in the row (outside *exclude*) -> None without invoking
    the engine, so empty checklist rows cost no OCR call and cannot
    hallucinate text from printed furniture.
    """
    result = ocr_ink_rect_result(page, rect, ocr_fn=ocr_fn,
                                 exclude=exclude)
    return result.text if result else None


def ocr_ink_rect_result(page: pymupdf.Page, rect: pymupdf.Rect,
                        ocr_fn: OcrFn | None = None,
                        exclude: pymupdf.Rect | None = None,
                        only: list[pymupdf.Rect] | None = None
                        ) -> OcrResult | None:
    """OCR a row crop; *only* restricts to assigned stroke rects.

    Without *only*, any stroke intersecting the tight clip
    renders -- descenders from the row above included, which
    OCR'd as a phantom "spr" row on Jan 22. Checklist callers
    pass their row-assigned ink so a crop shows exactly the
    strokes that belong to that row.
    """
    if only is not None:
        ink = [r for r in only
               if exclude is None
               or not (exclude.x0 <= (r.x0 + r.x1) / 2 <= exclude.x1
                       and exclude.y0 <= (r.y0 + r.y1) / 2 <= exclude.y1)]
        if not ink:
            return None
        tight = pymupdf.Rect(min(r.x0 for r in ink) - 3,
                             min(r.y0 for r in ink) - 3,
                             max(r.x1 for r in ink) + 3,
                             max(r.y1 for r in ink) + 3) & page.rect
        if tight.is_empty:
            return None
        return ocr_rect_result(page, tight, ocr_fn=ocr_fn,
                               only=ink, exclude=exclude)
    tight = tight_ink_rect(page, rect, exclude=exclude)
    if tight is None or tight.is_empty:
        return None
    return ocr_rect_result(page, tight, ocr_fn=ocr_fn,
                           exclude=exclude)


def ocr_page(
    page: pymupdf.Page,
    glyph_kind: str | None = None,
    ocr_fn: OcrFn | None = None,
    rows: list[HourRow] | None = None,
    glyphs: list[Glyph] | None = None,
) -> list[OcrEntry]:
    """OCR every block on *page* gated by the configured glyph.

    Rows without the glyph are not OCR'd at all. Entries keep
    ``text=None`` when OCR was unavailable so callers can report why.
    """
    if glyph_kind is None:
        glyph_kind = configured_ocr_glyph()
    if rows is None:
        rows = parse_time_labels(page)
    if glyphs is None:
        glyphs = page_glyphs(page, rows)
    entries = []
    seen_rows: set[tuple[int, int]] = set()
    for glyph in glyphs:
        if glyph.kind != glyph_kind or glyph.row is None:
            continue  # task-zone glyphs have no hour row to OCR
        key = (glyph.row.hour, glyph.row.minute)
        if key in seen_rows:
            continue
        seen_rows.add(key)
        res = ocr_row_result(page, glyph.row, ocr_fn)
        entries.append(OcrEntry(
            row=glyph.row, glyph=glyph,
            text=res.text if res else None,
            confidence=res.confidence if res else None,
            raw_confidence=res.raw_confidence if res else None,
            alternatives=res.alternatives if res else [],
            tokens=res.tokens if res else [],
            weakest_token=res.weakest_token if res else None))
    entries.sort(key=lambda e: e.row.center_y)
    return entries


def ocr_bracket_rows(
    page: pymupdf.Page,
    rows: list[HourRow],
    start: HourRow,
    end: HourRow,
    ocr_fn: OcrFn | None = None,
) -> list[str]:
    """OCR writing in bracketed rows (start inclusive, end exclusive).

    Reuses the tight per-row crop. Rows with no ink in the writing
    block are skipped without calling the engine. Best-effort: any
    OCR failure yields fewer/no lines, never an exception, so the
    caller falls back to a generic event summary.
    """
    lines: list[str] = []
    ink_rects = stroke_rects(page)
    for row in rows:
        if not (start.center_y - 1 <= row.center_y < end.center_y - 1):
            continue
        block = block_rect(row, page.rect)
        has_ink = any(
            block.x0 <= (r.x0 + r.x1) / 2 <= block.x1 and block.y0 <= (r.y0 + r.y1) / 2 <= block.y1
            for r in ink_rects
        )
        if not has_ink:
            continue
        try:
            text = ocr_row(page, row, ocr_fn)
        except Exception as exc:  # belt and braces: never crash pipeline
            print(f"boox-planner-sync: bracket OCR failed: {exc}", file=sys.stderr)
            continue
        if text:
            lines.append(text)
    return lines

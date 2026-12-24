"""Personal OCR lexicon + confidence calibration from corrections.

This is NOT model fine-tuning and does not retrain TrOCR. It learns
from explicit human corrections in two honest, inspectable ways:

1. Personal lexicon: corrected words (names, abbreviations, places)
   join the dictionary-rerank vocabulary, and a repeated exact
   misreading ("0ver" -> "over") becomes a substitution rule.
2. Confidence calibration: every correction sample records the
   engine confidence and whether the raw reading was already exact.
   Reported confidence is then shrunk toward the observed accuracy
   in that confidence bin, so "90% confident" gradually means
   "right about 90% of the time on this handwriting" -- or the
   report shows it does not, which is also useful.

Storage: one JSON file, BPS_OCR_LEXICON_FILE or
state/ocr-lexicon.json. It contains the owner's vocabulary and
correction samples: local state, never committed (state/ is
gitignored), never uploaded by this module.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

_TOKEN = re.compile(r"^([^A-Za-zÄÖÜäöüß0-9@$]*)([A-Za-zÄÖÜäöüß0-9@$]+)"
                    r"([^A-Za-zÄÖÜäöüß0-9@$]*)$")
BINS = [(0.0, 0.5), (0.5, 0.7), (0.7, 0.85), (0.85, 0.95), (0.95, 1.01)]
_cache: dict = {}


def lexicon_path(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("BPS_OCR_LEXICON_FILE")
                or "state/ocr-lexicon.json")


def _empty() -> dict:
    return {"version": 1, "words": {}, "corrections": {}, "samples": []}


def load_lexicon(path=None, env=None) -> dict:
    path = Path(path) if path else lexicon_path(env)
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return _empty()
    if _cache.get("key") == key:
        return _cache["data"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = _empty()
    except (OSError, ValueError):
        data = _empty()
    for k, v in _empty().items():
        data.setdefault(k, v)
    _cache.update(key=key, data=data)
    return data


def save_lexicon(data: dict, path=None, env=None) -> Path:
    path = Path(path) if path else lexicon_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(path)
    _cache.clear()
    return path


def _cores(text: str) -> list[str]:
    out = []
    for tok in str(text).split():
        m = _TOKEN.match(tok)
        out.append(m.group(2) if m else tok)
    return out


def learn_correction(raw: str, corrected: str, confidence=None,
                     context: str = "", path=None, env=None) -> dict:
    """Record one human correction; returns the updated lexicon.

    Token-aligned substitutions are learned when raw/corrected have
    the same token count; corrected vocabulary is always learned.
    A sample with confidence feeds calibration (exact = raw already
    equalled the correction, whitespace-insensitively).
    """
    data = load_lexicon(path, env)
    # deep-ish copy so cached object is not mutated before save
    data = json.loads(json.dumps(data))
    raw_c, cor_c = _cores(raw), _cores(corrected)
    for w in cor_c:
        if any(c.isalpha() for c in w):
            data["words"][w.casefold()] = \
                int(data["words"].get(w.casefold(), 0)) + 1
    if len(raw_c) == len(cor_c):
        for r, c in zip(raw_c, cor_c):
            if r.casefold() != c.casefold():
                rec = data["corrections"].setdefault(
                    r.casefold(), {"right": c, "count": 0})
                if rec.get("right", "").casefold() == c.casefold():
                    rec["count"] = int(rec.get("count", 0)) + 1
                    rec["right"] = c
                else:  # conflicting correction: newest wins, count resets
                    rec.update(right=c, count=1)
    sample = {
        "raw": " ".join(str(raw).split()),
        "corrected": " ".join(str(corrected).split()),
        "confidence": (None if confidence is None
                       else max(0.0, min(1.0, float(confidence)))),
        "exact": "".join(str(raw).split()).casefold()
                 == "".join(str(corrected).split()).casefold(),
        "context": context,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    data["samples"].append(sample)
    data["samples"] = data["samples"][-2000:]
    save_lexicon(data, path, env)
    return data


def personal_words(path=None, env=None) -> frozenset:
    return frozenset(load_lexicon(path, env).get("words") or {})


def apply_personal(text: str, path=None, env=None) -> str:
    """Apply learned exact substitutions; everything else untouched."""
    if not text:
        return text
    corr = load_lexicon(path, env).get("corrections") or {}
    if not corr:
        return text
    out = []
    for tok in str(text).split(" "):
        m = _TOKEN.match(tok)
        if not m:
            out.append(tok)
            continue
        pre, core, post = m.groups()
        rec = corr.get(core.casefold())
        if rec and rec.get("right"):
            right = rec["right"]
            if core[:1].isupper() and right[:1].islower():
                right = right[:1].upper() + right[1:]
            out.append(pre + right + post)
        else:
            out.append(tok)
    return " ".join(out)


def calibration_stats(data=None, path=None, env=None) -> dict:
    data = load_lexicon(path, env) if data is None else data
    samples = [s for s in data.get("samples") or []
               if s.get("confidence") is not None]
    bins = []
    for lo, hi in BINS:
        in_bin = [s for s in samples if lo <= s["confidence"] < hi]
        bins.append({
            "lo": lo, "hi": min(hi, 1.0), "n": len(in_bin),
            "mean_confidence": (sum(s["confidence"] for s in in_bin)
                                / len(in_bin) if in_bin else None),
            "accuracy": (sum(1 for s in in_bin if s.get("exact"))
                         / len(in_bin) if in_bin else None),
        })
    return {
        "samples": len(data.get("samples") or []),
        "confidence_samples": len(samples),
        "exact_rate": (sum(1 for s in samples if s.get("exact"))
                       / len(samples) if samples else None),
        "words": len(data.get("words") or {}),
        "corrections": len(data.get("corrections") or {}),
        "bins": bins,
    }


def calibrated_confidence(confidence, data=None, path=None, env=None):
    """Shrink raw confidence toward observed bin accuracy.

    Needs >=5 samples in the bin; prior weight 2 keeps early
    estimates from swinging on a handful of corrections.
    """
    if confidence is None:
        return None
    c = max(0.0, min(1.0, float(confidence)))
    stats = calibration_stats(data, path, env)
    for b in stats["bins"]:
        if b["lo"] <= c < (b["hi"] if b["hi"] < 1.0 else 1.01):
            if b["n"] >= 5 and b["accuracy"] is not None:
                return (b["n"] * b["accuracy"] + 2 * c) / (b["n"] + 2)
            return c
    return c

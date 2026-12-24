#!/usr/bin/env python3
"""Handwriting OCR engine for boox-planner-sync, using TrOCR.

Reads a PNG crop on stdin, prints one JSON object on stdout --
{"text", "confidence", "alternatives": [{"text", "confidence"}],
"tokens": [{"text", "probability", "position", "char_offset"}],
"weakest_token": {...} | null}
-- the BPS_OCR_CMD contract (plain text from other engines is
still accepted). Confidence is exp(beam sequence score), the
length-normalised sequence probability; alternatives are the
runner-up beams. Tokens are the winning beam's per-token
probabilities (exp of the normalised transition scores); the
weakest token is the least probable one -- where the reading is
most likely wrong. Token text is the raw decoder piece (a leading
space marks a word start, SentencePiece style); position is the
0-based index among content tokens, char_offset its offset in the
raw concatenated reading. This surfaces what the model already
computed; it is not fine-tuning and does not change the model. Set BPS_TROCR_PLAIN=1 for plain text only. Uses microsoft/trocr-base-handwritten by
default (override with BPS_TROCR_MODEL); the model downloads from
Hugging Face on first run (~1.5 GB with torch) and is cached after.

Install:  .venv/bin/pip install -e ".[trocr]"
Use:      BPS_OCR_CMD=".venv/bin/python scripts/trocr_ocr.py"

Serve mode (``--serve``): the model loads ONCE, then each stdin
line is one JSON request {"png_b64": "..."} and each stdout line
one JSON reading (same shape as one-shot). boox-planner-sync uses
this automatically for trocr_ocr.py commands, so a poll with N
crops pays one model load, not N. One-shot mode (PNG on stdin) is
unchanged. BPS_TROCR_PLAIN only affects one-shot output.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import sys


def build_tokens(token_ids, log_probs, token_texts, special_ids=()):
    """Winning-beam tokens with probabilities; specials dropped.

    *token_ids*/*log_probs*/*token_texts* are aligned generated
    steps (decoder-start already excluded by the caller, EOS/pad
    filtered here and everything after EOS ignored). Returns
    (tokens, weakest_token); weakest is None when there are none.
    """
    specials = set(special_ids or ())
    tokens, offset = [], 0
    for tid, logp, piece in zip(token_ids, log_probs, token_texts):
        if tid in specials:
            break  # EOS (or pad): the reading ends here
        text = str(piece).replace("\u2581", " ")
        try:
            prob = max(0.0, min(1.0, math.exp(float(logp))))
        except (TypeError, ValueError, OverflowError):
            prob = None
        tokens.append({"text": text, "probability": prob,
                       "position": len(tokens),
                       "char_offset": offset})
        offset += len(text)
    scored = [t for t in tokens if t["probability"] is not None]
    weakest = min(scored, key=lambda t: t["probability"]) if scored else None
    return tokens, weakest


def _winning_tokens(model, processor, out):
    """Per-token probabilities for the top beam, or ([], None).

    Uses compute_transition_scores with beam_indices so each score
    follows the actual beam path that produced the winning
    sequence; normalize_logits=True makes them log-probabilities.
    Any failure (older transformers) yields no tokens, never a
    crash -- sequence confidence still stands on its own.
    """
    try:
        scores = getattr(out, "scores", None)
        if not scores:
            return [], None
        transition = model.compute_transition_scores(
            out.sequences, scores,
            beam_indices=getattr(out, "beam_indices", None),
            normalize_logits=True)
        log_probs = [float(x) for x in transition[0].tolist()]
        seq = [int(x) for x in out.sequences[0].tolist()]
        # Generated ids are the last len(log_probs) of the sequence
        # (position 0 is decoder-start, never generated/scored).
        gen_ids = seq[len(seq) - len(log_probs):] if log_probs else []
        tokenizer = processor.tokenizer
        pieces = tokenizer.convert_ids_to_tokens(gen_ids)
        specials = set(getattr(tokenizer, "all_special_ids", []) or [])
        for attr in ("pad_token_id", "eos_token_id",
                     "decoder_start_token_id"):
            v = getattr(getattr(model, "config", None), attr, None)
            if v is not None:
                specials.add(int(v))
        return build_tokens(gen_ids, log_probs, pieces, specials)
    except Exception:
        return [], None



class _Engine:
    """TrOCR model + processor, loaded once, reused per crop."""

    def __init__(self):
        from transformers import TrOCRProcessor, VisionEncoderDecoderModel
        model_name = os.environ.get(
            "BPS_TROCR_MODEL", "microsoft/trocr-base-handwritten")
        self.processor = TrOCRProcessor.from_pretrained(model_name)
        self.model = VisionEncoderDecoderModel.from_pretrained(model_name)

    def recognize(self, data: bytes) -> dict:
        from PIL import Image
        image = Image.open(io.BytesIO(data)).convert("RGB")
        processor, model = self.processor, self.model
        pixel_values = processor(images=image, return_tensors="pt").pixel_values
        beams = max(1, int(os.environ.get("BPS_TROCR_BEAMS") or 4))
        tokens, weakest = [], None
        try:
            out = model.generate(
                pixel_values, max_new_tokens=64, num_beams=beams,
                num_return_sequences=min(3, beams),
                output_scores=True, return_dict_in_generate=True)
            texts = processor.batch_decode(out.sequences,
                                           skip_special_tokens=True)
            scores = getattr(out, "sequences_scores", None)
            confs = ([max(0.0, min(1.0, math.exp(float(x))))
                      for x in scores] if scores is not None
                     else [None] * len(texts))
            tokens, weakest = _winning_tokens(model, processor, out)
        except Exception:
            # Older transformers / model without beam scores: plain path.
            generated = model.generate(pixel_values, max_new_tokens=64)
            texts = processor.batch_decode(generated,
                                           skip_special_tokens=True)
            confs = [None] * len(texts)
        readings = [(" ".join(t.split()), c)
                    for t, c in zip(texts, confs) if t.split()]
        if not texts or not texts[0].split():
            tokens, weakest = [], None
        if not readings:
            return {"text": "", "confidence": None, "alternatives": [],
                    "tokens": [], "weakest_token": None}
        return {"text": readings[0][0], "confidence": readings[0][1],
                "alternatives": [{"text": t, "confidence": c}
                                 for t, c in readings[1:]],
                "tokens": tokens, "weakest_token": weakest}


def _load_engine():
    try:
        return _Engine()
    except ImportError as exc:
        print(f"trocr_ocr: missing dependency: {exc}", file=sys.stderr)
        print('install with: .venv/bin/pip install -e ".[trocr]"',
              file=sys.stderr)
        return None


def serve() -> int:
    """Persistent mode: model once, NDJSON base64-PNG requests.

    One response line per request line, flushed. A bad request or
    a failed crop answers {"error": ...} and the server stays up;
    EOF on stdin (parent closed the poll) exits cleanly.
    """
    engine = _load_engine()
    if engine is None:
        return 1
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            data = base64.b64decode(request["png_b64"])
            if not data:
                raise ValueError("empty png")
            result = engine.recognize(data)
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {exc}"}
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--serve" in argv:
        return serve()
    data = sys.stdin.buffer.read()
    if not data:
        return 1
    engine = _load_engine()
    if engine is None:
        return 1
    result = engine.recognize(data)
    if os.environ.get("BPS_TROCR_PLAIN") in ("1", "on", "true") \
            and result["text"]:
        print(result["text"])
        return 0
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

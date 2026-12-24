"""Case from ink geometry, overriding the OCR sentence-case prior.

TrOCR reads Sean's block capitals ``TASK TASK TASK`` as
``Task task task``: its language prior prefers sentence case and
nothing downstream questioned it. But case is observable in the
ink. Block/print capitals share a cap line and a baseline at
uniform height; mixed case does not -- x-height letters sit
significantly below the cap line, descenders drop below the
baseline. This module measures stroke-cluster heights against
the line's own cap-height/x-height geometry and restores case
the geometry supports:

- a line (or, when ink word segments align with OCR tokens, a
  word) whose letter clusters uniformly span cap line to
  baseline is uppercased, whatever the engine claimed;
- a word whose first cluster reaches the cap line while the
  rest does not is capitalised (``poop`` -> ``Poop``,
  ``let's`` -> ``Let's``);
- everything else passes through exactly as OCR read it.

Restoration only ever *adds* case. It never lowercases: an
engine reading that is already ALL CAPS (the handwritten-email
signal -- addresses written in caps on purpose) is never
downgraded on geometric suspicion, and dictionary reranking
already skips ALL-CAPS cores (wordrank.py), so a restored
``SEAN@EXAMPLE.COM`` survives downstream intact.

Honest limits, by construction:

- Letter clusters are strokes merged by x-overlap. Connected
  cursive is one cluster per word, so cluster count falls far
  below the letter count and the evidence check refuses --
  cursive capitals are not restored. This is a block/print
  capital detector.
- A lone word with no x-height reference in the line (``TASK``
  alone) is judged on uniformity, cluster count and cluster
  width alone. Tall narrow lowercase (``till``, ``fill``) is
  rejected by the width test -- capitals are wide, l/t/i stems
  are not -- but a wide-stemmed tall-only lowercase word could
  still false-positive. That is the price of restoring a lone
  ``TASK``; ``BPS_OCR_CASE_GEOMETRY=off`` disables the lot.
- Ascenders (b/d/h/k/l/t) reach the cap line like capitals;
  they only fail the uniformity test because their x-height
  neighbours give them away. A word of nothing but ascenders
  and capitals is indistinguishable from capitals by height.
"""

from __future__ import annotations

import os
import statistics

_OFF = ("off", "none", "false", "no", "0", "disabled")


def case_geometry_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return (env.get("BPS_OCR_CASE_GEOMETRY") or "").strip().lower() \
        not in _OFF


class _Cluster:
    """Strokes merged by x-overlap: roughly one printed letter."""

    __slots__ = ("x0", "y0", "x1", "y1")

    def __init__(self, rect):
        self.x0, self.y0 = float(rect.x0), float(rect.y0)
        self.x1, self.y1 = float(rect.x1), float(rect.y1)

    def absorb(self, rect):
        self.x0 = min(self.x0, float(rect.x0))
        self.y0 = min(self.y0, float(rect.y0))
        self.x1 = max(self.x1, float(rect.x1))
        self.y1 = max(self.y1, float(rect.y1))

    @property
    def width(self):
        return self.x1 - self.x0

    @property
    def height(self):
        return self.y1 - self.y0


def _clusters(rects) -> list[_Cluster]:
    """Merge stroke rects whose x-intervals overlap/touch.

    The legs of an A, the bar+stem of a T, the dot+stem of an i
    share x-range; neighbouring printed letters do not. A small
    tolerance (8% of the taller height) absorbs pen jitter
    without bridging letter spacing.
    """
    clusters: list[_Cluster] = []
    for rect in sorted(rects, key=lambda r: (r.x0, r.y0)):
        if rect.height <= 0 or rect.width < 0:
            continue
        placed = None
        for c in clusters:
            tol = 0.08 * max(c.height, rect.height)
            if rect.x0 <= c.x1 + tol and c.x0 <= rect.x1 + tol:
                placed = c
                break
        if placed is None:
            clusters.append(_Cluster(rect))
        else:
            placed.absorb(rect)
    clusters.sort(key=lambda c: c.x0)
    return clusters


class _Line:
    """Cap line / baseline / cap height measured from the ink."""

    def __init__(self, clusters):
        heights = sorted(c.height for c in clusters)
        # Cap height: near-max, robust to one stray tall stroke.
        self.cap_h = heights[min(len(heights) - 1,
                                 int(0.9 * len(heights)))]
        # Substantial clusters carry case evidence; dots, commas,
        # apostrophes, hyphens and underlines are too flat/small.
        self.kept = [c for c in clusters
                     if c.height >= 0.45 * self.cap_h]
        if self.kept:
            self.baseline = statistics.median(c.y1 for c in self.kept)
            tall = [c for c in self.kept
                    if c.height >= 0.8 * self.cap_h]
            self.cap_top = statistics.median(
                c.y0 for c in (tall or self.kept))
        else:
            self.baseline = self.cap_top = 0.0

    def is_cap_like(self, c) -> bool:
        """Cluster spans cap line to baseline, capital-wide."""
        return (c.height >= 0.78 * self.cap_h
                and c.y0 <= self.cap_top + 0.20 * self.cap_h
                and c.y1 >= self.baseline - 0.20 * self.cap_h
                and c.y1 <= self.baseline + 0.25 * self.cap_h
                and c.width >= 0.30 * c.height)

    def is_x_like(self, c) -> bool:
        """Cluster sits on the baseline, well below the cap line."""
        return (c.y0 >= self.cap_top + 0.28 * self.cap_h
                and abs(c.y1 - self.baseline) <= 0.20 * self.cap_h)


def _uniform_caps(line: _Line, clusters, alpha: int,
                  scale_evidence: bool = True) -> bool:
    """Clusters are uniformly cap-height: an ALL-CAPS word/line.

    Requires letter-level evidence: enough clusters for the
    letters OCR claims (cursive words fail this), at least
    three cap-like clusters (or every letter of a short word),
    no x-height/descender cluster giving mixed case away, and
    capital-like median width (tall narrow lowercase fails).
    """
    kept = [c for c in clusters if c in line.kept]
    if alpha < 2 or len(kept) < 2:
        return False
    if not scale_evidence:
        # No x-height reference anywhere in the line: uniform
        # height alone cannot tell small capitals from an
        # x-height lowercase word ("now go"). The caller only
        # allows this when the engine's own casing (sentence
        # case, e.g. "Task task") already hints at capitals.
        return False
    if len(kept) < 0.6 * alpha:
        return False  # connected script: no per-letter evidence
    cap = [c for c in kept if line.is_cap_like(c)]
    if len(cap) < min(3, alpha):
        return False
    if len(cap) < 0.85 * len(kept):
        return False
    if any(line.is_x_like(c) for c in kept):
        return False
    widths = statistics.median(c.width / c.height for c in cap)
    return widths >= 0.35


def _word_segments(line: _Line, clusters):
    """Split clusters into words on wide x-gaps, or None.

    Letter gaps in block writing run ~0.1-0.3 cap heights, word
    gaps ~0.5+. The threshold sits between; when it guesses
    wrong the segment count will not match the OCR token count
    and the caller falls back to whole-line judgement only.
    """
    if not clusters:
        return None
    segments = [[clusters[0]]]
    for prev, c in zip(clusters, clusters[1:], strict=False):
        if c.x0 - prev.x1 > 0.42 * line.cap_h:
            segments.append([c])
        else:
            segments[-1].append(c)
    return segments


def _capitalise(token: str) -> str:
    for i, ch in enumerate(token):
        if ch.isalpha():
            return token[:i] + ch.upper() + token[i + 1:]
    return token


def restore_case(text, rects, env=None):
    """Return *text* with geometry-supported case restored.

    *rects* are the ink stroke rects of the crop that produced
    *text* (same strokes the engine saw). No rects, no alpha,
    or geometry disabled: text unchanged. Never lowercases.
    """
    if not text or not rects or not case_geometry_enabled(env):
        return text
    alpha = sum(ch.isalpha() for ch in text)
    if alpha < 2:
        return text
    clusters = _clusters(rects)
    if len(clusters) < 2:
        return text
    line = _Line(clusters)
    if not line.kept or line.cap_h <= 0:
        return text

    # Scale is known when some cluster demonstrably is not
    # cap-height: x-height, descender, or plain shorter. Then a
    # uniform word reaching the cap line is capitals even if the
    # engine read it lowercase ("call task now" -> TASK).
    scale_known = any(
        line.is_x_like(c) or c.height < 0.7 * line.cap_h
        or c.y1 > line.baseline + 0.25 * line.cap_h
        for c in line.kept)
    # Without scale, only the engine's sentence-case flattening
    # signature ("Task task task") licences uniform->caps; an
    # all-lowercase reading stays lowercase.
    hinted = any(ch.isupper() for ch in text)
    tokens = text.split(" ")
    segments = _word_segments(line, clusters)
    if segments is not None and len(segments) == len(tokens):
        out = []
        for token, seg in zip(tokens, segments, strict=True):
            tok_alpha = sum(ch.isalpha() for ch in token)
            kept = [c for c in seg if c in line.kept]
            if tok_alpha >= 2 and _uniform_caps(
                    line, seg, tok_alpha,
                    scale_evidence=scale_known or hinted):
                out.append(token.upper())
            elif (kept and tok_alpha >= 2
                    and line.is_cap_like(kept[0])
                    # A lowercase t (ascender + crossbar) is
                    # cap-height but narrower than a capital;
                    # require capital width to capitalise.
                    and kept[0].width >= 0.48 * kept[0].height
                    and not all(line.is_cap_like(c) for c in kept[1:])):
                # Capital first letter, mixed rest: Poop, Let's.
                out.append(_capitalise(token))
            else:
                out.append(token)
        return " ".join(out)

    if _uniform_caps(line, clusters, alpha,
                     scale_evidence=scale_known or hinted):
        return text.upper()
    return text

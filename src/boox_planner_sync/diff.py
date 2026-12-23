"""Semantic per-page change detection.

BOOX may rewrite the whole PDF file on exit, so file/page byte hashes are
useless. Instead each page gets a signature from two independent views:

* annotation signature -- type, geometry and ink vertices of every
  annotation (catches BOOX ink stored as PDF annotations), and
* render signature -- hash of a low-resolution grayscale rendering
  (catches ink flattened into the page content stream, and any other
  visible change, regardless of how the file was rewritten).

A page counts as changed if either signature differs from baseline.
Baseline signatures are cached in the state file, so each run only
signatures the new file.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

import pymupdf

RENDER_DPI = 50


@dataclass
class PageSignature:
    annot_hash: str
    render_hash: str
    ink_points: int  # total ink vertices; used for erasure/retroactive revision detection

    def to_json(self) -> dict:
        return {
            "annot_hash": self.annot_hash,
            "render_hash": self.render_hash,
            "ink_points": self.ink_points,
        }

    @classmethod
    def from_json(cls, data: dict) -> PageSignature:
        return cls(**data)


def annot_points(vertices) -> list[tuple[float, float]]:
    """Flatten annotation vertices of any shape to (x, y) points.

    PyMuPDF vertex shape depends on annotation type: Ink is a list
    of strokes (list of points), Polygon/PolyLine/Square/Circle a
    flat list of points, markup annotations quadpoints, and some
    types a flat list of numbers. Assuming Ink nesting crashed on
    a heavily annotated planner ("cannot unpack non-iterable float
    object") and blocked the whole poll. Anything unrecognised is
    skipped, never fatal.
    """
    points: list[tuple[float, float]] = []

    def walk(node) -> None:
        if node is None or isinstance(node, (int, float, str, bytes)):
            return
        # pymupdf.Point / Rect-like
        if hasattr(node, "x") and hasattr(node, "y"):
            points.append((float(node.x), float(node.y)))
            return
        try:
            items = list(node)
        except TypeError:
            return
        if len(items) == 2 and all(isinstance(v, (int, float)) for v in items):
            points.append((float(items[0]), float(items[1])))
            return
        if items and all(isinstance(v, (int, float)) for v in items):
            # Flat coordinate list [x0, y0, x1, y1, ...]
            for i in range(0, len(items) - 1, 2):
                points.append((float(items[i]), float(items[i + 1])))
            return
        for item in items:
            walk(item)

    walk(vertices)
    return points


def _annot_signature(page: pymupdf.Page) -> tuple[str, int]:
    entries = []
    ink_points = 0
    for annot in page.annots() or []:
        vertices = annot.vertices or []
        points = annot_points(vertices)
        ink_points += len(points)
        # Preserve the historical Ink signature shape (list of
        # strokes) so existing baselines do not diff as changed;
        # flat-vertex types (which used to crash) sign as points.
        nested = bool(vertices) and all(
            isinstance(stroke, (list, tuple))
            and stroke
            and isinstance(stroke[0], (list, tuple))
            for stroke in vertices
            if stroke
        )
        signed = (
            [
                [[round(float(x), 1), round(float(y), 1)] for x, y in annot_points(stroke)]
                for stroke in vertices
                if stroke
            ]
            if nested
            else [[round(x, 1), round(y, 1)] for x, y in points]
        )
        entries.append(
            {
                "type": annot.type[0],
                "vertices": signed,
                "content": (annot.info or {}).get("content", ""),
            }
        )
    entries.sort(key=lambda e: json.dumps(e, sort_keys=True))
    blob = json.dumps(entries, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest(), ink_points


def page_signature(page: pymupdf.Page) -> PageSignature:
    annot_hash, ink_points = _annot_signature(page)
    pix = page.get_pixmap(dpi=RENDER_DPI, colorspace=pymupdf.csGRAY)
    render_hash = hashlib.sha256(pix.samples).hexdigest()
    return PageSignature(annot_hash=annot_hash, render_hash=render_hash, ink_points=ink_points)


def document_signatures(doc: pymupdf.Document) -> list[PageSignature]:
    return [page_signature(page) for page in doc]


def changed_pages(baseline: list[PageSignature], new: list[PageSignature]) -> list[int]:
    """0-based indices of pages that visibly changed vs baseline."""
    if len(baseline) != len(new):
        raise ValueError(
            f"page count changed ({len(baseline)} -> {len(new)}); "
            "planner file was probably replaced -- re-derive the page map"
        )
    return [
        i
        for i, (old, cur) in enumerate(zip(baseline, new, strict=False))
        if old.annot_hash != cur.annot_hash or old.render_hash != cur.render_hash
    ]

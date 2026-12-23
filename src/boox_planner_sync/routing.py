"""Work vs personal routing, controlled by margin glyphs.

Top-level deciding glyph (Sean): empty circle = personal only,
circle with an X through it (X may exceed the circle) = work only,
no circle = personal (no both-default). BPS_GLYPH_ROUTES overrides the mapping
(e.g. ``circle=personal,circle-x=work``; values work|personal|both|
none, any glyph kind may be mapped) and BPS_DEFAULT_ROUTE
(work|personal|both, default personal) sets the no-glyph route.

Safety: reflect/journal content NEVER routes to work, whatever glyph
(or absence of glyph) says. A day with separable non-reflect pages may
still send work a reflect-free extract; a reflect-only day sends work
nothing.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Mapping

ROUTES = ("work", "personal", "both", "none")
DEFAULT_GLYPH_ROUTES = {"circle": "personal", "circle-x": "work"}
DEFAULT_ROUTE = "personal"
# Page kinds that must never reach a work mailbox/calendar.
NEVER_WORK_KINDS = frozenset({"reflect", "journal"})


def parse_glyph_routes(spec: str | dict | None) -> dict[str, str]:
    routes = dict(DEFAULT_GLYPH_ROUTES)
    if not spec:
        return routes
    pairs = (
        [(str(k), str(v)) for k, v in spec.items()]
        if isinstance(spec, dict)
        else [chunk.partition("=")[::2] for chunk in str(spec).split(",") if chunk.strip()]
    )
    for glyph, route in pairs:
        glyph, route = glyph.strip().lower(), route.strip().lower()
        if not glyph or route not in ROUTES:
            print(
                f"boox-planner-sync: ignoring BPS_GLYPH_ROUTES entry "
                f"{glyph}={route}, expected route in {ROUTES}",
                file=sys.stderr,
            )
            continue
        routes[glyph] = route
    return routes


def configured_glyph_routes(env: Mapping[str, str] | None = None) -> dict[str, str]:
    return parse_glyph_routes((env if env is not None else os.environ).get("BPS_GLYPH_ROUTES"))


def configured_default_route(env: Mapping[str, str] | None = None) -> str:
    value = (env if env is not None else os.environ).get("BPS_DEFAULT_ROUTE") or DEFAULT_ROUTE
    value = value.strip().lower()
    if value not in ("work", "personal", "both"):
        print(
            f"boox-planner-sync: unknown BPS_DEFAULT_ROUTE={value!r}, using {DEFAULT_ROUTE!r}",
            file=sys.stderr,
        )
        return DEFAULT_ROUTE
    return value


def resolve_routes(
    glyph_kinds: Iterable[str],
    page_kinds: Iterable[str],
    routes: Mapping[str, str] | None = None,
    default_route: str | None = None,
) -> dict:
    """{'routes': [...], 'reason': str, 'work_safe_kinds': [...]}"""
    mapping = parse_glyph_routes(dict(routes)) if routes is not None else configured_glyph_routes()
    kinds = list(page_kinds)
    safe_kinds = [k for k in kinds if k not in NEVER_WORK_KINDS]
    wanted: set[str] = set()
    matched = []
    for glyph in glyph_kinds:
        route = mapping.get(str(glyph).lower())
        if route in ("work", "personal"):
            wanted.add(route)
            matched.append(glyph)
        elif route == "both":
            wanted.update(("work", "personal"))
            matched.append(glyph)
    if not wanted:
        fallback = default_route or configured_default_route()
        wanted = {"work", "personal"} if fallback == "both" else {fallback}
        reason = f"default-{fallback} (no circle glyph)"
    else:
        reason = f"glyph:{','.join(sorted(set(matched)))}"
    if "work" in wanted and not safe_kinds:
        # Reflect/journal only: safety rule beats the glyph.
        wanted.discard("work")
        wanted.add("personal")
        reason += "; work blocked: reflect/journal never routes to work"
    elif "work" in wanted and len(safe_kinds) != len(kinds):
        reason += "; work extract excludes reflect/journal pages"
    ordered = [r for r in ("personal", "work") if r in wanted]
    return {"routes": ordered, "reason": reason, "work_safe_kinds": safe_kinds}

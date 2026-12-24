"""Envelope (email) margin glyph: REPORT-ONLY by default.

Sean, 2026-12-24: the email glyph is not activated yet. Recognition
is reported (where seen, nearby text, what it would trigger) so he
can evaluate it; triggering (IMAP draft APPEND) happens only with
``BPS_ENVELOPE_MODE=draft``. ``BPS_ENVELOPE_MODE=off`` disables
reporting too. A tick/X inside a printed Top Priorities checkbox
must never read as an envelope: detection is margin-strip only,
requires a wide rectangle plus descending flap, and callers pass
printed checkbox rects as exclusions.

An envelope drawn in the margin strip beside an hour row means "turn
the handwriting on this row into an email draft". Detection is pure
stroke geometry, like the other glyphs in :mod:`.glyphs`: an envelope
is a rectangle-ish outline (one wide outline stroke, or top/bottom
horizontals and/or side verticals) plus a descending flap -- either
one wide chevron stroke (``v``) hanging from the top edge to about
mid-height, or two diagonal strokes from the top corners meeting
near the centre at mid-height. The flap requirement is what keeps a
plain rectangle/square out, and the outline requirement keeps a lone
triangle/chevron out; a plus or minus has neither.

The draft is built with :mod:`email.message`: first OCR line is the
subject, the rest is the body. Nothing is ever sent. When IMAP is
configured the draft is APPENDed to the Drafts folder (flagged
``\\Draft``) for the user to review, address and send themselves;
when the planner hour is still in the future the intended send time
is recorded in an ``X-Planner-Scheduled-Send`` header and a body
note, but no scheduler acts on it -- it is a reminder, not a promise.

IMAP is off unless ``BPS_IMAP_HOST``, ``BPS_IMAP_USER`` and
``BPS_IMAP_PASSWORD`` are all set. Optional: ``BPS_IMAP_PORT``
(default 993 with SSL, 143 without), ``BPS_IMAP_FOLDER`` (default
``Drafts``) and ``BPS_IMAP_SSL`` (default on; ``0/false/no/off``
selects a plain connection, e.g. for a local test server).
"""

from __future__ import annotations

import imaplib
import itertools
import os
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime

import pymupdf

from .glyphs import Glyph, HourRow, glyph_tag, parse_time_labels, stroke_rects

ENVELOPE_KIND = "envelope"

_FALSE = {"0", "false", "no", "off"}


# -- detection -------------------------------------------------------------


def _is_horizontal(rect: pymupdf.Rect) -> bool:
    w, h = rect.width, rect.height
    return w >= 8 and h <= 6 and w >= 2.5 * max(h, 0.5)


def _is_vertical(rect: pymupdf.Rect) -> bool:
    w, h = rect.width, rect.height
    return h >= 8 and w <= 6 and h >= 2.5 * max(w, 0.5)


def _is_diagonal(rect: pymupdf.Rect) -> bool:
    w, h = rect.width, rect.height
    return (
        w >= 4
        and h >= 3.5
        and 0.35 <= w / h <= 3.0
        and not _is_horizontal(rect)
        and not _is_vertical(rect)
    )


def _union(rects: list[pymupdf.Rect]) -> pymupdf.Rect:
    union = pymupdf.Rect(rects[0])
    for rect in rects[1:]:
        union |= rect
    return union


def _envelope_score(rects: list[pymupdf.Rect]) -> float | None:
    """Score a stroke cluster as an envelope; None when it is not one.

    Needs both halves, from distinct strokes: rectangle-ish outline
    evidence and a descending flap. Higher is a better fit.
    """
    if len(rects) < 2:
        return None
    union = _union(rects)
    width, height = union.width, union.height
    if not (14 <= width <= 36 and 9 <= height <= 26):
        return None
    if not 1.15 <= width / height <= 2.8:  # wider than tall; a square is out
        return None
    cx, cy = (union.x0 + union.x1) / 2, (union.y0 + union.y1) / 2

    # Outline evidence: one stroke spanning (nearly) the whole box --
    # a one-stroke rectangle, or an L/U stroke whose bounds do -- or
    # frame edges: top/bottom horizontals, left/right verticals.
    outline = any(r.width >= 0.82 * width and r.height >= 0.78 * height for r in rects)
    top = bottom = left = right = False
    for r in rects:
        rcx, rcy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        if _is_horizontal(r) and r.width >= 0.6 * width and abs(rcx - cx) <= 0.18 * width:
            if rcy <= union.y0 + 0.22 * height:
                top = True
            if rcy >= union.y1 - 0.22 * height:
                bottom = True
        if _is_vertical(r) and r.height >= 0.5 * height and abs(rcy - cy) <= 0.25 * height:
            if rcx <= union.x0 + 0.22 * width:
                left = True
            if rcx >= union.x1 - 0.22 * width:
                right = True
    edges = sum((top, bottom, left, right))
    frame_ok = outline or (top and bottom) or ((top or bottom) and (left or right))
    if not frame_ok:
        return None

    # Flap evidence: a chevron stroke, or a mirrored diagonal pair.
    # Either way the flap hangs from the top edge and its point lands
    # near mid-height -- never at the bottom (that is a point-up
    # triangle's diagonals, not a flap).
    flap_score: float | None = None
    for r in rects:
        # A chevron's bounds are wide and shallow, so no horizontal/
        # vertical exclusion here; the height band below is what keeps
        # a plain horizontal stroke from counting as a flap.
        if r.width >= 0.82 * width and r.height >= 0.78 * height:
            continue  # the outline stroke itself is not its own flap
        rcx = (r.x0 + r.x1) / 2
        if (
            r.width >= 0.6 * width
            and 0.25 * height <= r.height <= 0.8 * height
            and abs(rcx - cx) <= 0.15 * width
            and r.y0 <= union.y0 + 0.25 * height
            and union.y0 + 0.35 * height <= r.y1 <= union.y0 + 0.85 * height
        ):
            flap_score = 6.0 - abs(r.y1 - (union.y0 + 0.55 * height)) / height
            break
    if flap_score is None:
        left_diag = right_diag = False
        for r in rects:
            if not _is_diagonal(r):
                continue
            if r.y0 > union.y0 + 0.3 * height:
                continue  # must start at the top edge
            if not union.y0 + 0.35 * height <= r.y1 <= union.y0 + 0.85 * height:
                continue  # point lands mid-height, not at the base
            if r.x0 <= union.x0 + 0.25 * width and cx - 0.2 * width <= r.x1 <= cx + 0.15 * width:
                left_diag = True
            if r.x1 >= union.x1 - 0.25 * width and cx - 0.15 * width <= r.x0 <= cx + 0.2 * width:
                right_diag = True
        if left_diag and right_diag:
            flap_score = 6.0
    if flap_score is None:
        return None
    return flap_score + edges + (2.0 if outline else 0.0) - abs(width / height - 1.7)


def _nearest_row(rows: list[HourRow], y: float) -> HourRow | None:
    row = min(rows, key=lambda r: abs(r.center_y - y), default=None)
    if row is None or abs(row.center_y - y) > 0.75 * row.spacing:
        return None
    return row


def envelope_mode(env=None) -> str:
    """report (default) | draft | off."""
    env = os.environ if env is None else env
    raw = (env.get("BPS_ENVELOPE_MODE") or "report").strip().lower()
    return raw if raw in ("report", "draft", "off") else "report"


def envelope_report(glyphs, nearby_text=None, mode: str = "report") -> list[dict]:
    """Report records for recognized email glyphs (never triggers)."""
    nearby_text = nearby_text or {}
    records = []
    for g in glyphs:
        extent = g.extent
        record = {
            "glyph": "envelope",
            "zone": getattr(g, "zone", "margin"),
            "hour": g.row.display if g.row is not None else None,
            "position": ([round(extent.x0, 1), round(extent.y0, 1),
                          round(extent.x1, 1), round(extent.y1, 1)]
                         if extent is not None else None),
            "nearby_text": nearby_text.get(id(g)),
            "would_trigger": ("email-draft: OCR this hour's block into "
                              "an IMAP Drafts email (never auto-sent)"),
            "mode": mode,
            "triggered": mode == "draft",
            "report_only": mode != "draft",
        }
        record["tag"] = glyph_tag(record)
        records.append(record)
    return records


def detect_envelopes(rects: list[pymupdf.Rect], rows: list[HourRow],
                     exclude_rects=()) -> list[Glyph]:
    """Envelope glyphs in the margin strip, assigned to hour rows.

    Same conventions as :func:`.glyphs.detect_glyphs`: strokes right
    of the time labels are handwriting, never glyphs; the result is
    ``Glyph`` objects (kind ``"envelope"``, which is deliberately not
    in ``GLYPH_KINDS`` until the coordinator wires it into the glyph
    vocabulary) sorted by row. Clusters of 2-6 strokes are tried
    largest-first, so a 6-stroke envelope (frame + flap diagonals) is
    claimed whole rather than as a subset plus strays.
    """
    if not rows:
        return []
    margin_x = min(r.label_rect.x0 for r in rows)
    eligible = [
        i
        for i, r in enumerate(rects)
        if r.x1 <= margin_x + 2 and r.width <= 38 and r.height <= 28
        and max(r.width, r.height) >= 5
        # Checkbox ticks/X marks are never envelope parts.
        and not any(r.intersects(x) for x in exclude_rects)
    ]
    centers = {
        i: ((rects[i].x0 + rects[i].x1) / 2, (rects[i].y0 + rects[i].y1) / 2) for i in eligible
    }

    # Candidate clusters: for each stroke, combos among its near
    # neighbours (bounded to the nearest few, so a page full of margin
    # marks cannot blow up the combinatorics).
    combos: set[tuple[int, ...]] = set()
    for seed in eligible:
        sx, sy = centers[seed]
        neighbours = [
            i for i in eligible if abs(centers[i][0] - sx) <= 36 and abs(centers[i][1] - sy) <= 28
        ]
        neighbours.sort(key=lambda i: abs(centers[i][0] - sx) + abs(centers[i][1] - sy))
        neighbours = neighbours[:14]
        for size in range(2, min(6, len(neighbours)) + 1):
            for combo in itertools.combinations(sorted(neighbours), size):
                if seed in combo:
                    combos.add(combo)

    candidates: list[tuple[int, float, tuple[int, ...]]] = []
    for combo in combos:
        xs = [centers[i][0] for i in combo]
        ys = [centers[i][1] for i in combo]
        if max(xs) - min(xs) > 36 or max(ys) - min(ys) > 28:
            continue
        score = _envelope_score([rects[i] for i in combo])
        if score is not None:
            candidates.append((len(combo), score, combo))
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)

    used: set[int] = set()
    envelopes: list[Glyph] = []
    for _size, _score, combo in candidates:
        if not used.isdisjoint(combo):
            continue
        cluster = [rects[i] for i in combo]
        union = _union(cluster)
        row = _nearest_row(rows, (union.y0 + union.y1) / 2)
        if row is None:
            continue
        used.update(combo)
        envelopes.append(Glyph(kind=ENVELOPE_KIND, row=row, rects=cluster))
    envelopes.sort(key=lambda g: g.row.center_y)
    return envelopes


def page_envelopes(page: pymupdf.Page, rows: list[HourRow] | None = None,
                   exclude_rects=()) -> list[Glyph]:
    """Envelope glyphs on *page* from its ink annotations."""
    if rows is None:
        rows = parse_time_labels(page)
    return detect_envelopes(stroke_rects(page), rows,
                            exclude_rects=exclude_rects)


# -- draft building ----------------------------------------------------------


def _hour_display(hour: int, minute: int) -> str:
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12}:{minute:02d} {suffix}"


def _clean_lines(lines: Iterable[str] | str) -> list[str]:
    if isinstance(lines, str):
        lines = lines.splitlines()
    cleaned = [str(line).strip() for line in lines]
    while cleaned and not cleaned[0]:
        cleaned.pop(0)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return cleaned


def build_email_draft(
    lines: Iterable[str] | str,
    *,
    planner_date: date,
    row: HourRow | None = None,
    hour: int | None = None,
    minute: int = 0,
    now: datetime | None = None,
    sender: str | None = None,
    recipient: str | None = None,
) -> EmailMessage:
    """RFC 822 draft from OCR *lines* for one planner row.

    First non-empty line is the subject (whitespace collapsed, so a
    stray newline can never inject a header), the remaining lines are
    the body. ``X-Planner-Date`` is always set; ``X-Planner-Hour``
    (12-hour display, e.g. ``1:00 PM``) when a *row* or *hour* is
    given. When that planner date/time is strictly in the future
    relative to *now* (default: the current local time), an
    ``X-Planner-Scheduled-Send`` header (ISO 8601) and a body note
    record the intended send time. From/To are set only when given --
    addressing the draft is the user's job, as is sending it.
    """
    if row is not None:
        hour, minute = row.hour, row.minute
    cleaned = _clean_lines(lines)
    subject = " ".join(cleaned[0].split()) if cleaned else ""
    body_lines = cleaned[1:] if cleaned else []
    if not subject:
        subject = f"Planner draft {planner_date.isoformat()}"
        if hour is not None:
            subject += f" {_hour_display(hour, minute)}"
    if len(subject) > 120:
        subject = subject[:117].rstrip() + "..."

    moment = now if now is not None else datetime.now().astimezone()
    scheduled: datetime | None = None
    if hour is not None:
        scheduled = datetime.combine(planner_date, time(hour, minute), tzinfo=moment.tzinfo)
        if scheduled <= moment:
            scheduled = None

    body: list[str] = []
    if scheduled is not None:
        display = _hour_display(hour, minute)  # type: ignore[arg-type]  # set when scheduled
        body += [
            f"[Planner: intended send time {planner_date.isoformat()} {display}. "
            "This is a draft only -- review, address and send it yourself.]",
            "",
        ]
    body += body_lines

    msg = EmailMessage()
    if sender:
        msg["From"] = sender
    if recipient:
        msg["To"] = recipient
    msg["Subject"] = f"[boox-planner-sync] {subject}"
    msg["Date"] = format_datetime(moment)
    msg["X-Planner-Date"] = planner_date.isoformat()
    if hour is not None:
        msg["X-Planner-Hour"] = _hour_display(hour, minute)
    if scheduled is not None:
        msg["X-Planner-Scheduled-Send"] = scheduled.isoformat()
    msg["X-Planner-Source"] = "envelope-glyph"
    msg["X-Boox-Planner-Sync"] = "1"
    from .provenance import dated

    body += [
        "",
        dated(planner_date, "printed-date", kind="day").line(),
        "[boox-planner-sync] envelope draft",
    ]
    msg.set_content("\n".join(body) + ("\n" if body else ""))
    return msg


# Short alias for callers that prefer it.
build_draft = build_email_draft


# -- IMAP APPEND -------------------------------------------------------------

# imap_factory(host, port, ssl) -> IMAP-like object with login(),
# append(mailbox, flags, date_time, message) -> (typ, data), logout().
# Injectable for tests; the default builds imaplib.IMAP4[_SSL].
ImapFactory = Callable[[str, int, bool], object]


@dataclass
class ImapConfig:
    host: str | None = None
    port: int | None = None  # None -> 993 (SSL) / 143 (plain)
    username: str | None = None
    password: str | None = None
    folder: str = "Drafts"
    ssl: bool = True

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.username and self.password)

    @property
    def effective_port(self) -> int:
        return self.port if self.port is not None else (993 if self.ssl else 143)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ImapConfig:
        """Config from ``BPS_IMAP_*``; unconfigured/invalid -> disabled.

        Never raises: a bad port logs to stderr and disables IMAP, so
        a config typo cannot fail the pipeline -- it just means no
        drafts are appended.
        """
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            return (env.get(name) or "").strip() or None

        ssl_raw = get("BPS_IMAP_SSL")
        ssl = True if ssl_raw is None else ssl_raw.lower() not in _FALSE
        port: int | None = None
        port_raw = get("BPS_IMAP_PORT")
        if port_raw is not None:
            try:
                port = int(port_raw)
                if not 1 <= port <= 65535:
                    raise ValueError
            except ValueError:
                print(
                    f"boox-planner-sync: BPS_IMAP_PORT={port_raw!r} is not a "
                    "valid port; IMAP drafts disabled",
                    file=sys.stderr,
                )
                return cls()
        return cls(
            host=get("BPS_IMAP_HOST"),
            port=port,
            username=get("BPS_IMAP_USER"),
            password=get("BPS_IMAP_PASSWORD"),
            folder=get("BPS_IMAP_FOLDER") or "Drafts",
            ssl=ssl,
        )


def _default_imap_factory(host: str, port: int, ssl: bool) -> object:
    if ssl:
        return imaplib.IMAP4_SSL(host, port, timeout=30)
    return imaplib.IMAP4(host, port, timeout=30)


def append_draft(
    config: ImapConfig | None,
    msg: EmailMessage,
    imap_factory: ImapFactory | None = None,
) -> bool:
    """APPEND *msg* to the configured Drafts folder. Never sends.

    Returns False (touching nothing) when IMAP is not configured.
    Any failure -- connect, login, APPEND refused -- is logged to
    stderr and returns False; this never raises, so a mail problem
    cannot fail the pipeline. The ``\\Draft`` flag is requested, with
    one retry without flags for servers that reject it on APPEND.
    """
    if config is None or not config.enabled:
        return False
    factory = imap_factory or _default_imap_factory
    client = None
    try:
        payload = msg.as_bytes(policy=policy.SMTP)
        client = factory(config.host, config.effective_port, config.ssl)  # type: ignore[arg-type]
        client.login(config.username, config.password)
        typ, _data = client.append(config.folder, r"(\Draft)", None, payload)
        if typ != "OK":
            typ, _data = client.append(config.folder, None, None, payload)
        if typ != "OK":
            print(
                f"envelope draft IMAP append to {config.folder!r} refused: {typ}",
                file=sys.stderr,
            )
            return False
        return True
    except Exception as exc:  # a draft must never fail the pipeline
        print(f"envelope draft IMAP append failed: {exc}", file=sys.stderr)
        return False
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


def append_envelope_draft(
    config: ImapConfig | None,
    lines: Iterable[str] | str,
    *,
    planner_date: date,
    row: HourRow | None = None,
    hour: int | None = None,
    minute: int = 0,
    now: datetime | None = None,
    sender: str | None = None,
    recipient: str | None = None,
    imap_factory: ImapFactory | None = None,
) -> bool:
    """Build a draft from OCR *lines* and APPEND it; see append_draft.

    One-call convenience for the coordinator. When *sender* is not
    given and the IMAP username looks like an address, it becomes the
    From header so the draft opens ready to edit.
    """
    if config is None or not config.enabled:
        return False
    if sender is None and config.username and "@" in config.username:
        sender = config.username
    msg = build_email_draft(
        lines,
        planner_date=planner_date,
        row=row,
        hour=hour,
        minute=minute,
        now=now,
        sender=sender,
        recipient=recipient,
    )
    return append_draft(config, msg, imap_factory=imap_factory)

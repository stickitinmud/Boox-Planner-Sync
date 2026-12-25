"""Email delivery of the per-day ICS invite + extract PDF.

Optional and off by default: nothing is sent unless both BPS_SMTP_HOST
and BPS_EMAIL_TO are configured. When on, each touched day is emailed
as a METHOD:REQUEST calendar invitation (same deterministic UID and
SEQUENCE as the uploaded .ics, so revisions update the same event)
with the flattened extract PDF attached and any glyph-gated OCR lines
(12-hour display, e.g. ``1:00 PM ...``) in the body.

Delivery is best-effort by design: it runs after the WebDAV upload has
succeeded, and a failure is logged to stderr and swallowed -- it must
never fail the poll or block the baseline/ETag from advancing. Failed
deliveries queue in state["pending_deliveries"] and retry on the next
poll (including no-change polls), so a transient SMTP drop (e.g.
Gmail "Connection unexpectedly closed") does not lose the email.

TLS: port 465 = implicit SSL (SMTP_SSL, no STARTTLS); other ports use
STARTTLS when enabled, with EHLO before and after. BPS_SMTP_SSL
auto|true|false overrides.

Routing (routing.py): glyph-controlled work vs personal, default
personal, reflect/journal NEVER to work. Personal mail goes to
BPS_EMAIL_TO with the full extract; work mail (only when a route glyph
says work AND BPS_EMAIL_TO_WORK is set) goes there with the
work-section extract only (reflect included only when circled-X is
on the reflect page itself) -- no work extract, no work mail.

Work route may use its own SMTP server (BPS_SMTP_WORK_HOST/PORT/
USER/PASSWORD, e.g. Exchange smtp.office365.com:587 STARTTLS) so work
mail sends work->work while personal stays on BPS_SMTP_* (e.g. Gmail);
unset work values fall back to the personal server. Timed bracket /
attach ICS files are attached alongside the all-day ICS.

When BPS_GRAPH_TOKEN_FILE is set, work-route mail (invite and
cancellation) is sent via Microsoft Graph sendMail as the signed-in
work user instead of Exchange SMTP -- no SMTP AUTH / app password
needed (see graph-auth). Personal mail always stays SMTP.

BPS_EMAIL_WORK_ONLY=on (GUI checkbox "Work email only"): every
email copy, personal route included, is delivered only to
BPS_EMAIL_TO_WORK -- nothing is delivered to the personal/Gmail
inbox (no plus-folder addressing, no IMAP folder copy). The SMTP
server still sends (e.g. Gmail as outgoing only). Route labels,
UIDs and extract masking are unchanged; note this deliberately
sends the full personal extract to the work mailbox, so it is
opt-in only and needs BPS_EMAIL_TO_WORK set.

Route moves email a METHOD:CANCEL for the all-day UID to the old
route's recipient (same UID/SEQUENCE, no extract attached -- the new
route's extract must not leak back to the old mailbox) and the normal
REQUEST invite to the new route.

Every message is tagged ``[boox-planner-sync]`` (subject, body and
``X-Boox-Planner-Sync`` header, plus the event UID) so test mail is
one search away from cleanup. ``BPS_EMAIL_FOLDER`` routes test mail
out of the inbox: recipients without a plus-tag get
``+<folder>`` inserted (``me+boox-test@example.com``) for a Gmail
filter (label + Skip Inbox), and when ``BPS_IMAP_*`` is also
configured a copy is APPENDed to that IMAP folder/label.
"""

from __future__ import annotations

import os
import smtplib
import ssl
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from typing import TYPE_CHECKING

from .extract import windows_unique_name
from .glyphs import glyph_tag, glyph_tag_lines
from .ics import (
    PROJECT_TAG,
    build_cancel_ics,
    build_ics,
    event_summary,
    event_uid,
    route_event_uid,
    tag_line,
    work_variant_uid,
)
from .notes_ocr import notes_ocr_mode
from .sent_log import is_unchanged, parse_ics_object, record_sent

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids a cycle
    from .pipeline import DayResult

# smtp_factory(host, port) -> SMTP-like object usable as a context
# manager with starttls()/login()/send_message(). Injectable for tests.
SmtpFactory = Callable[[str, int], object]

_FALSE = {"0", "false", "no", "off"}


def _bare_address(value: str) -> str:
    """'Display Name <a@example.com>' -> 'a@example.com' (for mailto:)."""
    return parseaddr(value)[1] or value.strip()


def plus_address(address: str, folder: str) -> str:
    """Insert ``+<folder>`` into an address for filter routing.

    ``me@example.com`` + ``boox-test`` -> ``me+boox-test@example.com``.
    Already plus-tagged or non-address values pass through unchanged;
    folder is sanitised to address-safe characters.
    """
    tag = "".join(c if c.isalnum() or c in "-_" else "-" for c in folder.strip())
    tag = tag.strip("-_")
    bare = _bare_address(address)
    local, sep, domain = bare.partition("@")
    if not tag or not sep or "+" in local:
        return address
    return f"{local}+{tag}@{domain}"


@dataclass
class SmtpConfig:
    host: str | None = None
    port: int = 587
    username: str | None = None
    password: str | None = None
    starttls: bool = True
    use_ssl: bool | None = None  # None = auto (implicit SSL on port 465)
    email_from: str | None = None
    email_to: str | None = None  # personal route recipient(s)
    email_to_work: str | None = None  # work route recipient(s), BPS_EMAIL_TO_WORK
    extract_base_url: str | None = None
    email_folder: str | None = None  # test-folder routing, see module doc
    # Work-route SMTP override (Exchange); None = fall back to personal.
    work_host: str | None = None
    work_port: int | None = None
    work_username: str | None = None
    work_password: str | None = None
    # Graph sendMail for the work route (BPS_GRAPH_TOKEN_FILE); when
    # set it replaces Exchange SMTP for work mail.
    graph_token_file: str | None = None
    graph_tenant: str | None = None
    # BPS_EMAIL_WORK_ONLY: deliver every copy to the work address
    # only; personal/Gmail inbox gets nothing (see module doc).
    work_only: bool = False
    # BPS_NOTES_OCR: work (default) | on | off -- notes-section OCR
    # Markdown in the email body (notes_ocr.py).
    notes_ocr: str = "work"
    # BPS_CHECKLIST_EMAIL: work (default) | on | off -- Top
    # Priorities checklist (checked state per item) in email body.
    checklist_email: str = "work"
    # BPS_EMAIL_FORMAT: html (default) | markdown | both. Sean does
    # not love raw text: html = HTML part is the rendered body and
    # the plain part is clean readable text (no Markdown syntax);
    # markdown = plain part carries Markdown, no HTML alternative;
    # both = Markdown plain + HTML alternative (previous behaviour).
    email_format: str = "html"
    # BPS_EMAIL_PLAIN / BPS_EMAIL_HTML (GUI checkboxes, 2026-12-24):
    # explicit on/off for each body part, overriding the part
    # selection implied by email_format. None = derive from format
    # (markdown -> plain only; html/both -> plain + HTML, i.e.
    # multipart/alternative). Both off IS allowed (Sean,
    # 2026-12-24): the body then falls back to clean plain text.
    # Presentation only -- ICS/PDF attachments and Google/CalDAV
    # task delivery are decoupled from these toggles.
    _email_plain: bool | None = None
    _email_html: bool | None = None

    @property
    def email_plain(self) -> bool:
        plain, _html = self._parts()
        return plain

    @email_plain.setter
    def email_plain(self, value: bool | None) -> None:
        self._email_plain = value

    @property
    def email_html(self) -> bool:
        _plain, html = self._parts()
        return html

    @email_html.setter
    def email_html(self, value: bool | None) -> None:
        self._email_html = value

    @property
    def email_body_fallback(self) -> bool:
        """Both parts explicitly off: clean plain-text fallback."""
        return self._email_plain is False and self._email_html is False

    def _parts(self) -> tuple[bool, bool]:
        plain = self._email_plain
        html = self._email_html
        if plain is None:
            plain = True  # every format carries a plain part
        if html is None:
            html = self.email_format in ("html", "both")
        if not plain and not html:
            plain = True  # both-off fallback, see field comment
        return plain, html

    @property
    def implicit_ssl(self) -> bool:
        return self.port == 465 if self.use_ssl is None else self.use_ssl

    def server_for(self, route: str) -> tuple[str | None, int, str | None, str | None, bool]:
        """(host, port, username, password, implicit_ssl) for a route."""
        if route == "work" and (self.work_host or self.work_username):
            port = self.work_port or 587
            implicit = port == 465 if self.use_ssl is None else self.use_ssl
            return (
                self.work_host or self.host,
                port,
                self.work_username or self.username,
                self.work_password if self.work_password is not None else self.password,
                implicit,
            )
        return self.host, self.port, self.username, self.password, self.implicit_ssl

    def sender_for(self, route: str) -> str:
        if route == "work" and self.work_username:
            return self.work_username
        if route == "work" and self.graph_token_file and self.email_to_work:
            return self.email_to_work.split(",")[0].strip()
        return self.sender

    @property
    def enabled(self) -> bool:
        personal = bool(self.host and (self.email_to_work if self.work_only else self.email_to))
        work = bool(((self.work_host or self.host) or self.graph_token_file) and self.email_to_work)
        return personal or work

    def recipients_for(self, route: str) -> list[str]:
        # Work-only: personal copies go to the work address too,
        # never the personal/Gmail inbox (and no +folder tag).
        raw_value = (
            self.email_to_work if route == "work" or self.work_only else self.email_to
        )
        if not raw_value:
            return []
        raw = [a.strip() for a in raw_value.split(",") if a.strip()]
        if route == "personal" and self.email_folder and not self.work_only:
            return [plus_address(a, self.email_folder) for a in raw]
        return raw

    @property
    def sender(self) -> str:
        # From falls back to the SMTP login, then to the recipient
        # (mailing yourself from yourself still beats no From at all).
        return self.email_from or self.username or (self.recipients[0] if self.recipients else "")

    @property
    def recipients(self) -> list[str]:
        return self.recipients_for("personal")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SmtpConfig:
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            return env.get(name) or None

        starttls_raw = get("BPS_SMTP_STARTTLS")
        ssl_raw = (get("BPS_SMTP_SSL") or "auto").strip().lower()
        if ssl_raw not in ("auto", "true", "false", "1", "0", "yes", "no", "on", "off"):
            raise ValueError("BPS_SMTP_SSL must be auto, true or false")
        try:
            port = int(env.get("BPS_SMTP_PORT") or 587)
        except ValueError:
            raise ValueError("BPS_SMTP_PORT must be an integer") from None
        try:
            work_port = int(env["BPS_SMTP_WORK_PORT"]) if env.get("BPS_SMTP_WORK_PORT") else None
        except ValueError:
            raise ValueError("BPS_SMTP_WORK_PORT must be an integer") from None
        return cls(
            host=get("BPS_SMTP_HOST"),
            port=port,
            username=get("BPS_SMTP_USER"),
            password=get("BPS_SMTP_PASSWORD"),
            starttls=(True if starttls_raw is None else starttls_raw.strip().lower() not in _FALSE),
            use_ssl=None if ssl_raw == "auto" else ssl_raw in ("true", "1", "yes", "on"),
            email_from=get("BPS_EMAIL_FROM"),
            email_to=get("BPS_EMAIL_TO"),
            email_to_work=get("BPS_EMAIL_TO_WORK"),
            extract_base_url=get("BPS_EXTRACT_BASE_URL"),
            email_folder=get("BPS_EMAIL_FOLDER"),
            work_host=get("BPS_SMTP_WORK_HOST"),
            work_port=work_port,
            work_username=get("BPS_SMTP_WORK_USER"),
            work_password=get("BPS_SMTP_WORK_PASSWORD"),
            graph_token_file=get("BPS_GRAPH_TOKEN_FILE"),
            graph_tenant=get("BPS_GRAPH_TENANT") or get("BPS_GRAPH_TENANT_ID"),
            work_only=(get("BPS_EMAIL_WORK_ONLY") or "").strip().lower()
            in ("1", "true", "yes", "on"),
            notes_ocr=notes_ocr_mode(env),
            checklist_email=checklist_email_mode(env),
            email_format=email_format_mode(env),
            _email_plain=_env_bool(env, "BPS_EMAIL_PLAIN"),
            _email_html=_env_bool(env, "BPS_EMAIL_HTML"),
        )


def checklist_email_mode(env=None) -> str:
    """work (default) | on | off. ``on`` means every route."""
    import os as _os
    env = _os.environ if env is None else env
    raw = (env.get("BPS_CHECKLIST_EMAIL") or "work").strip().lower()
    return raw if raw in ("work", "on", "off") else "work"


def email_format_mode(env=None) -> str:
    """html (default) | markdown | both."""
    import os as _os
    env = _os.environ if env is None else env
    raw = (env.get("BPS_EMAIL_FORMAT") or "html").strip().lower()
    return raw if raw in ("html", "markdown", "both") else "html"


def _env_bool(env, name: str) -> bool | None:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return None
    return raw in ("1", "true", "yes", "on")


def email_parts_mode(env=None) -> tuple[bool, bool]:
    """Selected (plain_part, html_part) for an env mapping -- the
    GUI checkbox state. Both off stays (False, False) here; the
    message builder falls back to a clean plain-text body."""
    import os as _os
    env = _os.environ if env is None else env
    plain = _env_bool(env, "BPS_EMAIL_PLAIN")
    html = _env_bool(env, "BPS_EMAIL_HTML")
    if plain is None:
        plain = True
    if html is None:
        html = email_format_mode(env) in ("html", "both")
    return plain, html


def markdown_to_plain(md: str) -> str:
    """Clean readable plain text from notes Markdown: bullets as
    bullet chars, headings bare, emphasis markers stripped, indent
    preserved. No raw Markdown syntax for Sean's eyes."""
    import re as _re
    out = []
    for line in md.splitlines():
        stripped = line.lstrip()
        indent = line[:len(line) - len(stripped)]
        if stripped.startswith("#"):
            stripped = stripped.lstrip("#").strip()
            out.append(indent + stripped)
            continue
        if stripped.startswith(("- ", "* ")):
            stripped = "\u2022 " + stripped[2:]
        stripped = _re.sub(r"\*\*(.+?)\*\*", r"\1", stripped)
        stripped = _re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"\1", stripped)
        out.append(indent + stripped)
    return "\n".join(out)


def extract_url_for(config: SmtpConfig, day: DayResult, base_url: str | None = None) -> str | None:
    """Link to the uploaded extract, mirroring the pipeline's layout
    ([<planner-stem>/]extracts/YYYY/MM/YYYY-MM-DD.pdf under the
    output path; stem present in multi/folder mode)."""
    base = base_url if base_url is not None else config.extract_base_url
    if not base:
        return None
    d = day.date
    prefix = getattr(day, "output_prefix", "") or ""
    stem = f"{prefix}/" if prefix else ""
    return f"{base.rstrip('/')}/{stem}extracts/{d:%Y}/{d:%m}/{d.isoformat()}.pdf"


def _timed_paths_for_route(day: DayResult, route: str) -> list:
    """Bracket/attach ICS for this route (per-bracket routing).

    A circled-X beside one bracket routes that bracket alone; an
    unmarked bracket on a mixed day must not ride the work email.
    Legacy days without per-bracket routes fall back to the
    schedule section routes."""
    paths = list(getattr(day, "timed_ics_paths", None) or [])
    per_bracket = getattr(day, "timed_ics_routes", None) or {}
    if per_bracket:
        return [t for t in paths if route in (per_bracket.get(Path(t).name) or [])]
    schedule_routes = (getattr(day, "section_routes", None) or {}).get("schedule")
    if schedule_routes and route not in schedule_routes:
        return []
    return paths


def _route_uid(day: DayResult, route: str) -> str:
    """All-day UID of this route's copy (split work copy differs)."""
    stored = getattr(day, "route_event_uids", None) or {}
    if stored.get(route):
        return stored[route]
    return route_event_uid(day.date, route, getattr(day, "routes", None) or [route])


def _route_provenance(day: DayResult, route: str) -> dict:
    stored = getattr(day, "route_provenance", None) or {}
    return stored.get(route) or getattr(day, "provenance", None) or {}


def _route_page_provenance(day: DayResult, route: str) -> list[dict]:
    """Per-page provenance for the pages on this route's extract."""
    pages = list(getattr(day, "page_provenance", None) or [])
    if route == "work":
        kinds = set(getattr(day, "work_kinds", None) or [])
        pages = [rec for rec in pages if rec.get("kind") in kinds]
    return pages


def _timed_ics_for_email(
    path: Path, organizer: str, attendees: list[str], sequence: int | None = None
) -> bytes | None:
    """Uploaded timed ICS (METHOD:PUBLISH) as an emailed REQUEST invite."""
    try:
        text = path.read_text()
    except OSError:
        return None
    if "BEGIN:VEVENT" not in text:
        return None
    if sequence is not None:
        # Re-send: SEQUENCE must advance past the copy already sent
        # or clients ignore the invite as a duplicate revision.
        import re

        def _bump(match):
            return f"SEQUENCE:{max(sequence, int(match.group(1)))}"

        text = re.sub(r"^SEQUENCE:(\d+)", _bump, text, count=1, flags=re.MULTILINE)
    text = text.replace("METHOD:PUBLISH", "METHOD:REQUEST", 1)
    if "METHOD:REQUEST" not in text:
        text = text.replace("BEGIN:VEVENT", "METHOD:REQUEST\r\nBEGIN:VEVENT", 1)
    lines = [f"ORGANIZER:mailto:{organizer}"] if organizer else []
    lines += [f"ATTENDEE;ROLE=REQ-PARTICIPANT;RSVP=FALSE:mailto:{a}" for a in attendees]
    if lines and "ORGANIZER:" not in text:
        text = text.replace("END:VEVENT", "\r\n".join(lines) + "\r\nEND:VEVENT", 1)
    return text.encode()


def checklist_items(day) -> list[dict]:
    """Top Priorities items with checked state, for the email body.

    Sourced from checkbox classification (printed + hand-drawn);
    untouched empty printed slots are already excluded upstream.
    Distinct from the notes-OCR section.
    """
    items = []
    for rec in getattr(day, "checkbox_reports", []) or []:
        state = rec.get("state") or "open"
        text = (rec.get("text") or "").strip(" \t\"'.,;:!?()[]{}")
        if not text:
            continue  # no OCR text: no generic "Top priority N" pollution
        if any(i["text"] == text and i["state"] == state for i in items):
            continue
        items.append({"state": state, "text": text,
                      "box_source": rec.get("box_source"),
                      "mark": rec.get("mark")})
    return items


def checklist_lines(day) -> list[str]:
    items = checklist_items(day)
    if not items:
        return []
    lines = ["Top Priorities checklist:", ""]
    for it in items:
        box = "[x]" if it["state"] == "done" else "[?]" if it["state"] == "ambiguous" else "[ ]"
        suffix = " (check unclear)" if it["state"] == "ambiguous" else ""
        lines.append(f"- {box} {it['text']}{suffix}")
    lines.append("")
    return lines


def checklist_html(day) -> str:
    import html as _html
    items = checklist_items(day)
    if not items:
        return ""
    lis = []
    for it in items:
        checked = " checked" if it["state"] == "done" else ""
        suffix = " (check unclear)" if it["state"] == "ambiguous" else ""
        # No <label> wrapper: text inside a label tied to a
        # disabled checkbox is unselectable in some mail clients
        # (Sean could not select email text, 2026-12-24).
        lis.append(
            f'<li><input type="checkbox" disabled{checked}> '
            f'<span>{_html.escape(it["text"])}{suffix}</span></li>')
    return ("<h3>Top Priorities checklist</h3><ul>"
            + "".join(lis) + "</ul>")


def glyph_lines_for_route(day, route: str = "personal") -> list[str]:
    """Glyph transcription tags for one route copy of *day*.

    Pipeline precomputes per-route tags (bracket-span aware, so a
    personal appointment's glyphs stay out of the work copy).
    Fallback for days built without them (old pending records):
    derive from the glyph records, personal copy only -- never
    guess work-safe.
    """
    tags = getattr(day, "glyph_tags", None) or {}
    if tags:
        return list(tags.get(route) or [])
    if route != "personal":
        return []
    lines = glyph_tag_lines(list(getattr(day, "glyph_actions", []) or []))
    for rec in getattr(day, "resend_reports", []) or []:
        tag = rec.get("tag") or glyph_tag(rec)
        if tag and tag not in lines:
            lines.append(tag)
    return lines


def recognition_report_lines(day, route: str = "personal") -> list[str]:
    """Report-only recognition section for the email body.

    Email glyph sightings (not triggered), per-checkbox evaluation
    (printed/hand-drawn, mark type), recognized email addresses
    (never sent to). Empty when nothing was recognized.
    """
    lines: list[str] = []
    # Every registered glyph except the bracket transcribes as an
    # icon tag with zone position; envelope/resend get their tag on
    # their detailed line below instead of a second bare line.
    # Detailed lines are route-filtered by tag: a glyph routed to
    # the other copy never appears here. Without precomputed
    # per-route tags (old pending records) they are personal-only.
    def _rec_tag(rec, kind):
        return rec.get("tag") or glyph_tag({**rec, "glyph": rec.get("glyph") or kind})

    _route_tags = glyph_lines_for_route(day, route)
    _has_route_tags = bool(getattr(day, "glyph_tags", None))

    def _on_route(rec, kind):
        if _has_route_tags:
            return _rec_tag(rec, kind) in _route_tags
        return route == "personal"

    _envelopes = [r for r in getattr(day, "envelope_reports", []) or []
                  if _on_route(r, "envelope")]
    _resends = [r for r in getattr(day, "resend_reports", []) or []
                if _on_route(r, "resend")]
    _detailed = {_rec_tag(r, "envelope") for r in _envelopes}
    _detailed |= {_rec_tag(r, "resend") for r in _resends}
    for tag in _route_tags:
        if tag not in _detailed:
            lines.append(f"- {tag}")
    for rec in _envelopes:
        lines.append(
            f"- {_rec_tag(rec, 'envelope')} seen: "
            f"position={rec.get('position')} "
            f"nearby={rec.get('nearby_text')!r}; would trigger: "
            f"{rec.get('would_trigger')}; mode={rec.get('mode')} "
            f"(report-only, not triggered)"
            if not rec.get("triggered") else
            f"- {_rec_tag(rec, 'envelope')} seen: "
            f"position={rec.get('position')} "
            f"nearby={rec.get('nearby_text')!r}; triggered: "
            f"{rec.get('would_trigger')}")
    for rec in _resends:
        lines.append(
            f"- {_rec_tag(rec, 'resend')} seen "
            f"({rec.get('resend_glyph')}): "
            f"position={rec.get('position')}; "
            f"would trigger: {rec.get('would_trigger')}; "
            f"mode={rec.get('mode')}"
            + ("" if rec.get("triggered") else " (report-only, not triggered)"))
    for rec in getattr(day, "checkbox_reports", []) or []:
        lines.append(
            f"- Checkbox slot {rec.get('slot')}: {rec.get('box_source')} "
            f"box, state={rec.get('state')}, mark={rec.get('mark')}")
    for rec in getattr(day, "ocr_reports", []) or []:
        conf = rec.get("confidence")
        weakest = rec.get("weakest_token") or {}
        wprob = weakest.get("probability")
        low = rec.get("low_confidence")
        if low is None:  # older records: sequence-only rule
            low = conf is not None and conf < 0.70
        if not low:
            continue
        alts = ", ".join(
            f"{a.get('text')!r}" for a in rec.get("alternatives") or []
            if a.get("text") and a.get("text") != rec.get("text"))
        conf_txt = f"{conf:.0%}" if conf is not None else "unknown"
        weak_txt = ""
        if wprob is not None and weakest.get("text") is not None:
            weak_txt = (f"; weakest token (raw reading) {weakest['text']!r} "
                        f"{wprob:.0%} at position "
                        f"{weakest.get('position')}")
        lines.append(
            f"- OCR low confidence ({conf_txt}) "
            f"[{rec.get('context') or 'ocr'}]: {rec.get('text')!r}"
            + weak_txt
            + (f"; alternatives: {alts}" if alts else "")
            + "; correct it with: boox-planner-sync ocr-learn "
              "--raw <reading> --corrected <text>")
    for rec in getattr(day, "email_addresses", []) or []:
        lines.append(
            f"- Email address recognized (report-only, not sent to): "
            f"{rec.get('address')}"
            + (f" (domain corrected from {rec.get('raw')!r})"
               if rec.get("domain_corrected") else ""))
    lines = list(dict.fromkeys(lines))  # dedupe, order kept
    if not lines:
        return []
    return ["Recognition report (report-only):", *lines, ""]


def build_message(
    config: SmtpConfig,
    day: DayResult,
    extract_pdf: bytes | None = None,
    extract_base_url: str | None = None,
    route: str = "personal",
    include_all_day: bool = True,
) -> EmailMessage:
    """Build the invitation email for one touched day.

    Subject is the event summary; body carries the OCR lines and, when
    BPS_EXTRACT_BASE_URL is set, a link to the uploaded extract. The
    ICS is attached as text/calendar; method=REQUEST (with ORGANIZER /
    ATTENDEE) and the extract as application/pdf. If *extract_pdf* is
    not given it is read from ``day.extract_path`` when that exists.
    """
    d = day.date
    recipients = config.recipients_for(route)
    if route == "work":
        # Safety: work mail only carries the work-section extract; reflect
        # is in it only via the explicit reflect-page glyph (work_kinds).
        extract_path = getattr(day, "work_extract_path", None)
        kinds = getattr(day, "work_kinds", None) or [
            k for k in day.kinds if k not in ("reflect", "journal")
        ]
        if extract_path is None or not kinds:
            raise ValueError("work route blocked: no work-section extract")
        url = None  # full-extract link would expose reflect pages
    else:
        extract_path = day.extract_path
        kinds = day.kinds
        url = extract_url_for(config, day, extract_base_url)
    extract_name = Path(extract_path).name if extract_path else f"{d.isoformat()}.pdf"

    # Multipart sanity: text/plain carries Markdown notes; the
    # text/html alternative carries the same content with nested
    # lists rendered as HTML. Same structure, no duplication --
    # standard multipart/alternative, clients pick one part.
    body_before = [
        f"Planner pages for {d.isoformat()} ({', '.join(kinds)}). Route: {route}.",
        "",
    ]
    if day.ocr_lines:
        body_before += ["OCR:", *day.ocr_lines, ""]
    notes_md = getattr(day, "notes_markdown", "") or ""
    notes_html = getattr(day, "notes_html", "") or ""
    # work_only: the personal-route copy is delivered to the work
    # mailbox, so work-gated sections belong in it too.
    _work_dest = route == "work" or config.work_only
    include_notes = bool(notes_md) and (
        config.notes_ocr == "on"
        or (config.notes_ocr == "work" and _work_dest))
    body_lines = list(body_before)
    include_checklist = bool(checklist_items(day)) and (
        config.checklist_email == "on"
        or (config.checklist_email == "work" and _work_dest))
    if include_checklist:
        body_lines += checklist_lines(day)
    if include_notes:
        plain_notes = (notes_md
                       if config.email_format in ("markdown", "both")
                       and not config.email_body_fallback
                       else markdown_to_plain(notes_md))
        body_lines += ["Notes (OCR):", "", plain_notes, ""]
    # Reflect OCR: separate section, stricter routing than notes.
    # Personal copy only (and not when work_only redirects that
    # copy to the work mailbox); work copy only when reflect is
    # explicitly in work_kinds (circled-X on the reflect page).
    reflect_md = getattr(day, "reflect_markdown", "") or ""
    reflect_html = getattr(day, "reflect_html", "") or ""
    include_reflect = bool(reflect_md) and config.notes_ocr != "off" and (
        (route == "personal" and not config.work_only)
        or (route == "work" and "reflect" in kinds))
    if include_reflect:
        plain_reflect = (reflect_md
                         if config.email_format in ("markdown", "both")
                         and not config.email_body_fallback
                         else markdown_to_plain(reflect_md))
        body_lines += ["Reflect (OCR):", "", plain_reflect, ""]
    body_after: list[str] = []
    body_after += recognition_report_lines(day, route)
    if url:
        body_after += [f"Extract: {url}", ""]
    body_lines += body_after
    timed_paths = _timed_paths_for_route(day, route)
    # Duplicates allowed; a date alone is not a unique identifier.
    # Attachment filename collisions in one message get
    # Windows-style " (1)", " (2)" suffixes.
    taken_names: set[str] = set()
    ics_name = windows_unique_name(f"{d.isoformat()}.ics", taken_names)
    timed_names = [windows_unique_name(Path(t).name, taken_names) for t in timed_paths]
    extract_name = windows_unique_name(extract_name, taken_names)
    attached = [f"{ics_name} (calendar invite)"] if include_all_day else []
    attached += [f"{name} (timed block invite)" for name in timed_names]
    attached.append(extract_name)
    body_after.append("Attached: " + ", ".join(attached) + ".")
    body_lines.append("Attached: " + ", ".join(attached) + ".")
    from .provenance import as_provenance

    uid = _route_uid(day, route)
    # Route provenance is the first extract page's provenance, and
    # page_provenance lists every extract page including that first
    # one -- emitting both duplicated the line. Dedupe exact lines,
    # keeping per-page provenance for the remaining pages.
    provenance_lines = [as_provenance(_route_provenance(day, route) or None, d).line()]
    for rec in _route_page_provenance(day, route):
        line = as_provenance(rec, d).line()
        if line not in provenance_lines:
            provenance_lines.append(line)
    body_after += ["", *provenance_lines]
    body_after.append(tag_line(uid))
    body_lines += ["", *provenance_lines]
    body_lines.append(tag_line(uid))

    msg = EmailMessage()
    msg["From"] = config.sender_for(route)
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = f"{PROJECT_TAG} {event_summary(d)}"
    msg["X-Boox-Planner-Sync"] = "1"
    msg["X-Planner-UID"] = uid
    msg["X-Planner-Route"] = route
    if config.email_folder and not config.work_only:
        msg["X-Planner-Folder"] = config.email_folder
    # Body parts per GUI toggles: plain only, HTML only, or both
    # (multipart/alternative -- clients pick one, usually HTML).
    html_body = None
    if config.email_html:
        import html as _html
        # Explicit user-select: some clients otherwise treat the
        # rendered HTML as unselectable (Sean, 2026-12-24). There
        # was no user-select:none anywhere; this makes the intent
        # unambiguous and pairs with dropping the disabled-
        # checkbox <label> in checklist_html.
        html_body = ('<html><body style="user-select:text;'
                     '-webkit-user-select:text"><p>') + _html.escape(
            "\n".join(body_before)).replace("\n", "<br>") + "</p>"
        if include_checklist:
            html_body += checklist_html(day)
        if include_notes:
            html_body += "<h3>Notes (OCR)</h3>" + (
                notes_html or "<pre>" + _html.escape(
                    markdown_to_plain(notes_md)) + "</pre>")
        if include_reflect:
            html_body += "<h3>Reflect (OCR)</h3>" + (
                reflect_html or "<pre>" + _html.escape(
                    markdown_to_plain(reflect_md)) + "</pre>")
        if day.ocr_lines:
            pass  # already in body_before
        html_body += "<pre>" + _html.escape(
            "\n".join(body_after)) + "</pre></body></html>"
    if config.email_plain:
        msg.set_content("\n".join(body_lines) + "\n")
        if html_body is not None:
            msg.add_alternative(html_body, subtype="html")
    else:
        msg.set_content(html_body, subtype="html")

    ics_text = build_ics(
        d,
        day.sequence,
        extract_name,
        kinds,
        extract_url=url,
        ocr_lines=day.ocr_lines if route == "personal" else [],
        method="REQUEST",
        organizer=_bare_address(config.sender_for(route)),
        attendees=[_bare_address(a) for a in recipients],
        provenance=_route_provenance(day, route) or None,
        uid=uid,
        glyph_lines=glyph_lines_for_route(day, route),
    )
    if include_all_day:
        msg.add_attachment(
            ics_text.encode(),
            maintype="text",
            subtype="calendar",
            filename=ics_name,
            params={"method": "REQUEST", "charset": "utf-8"},
        )
    for timed, timed_name in zip(timed_paths, timed_names, strict=True):
        payload = _timed_ics_for_email(
            Path(timed),
            _bare_address(config.sender_for(route)),
            [_bare_address(a) for a in recipients],
            sequence=day.sequence,
        )
        if payload is not None:
            msg.add_attachment(
                payload,
                maintype="text",
                subtype="calendar",
                filename=timed_name,
                params={"method": "REQUEST", "charset": "utf-8"},
            )

    if extract_pdf is None and extract_path is not None:
        path = Path(extract_path)
        if path.exists():
            extract_pdf = path.read_bytes()
    if extract_pdf is not None:
        msg.add_attachment(
            extract_pdf,
            maintype="application",
            subtype="pdf",
            filename=extract_name,
        )
    return msg


def build_cancellation_message(config: SmtpConfig, day: DayResult, route: str) -> EmailMessage:
    """METHOD:CANCEL for the all-day UID on the route it moved away from."""
    d = day.date
    recipients = config.recipients_for(route)
    all_day_uids = {event_uid(d), work_variant_uid(event_uid(d))}
    event = next(
        (
            c
            for c in (getattr(day, "cancellations", None) or [])
            if c.get("route") == route and c.get("kind") == "event" and c.get("uid") in all_day_uids
        ),
        None,
    )
    if event is None:
        from datetime import timedelta

        event = {
            "uid": event_uid(d),
            "summary": event_summary(d),
            "dtstart": d.strftime("%Y%m%d"),
            "dtend": (d + timedelta(days=1)).strftime("%Y%m%d"),
            "is_date": True,
        }
    msg = EmailMessage()
    msg["From"] = config.sender_for(route)
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = f"{PROJECT_TAG} Cancelled: {event_summary(d)}"
    msg["X-Boox-Planner-Sync"] = "1"
    msg["X-Planner-UID"] = event["uid"]
    msg["X-Planner-Route"] = route
    msg["X-Planner-Cancel"] = "1"
    if config.email_folder and not config.work_only:
        msg["X-Planner-Folder"] = config.email_folder
    cancel_text = (
        f"Planner entry for {d.isoformat()} moved off the {route} route; "
        f"this copy is cancelled.\n\n{tag_line(event['uid'])}\n"
    )
    if config.email_plain:
        msg.set_content(cancel_text)
        if config.email_html:
            import html as _html

            msg.add_alternative(
                '<html><body style="user-select:text;'
                '-webkit-user-select:text"><pre>'
                + _html.escape(cancel_text) + "</pre></body></html>",
                subtype="html")
    else:
        import html as _html

        msg.set_content(
            '<html><body style="user-select:text;'
            '-webkit-user-select:text"><pre>'
            + _html.escape(cancel_text) + "</pre></body></html>",
            subtype="html")
    ics_text = build_cancel_ics(
        [event],
        day.sequence,
        organizer=_bare_address(config.sender_for(route)),
        attendees=[_bare_address(a) for a in recipients],
    )
    msg.add_attachment(
        ics_text.encode(),
        maintype="text",
        subtype="calendar",
        filename=f"{d.isoformat()}-cancel-{route}.ics",
        params={"method": "CANCEL", "charset": "utf-8"},
    )
    return msg


class SmtpDeliveryError(RuntimeError):
    """SMTP failure with an actionable, secret-free message."""


def _default_smtp_factory(host: str, port: int, use_ssl: bool = False):
    if use_ssl:
        return smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
    return smtplib.SMTP(host, port, timeout=30)


def send_message(
    config: SmtpConfig,
    msg: EmailMessage,
    smtp_factory: SmtpFactory | None = None,
    route: str = "personal",
) -> None:
    host, port, username, password, implicit_ssl = config.server_for(route)
    try:
        if smtp_factory is not None:
            smtp_cm = smtp_factory(host, port)
        else:
            smtp_cm = _default_smtp_factory(host, port, implicit_ssl)
        with smtp_cm as smtp:
            if hasattr(smtp, "ehlo"):
                smtp.ehlo()
            if config.starttls and not implicit_ssl:
                try:
                    smtp.starttls(context=ssl.create_default_context())
                except TypeError:  # injected fakes without context kwarg
                    smtp.starttls()
                if hasattr(smtp, "ehlo"):
                    smtp.ehlo()
            if username:
                smtp.login(username, password or "")
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise SmtpDeliveryError(
            f"SMTP authentication failed for {route} route "
            "(Gmail needs an app password; Exchange may need SMTP AUTH enabled)"
        ) from None
    except (smtplib.SMTPException, OSError) as exc:
        mode = "implicit SSL" if implicit_ssl else "STARTTLS" if config.starttls else "plain"
        raise SmtpDeliveryError(
            f"SMTP {mode} to {host}:{port} failed: {exc} "
            "(Gmail/Exchange: port 587 + STARTTLS, Gmail also 465 + implicit SSL; "
            "queued for retry next poll)"
        ) from None


def _append_folder_copy(config: SmtpConfig, msg: EmailMessage, imap_factory=None) -> None:
    """Best-effort IMAP APPEND copy to BPS_EMAIL_FOLDER (test folder).

    Only when BPS_IMAP_* is configured; failures log and swallow --
    the SMTP send already succeeded and stays the record.
    """
    if not config.email_folder:
        return
    try:
        from dataclasses import replace

        from .envelope import ImapConfig, append_draft

        imap = ImapConfig.from_env()
        if imap.enabled:
            append_draft(replace(imap, folder=config.email_folder), msg, imap_factory)
    except Exception as exc:  # folder copy must never fail delivery
        print(f"email folder append failed: {exc}", file=sys.stderr)


def deliver_day(
    config: SmtpConfig,
    day: DayResult,
    smtp_factory: SmtpFactory | None = None,
    extract_base_url: str | None = None,
    imap_factory=None,
    route: str = "personal",
    cancellation: bool = False,
    graph_sender=None,
    include_all_day: bool = True,
) -> bool:
    """Email one day on one route. False when disabled/no recipient.

    Raises on SMTP/build failure; callers that must not fail (the
    poller) should use deliver_days(), which logs and swallows.
    """
    if not config.enabled or day.skipped_erasure:
        return False
    if not config.recipients_for(route):
        return False
    msg = (
        build_cancellation_message(config, day, route)
        if cancellation
        else build_message(config, day, extract_base_url=extract_base_url, route=route,
                           include_all_day=include_all_day)
    )
    if route == "work" and config.graph_token_file:
        if graph_sender is not None:
            graph_sender(msg)
        else:
            from .graph_adapter import GraphClient, GraphConfig

            GraphClient(
                GraphConfig(token_file=config.graph_token_file, tenant=config.graph_tenant)
            ).send_mail(msg)
    else:
        send_message(config, msg, smtp_factory=smtp_factory, route=route)
    if route == "personal" and not config.work_only:
        _append_folder_copy(config, msg, imap_factory)
    return True


def _pending_record(day: DayResult, extract_base_url=None, route="personal", config=None) -> dict:
    return {
        "date": day.date.isoformat(),
        "kinds": list(day.kinds),
        "sequence": day.sequence,
        "ocr_lines": list(day.ocr_lines),
        "notes_markdown": getattr(day, "notes_markdown", "") or "",
        "notes_html": getattr(day, "notes_html", "") or "",
        "reflect_markdown": getattr(day, "reflect_markdown", "") or "",
        "reflect_html": getattr(day, "reflect_html", "") or "",
        "envelope_reports": list(getattr(day, "envelope_reports", []) or []),
        "glyph_actions": list(getattr(day, "glyph_actions", []) or []),
        "glyph_tags": dict(getattr(day, "glyph_tags", {}) or {}),
        "resend_reports": list(getattr(day, "resend_reports", []) or []),
        "output_prefix": getattr(day, "output_prefix", "") or "",
        "checkbox_reports": list(getattr(day, "checkbox_reports", []) or []),
        "ocr_reports": list(getattr(day, "ocr_reports", []) or []),
        "email_addresses": list(getattr(day, "email_addresses", []) or []),
        "extract_path": str(day.extract_path) if day.extract_path else None,
        "extract_base_url": extract_base_url,
        "provenance": day.provenance or {},
        "route": route,
        "routes": list(getattr(day, "routes", ["personal"])),
        "work_extract_path": str(day.work_extract_path)
        if getattr(day, "work_extract_path", None)
        else None,
        "work_kinds": list(getattr(day, "work_kinds", [])),
        "cancellations": list(getattr(day, "cancellations", []) or []),
        "removed_routes": list(getattr(day, "removed_routes", []) or []),
        "timed_ics_paths": [str(t) for t in getattr(day, "timed_ics_paths", []) or []],
        "section_routes": dict(getattr(day, "section_routes", {}) or {}),
        "timed_ics_routes": dict(getattr(day, "timed_ics_routes", {}) or {}),
        "route_event_uids": dict(getattr(day, "route_event_uids", {}) or {}),
        "route_provenance": dict(getattr(day, "route_provenance", {}) or {}),
        "page_provenance": list(getattr(day, "page_provenance", []) or []),
        # Per-planner work-recipient override must survive retries.
        "email_to_work": getattr(config, "email_to_work", None),
        "attempts": 0,
    }


def _day_from_record(record: dict) -> DayResult:
    from datetime import date as _date

    from .pipeline import DayResult

    return DayResult(
        date=_date.fromisoformat(record["date"]),
        pages=[],
        kinds=record.get("kinds") or ["day"],
        extract_path=Path(record["extract_path"]) if record.get("extract_path") else None,
        ics_path=None,
        sequence=record.get("sequence", 0),
        ocr_lines=record.get("ocr_lines") or [],
        notes_markdown=record.get("notes_markdown") or "",
        notes_html=record.get("notes_html") or "",
        reflect_markdown=record.get("reflect_markdown") or "",
        reflect_html=record.get("reflect_html") or "",
        envelope_reports=record.get("envelope_reports") or [],
        glyph_actions=record.get("glyph_actions") or [],
        glyph_tags=record.get("glyph_tags") or {},
        resend_reports=record.get("resend_reports") or [],
        output_prefix=record.get("output_prefix") or "",
        checkbox_reports=record.get("checkbox_reports") or [],
        ocr_reports=record.get("ocr_reports") or [],
        email_addresses=record.get("email_addresses") or [],
        provenance=record.get("provenance") or {},
        routes=record.get("routes") or [record.get("route", "personal")],
        work_extract_path=Path(record["work_extract_path"])
        if record.get("work_extract_path")
        else None,
        work_kinds=record.get("work_kinds") or [],
        cancellations=record.get("cancellations") or [],
        removed_routes=record.get("removed_routes") or [],
        timed_ics_paths=[Path(t) for t in record.get("timed_ics_paths") or []],
        section_routes=record.get("section_routes") or {},
        timed_ics_routes=record.get("timed_ics_routes") or {},
        route_event_uids=record.get("route_event_uids") or {},
        route_provenance=record.get("route_provenance") or {},
        page_provenance=record.get("page_provenance") or [],
    )


def _queue_pending(state, record: dict) -> None:
    if state is None:
        return
    queue = state.data.setdefault("pending_deliveries", [])
    # One queued record per date/route/cancellation, newest wins:
    # a flood of revisions of the same UID must not queue a flood
    # of retry emails for the same event.
    key = (
        record.get("page_key") or record["date"],
        record.get("route", "personal"),
        bool(record.get("cancellation")),
    )
    queue[:] = [
        r
        for r in queue
        if (r.get("page_key") or r.get("date"), r.get("route", "personal"), bool(r.get("cancellation"))) != key
    ]
    record = {**record, "attempts": record.get("attempts", 0) + 1}
    queue.append(record)


def retry_pending_deliveries(
    config: SmtpConfig | None,
    state,
    smtp_factory: SmtpFactory | None = None,
    imap_factory=None,
    graph_sender=None,
) -> int:
    """Retry queued email deliveries; successes leave the queue."""
    if config is None or not config.enabled or state is None:
        return 0
    pending = list(state.data.get("pending_deliveries") or [])
    if not pending:
        return 0
    # Collapse a pre-existing flooded queue: same date/route/
    # cancellation (same UID) retries once, highest SEQUENCE wins.
    collapsed: dict = {}
    for record in pending:
        key = (
            record.get("page_key") or record.get("date"),
            record.get("route", "personal"),
            bool(record.get("cancellation")),
        )
        prior = collapsed.get(key)
        if prior is None or record.get("sequence", 0) >= prior.get("sequence", 0):
            collapsed[key] = record
    pending = list(collapsed.values())
    state.data["pending_deliveries"] = []
    sent = 0
    for record in pending:
        if record.get("notes_email"):
            retry_config = config
            if record.get("email_to_work"):
                from dataclasses import replace as _replace
                retry_config = _replace(
                    config, email_to_work=record["email_to_work"])
            try:
                pages = [_page_from_record(r) for r in record["pages"]]
                msg = build_notes_message(
                    retry_config, pages,
                    route=record.get("route", "personal"))
                send_message(retry_config, msg,
                             smtp_factory=smtp_factory,
                             route=record.get("route", "personal"))
                sent += 1
            except Exception as exc:
                print(f"indexed notes email retry failed: {exc}",
                      file=sys.stderr)
                _queue_pending(state, record)
            continue
        if record.get("page_email"):
            retry_config = config
            if record.get("email_to_work"):
                from dataclasses import replace as _replace
                retry_config = _replace(
                    config, email_to_work=record["email_to_work"])
            try:
                if deliver_page(
                        retry_config, _page_from_record(record),
                        smtp_factory=smtp_factory,
                        route=record.get("route", "personal"),
                        imap_factory=imap_factory,
                        graph_sender=graph_sender):
                    sent += 1
            except Exception as exc:
                print(f"note page email retry failed for "
                      f"{record.get('page_key')}: {exc}", file=sys.stderr)
                _queue_pending(state, record)
            continue
        # Re-send is a new revision: SEQUENCE increments so a client
        # that already processed the first attempt applies this copy
        # instead of ignoring it as a duplicate. The bump is written
        # back to day state so the next pipeline revision continues
        # above it, never reusing this SEQUENCE for new content.
        record = {**record, "sequence": int(record.get("sequence", 0)) + 1}
        day_state = (state.data.get("days") or {}).get(record.get("date"))
        if isinstance(day_state, dict):
            day_state["sequence"] = max(int(day_state.get("sequence", -1)), record["sequence"])
        day = _day_from_record(record)
        retry_config = config
        if record.get("email_to_work"):
            from dataclasses import replace as _replace

            retry_config = _replace(config, email_to_work=record["email_to_work"])
        try:
            if deliver_day(
                retry_config,
                day,
                smtp_factory=smtp_factory,
                extract_base_url=record.get("extract_base_url"),
                imap_factory=imap_factory,
                route=record.get("route", "personal"),
                cancellation=bool(record.get("cancellation")),
                graph_sender=graph_sender,
            ):
                sent += 1
                for entry in _objects_for_day(
                        retry_config, day, record.get("route", "personal"),
                        bool(record.get("cancellation"))):
                    record_sent(state, entry["planner"],
                                record.get("route", "personal"),
                                day.date.isoformat(), entry["obj"],
                                kind=entry["kind"])
        except Exception as exc:
            print(
                f"email delivery retry failed for {record['date']} "
                f"(attempt {record.get('attempts', 0) + 1}): {exc}",
                file=sys.stderr,
            )
            _queue_pending(state, record)
    return sent


# -- sent-object dedupe -------------------------------------------------
# Sean 2026-12-24: identical ICS objects must never resend on later
# polls. Local state (sent_log.py) is authoritative; unchanged
# objects are dropped from the email, and a day/route with nothing
# changed sends no email at all. Changed content sends. A fresh
# resend-glyph sighting (BPS_RESEND_MODE=on only) bypasses the log
# for the appointment at that hour, once per sighting.

def _objects_for_day(config, day, route, cancellation=False):
    """[{kind, obj, path}] for everything this email would carry."""
    planner = getattr(day, "output_prefix", "") or "default"
    if cancellation:
        msg_ics = build_cancellation_message(config, day, route)
        for part in msg_ics.walk():
            if part.get_content_type() == "text/calendar":
                obj = parse_ics_object(part.get_payload(decode=True).decode())
                return [{"kind": "cancel", "obj": obj, "path": None,
                         "planner": planner}]
        return []
    objects = []
    # All-day object: same build build_message uses (hash excludes
    # organizer/attendees/sequence/dtstamp).
    extract_path = (getattr(day, "work_extract_path", None)
                    if route == "work" else day.extract_path)
    kinds = (getattr(day, "work_kinds", None) or day.kinds) if route == "work" \
        else day.kinds
    url = None if route == "work" else extract_url_for(config, day)
    ics_text = build_ics(
        day.date, day.sequence,
        Path(extract_path).name if extract_path else f"{day.date.isoformat()}.pdf",
        kinds, extract_url=url,
        ocr_lines=day.ocr_lines if route == "personal" else [],
        method="REQUEST", provenance=_route_provenance(day, route) or None,
        uid=_route_uid(day, route))
    objects.append({"kind": "invite", "obj": parse_ics_object(ics_text),
                    "path": None, "planner": planner})
    for timed in _timed_paths_for_route(day, route):
        try:
            text = Path(timed).read_text()
        except OSError:
            continue
        objects.append({"kind": "invite", "obj": parse_ics_object(text),
                        "path": Path(timed), "planner": planner})
    return objects


def _resend_targets(state, day, objects):
    """UIDs a fresh resend-glyph sighting asks to resend, plus the
    sighting keys to mark triggered after a successful send.
    Report-only mode never targets anything."""
    targets, sightings = set(), []
    root = getattr(state, "_root", state) if state is not None else {}
    triggered = set(root.get("resend_triggered") or [])
    for rec in getattr(day, "resend_reports", []) or []:
        if rec.get("mode") != "on" or not rec.get("triggered"):
            continue
        if rec.get("sighting") in triggered:
            continue
        # Hierarchy: glyph inside a nested appointment also counts
        # for every outer appointment containing it, innermost
        # first. Prefer the report's attributed appointments (UIDs);
        # fall back to time containment over the ICS objects.
        timed = [o for o in objects
                 if o["path"] is not None and not o["obj"]["is_date"]
                 and len(o["obj"]["dtstart"]) >= 13]
        attributed = [a.get("uid") for a in rec.get("appointments") or []
                      if a.get("uid")]
        matched = []
        for uid in attributed:  # already innermost-first
            matched += [o for o in timed
                        if o["obj"]["uid"] == uid
                        or o["obj"]["uid"].startswith(uid + "-")]
        if not matched:
            t = (rec.get("hour_value") or 0) * 60 + \
                (rec.get("minute_value") or 0)

            def _mins(v):
                return int(v[9:11]) * 60 + int(v[11:13]) \
                    if len(v or "") >= 13 else None

            matched = [o for o in timed
                       if _mins(o["obj"]["dtstart"]) is not None
                       and _mins(o["obj"]["dtend"]) is not None
                       and _mins(o["obj"]["dtstart"]) <= t
                       < _mins(o["obj"]["dtend"])]
            matched.sort(key=lambda o: _mins(o["obj"]["dtend"])
                         - _mins(o["obj"]["dtstart"]))
        if not matched:  # no containing timed block: all-day copy
            matched = [o for o in objects if o["path"] is None]
        for o in matched:
            targets.add(o["obj"]["uid"])
        if matched:
            sightings.append(rec.get("sighting"))
    return targets, sightings

# -- indexed/general notes: ONE aggregate email per poll ----------
# Sean, 2026-12-25: day-associated material (schedule ICS, Top
# Priorities/tasks, day notes, reflect, More) stays one day email.
# Indexed/general notes are not attached to a date; ALL indexed
# pages touched in one poll/session (a 3-hour meeting across many
# pages) dump into ONE email: full-page OCR + extract PDFs,
# provenance page/note number, undated flagged, stroke timestamp
# when available, index title/date when readable. No ICS unless a
# dated index entry exists (entry_ics_paths). Previously these
# pages were uploaded to Extracts and delivered to Google/Graph
# only -- no email ever left, which is why Note 3 "was not picked
# up".

def page_email_key(page) -> str:
    return f"page-{page.page + 1}"


def _page_label(page) -> str:
    meta = getattr(page, "meta", None) or {}
    if page.kind == "notes-index":
        return f"Notes index (page {page.page + 1})"
    if meta.get("note_number") is not None:
        return f"Note {meta['note_number']}"
    return f"Notes page {page.page + 1}"


def _page_subject(page) -> str:
    return _notes_subject([page])


def _notes_subject(pages) -> str:
    # One aggregate email for every indexed page touched in a
    # poll/session (Sean, 2026-12-25): a 3-hour meeting across
    # many indexed pages is ONE email, not one per page.
    labels = [_page_label(p) for p in pages]
    label = "Notes - " + ", ".join(labels) if len(pages) > 1 else labels[0]
    if len(pages) == 1:
        title = (getattr(pages[0], "index_title", None) or "").strip()
        if title:
            label += f" - {title}"
    if all(getattr(p, "index_date", None) for p in pages):
        label += " (" + ", ".join(p.index_date for p in pages) + ")"
    elif any((getattr(p, "provenance", None) or {}).get("undated", True)
             for p in pages):
        label += " (undated)"
    return f"{PROJECT_TAG} {label}"


def _build_notes_aggregate(config, pages, route):
    recipients = config.recipients_for(route)
    body = [f"Indexed notes from {len(pages)} page(s) touched in one "
            f"sync. Route: {route}.", ""]
    html_sections = []
    _work_dest = route == "work" or config.work_only
    taken: set[str] = set()
    attachments = []
    for page in pages:
        meta = getattr(page, "meta", None) or {}
        prov = getattr(page, "provenance", None) or {}
        heading = _page_label(page)
        if meta.get("note_number") is not None:
            heading += f" (planner page {page.page + 1})"
        body += [f"== {heading} ==", ""]
        if getattr(page, "index_title", None):
            body += [f"Index title: {page.index_title}", ""]
        if getattr(page, "index_date", None):
            body += [f"Index entry date: {page.index_date}", ""]
        elif prov.get("undated", True):
            body += ["Undated note: no calendar invite; provenance "
                     "date is stroke timestamp when available, else "
                     "sync-day fallback, never a page date.", ""]
        for rec in getattr(page, "index_records", None) or []:
            bits = [f"Note {rec.get('note_number')}"]
            if rec.get("title"):
                bits.append(str(rec["title"]))
            bits.append(rec.get("date") or "undated")
            body.append("- " + " - ".join(bits))
        if getattr(page, "index_records", None):
            body.append("")
        md = getattr(page, "notes_markdown", "") or ""
        include_ocr = bool(md) and (
            config.notes_ocr == "on"
            or (config.notes_ocr == "work" and _work_dest))
        if include_ocr:
            plain = (md if config.email_format in ("markdown", "both")
                     and not config.email_body_fallback
                     else markdown_to_plain(md))
            body += ["Notes (OCR):", "", plain, ""]
            if getattr(page, "notes_html", ""):
                html_sections.append(
                    f"<h3>{heading} (OCR)</h3>" + page.notes_html)
        elif md:
            body += ["Notes OCR withheld by BPS_NOTES_OCR route "
                     "gate; extract PDF attached.", ""]
        else:
            body += ["No OCR text (OCR off or nothing read); "
                     "extract PDF attached.", ""]
        for rec in getattr(page, "ocr_reports", None) or []:
            if rec.get("low_confidence"):
                conf = rec.get("confidence")
                pct = f"{round(conf * 100)}%" if conf is not None else "?"
                body.append(f"- OCR low confidence ({pct}) "
                            f"[{rec.get('context')}]: {rec.get('text')!r}")
        from datetime import date as _date
        from .provenance import as_provenance
        fallback = (_date.fromisoformat(prov["date"])
                    if prov.get("date") else _date.today())
        body += [as_provenance(prov or None, fallback).line(), ""]
        for ics in getattr(page, "entry_ics_paths", None) or []:
            attachments.append((Path(ics), windows_unique_name(
                Path(ics).name, taken), "text", "calendar"))
        if getattr(page, "extract_path", None):
            attachments.append((Path(page.extract_path),
                                windows_unique_name(
                                    Path(page.extract_path).name, taken),
                                "application", "pdf"))
    body.append("Attached: " + ", ".join(
        name + (" (calendar invite)" if main == "text" else "")
        for _path, name, main, _sub in attachments) + ".")
    uid = "planner-notes-" + "-".join(
        str((getattr(p, "meta", None) or {}).get("note_number")
            or p.page + 1) for p in pages) + "@boox-planner-sync"
    body.append(tag_line(uid))
    msg = EmailMessage()
    msg["From"] = config.sender_for(route)
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = _notes_subject(pages)
    msg["X-Boox-Planner-Sync"] = "1"
    msg["X-Planner-UID"] = uid
    msg["X-Planner-Route"] = route
    if config.email_folder and not config.work_only:
        msg["X-Planner-Folder"] = config.email_folder
    html_body = None
    if config.email_html:
        import html as _html
        html_body = ('<html><body style="user-select:text;'
                     '-webkit-user-select:text"><pre>') + _html.escape(
            "\n".join(body)) + "</pre>" + "".join(html_sections) \
            + "</body></html>"
    if config.email_plain:
        msg.set_content("\n".join(body) + "\n")
        if html_body is not None:
            msg.add_alternative(html_body, subtype="html")
    else:
        msg.set_content(html_body, subtype="html")
    for path, name, main, sub in attachments:
        try:
            payload = path.read_bytes()
        except OSError:
            continue
        if main == "text":
            payload = _timed_ics_for_email(
                path, _bare_address(config.sender_for(route)),
                [_bare_address(a) for a in recipients]) or payload
            msg.add_attachment(payload, maintype=main, subtype=sub,
                               filename=name,
                               params={"method": "REQUEST",
                                       "charset": "utf-8"})
        else:
            msg.add_attachment(payload, maintype=main, subtype=sub,
                               filename=name)
    return msg

def build_page_message(config: SmtpConfig, page, route: str = "personal") -> EmailMessage:
    """Email for one indexed/general notes page (aggregate of one)."""
    return build_notes_message(config, [page], route=route)


def build_notes_message(config: SmtpConfig, pages, route: str = "personal") -> EmailMessage:
    """ONE aggregate email for all indexed pages touched in a poll.

    Sections in page order, every extract PDF attached, dated
    entry ICS attached, undated flagged per page.
    """
    pages = sorted(pages, key=lambda p: p.page)
    if len(pages) != 1:
        return _build_notes_aggregate(config, pages, route)
    page = pages[0]
    recipients = config.recipients_for(route)
    meta = getattr(page, "meta", None) or {}
    prov = getattr(page, "provenance", None) or {}
    if page.kind == "notes-index":
        what = f"Notes index page {page.page + 1}"
    elif meta.get("note_number") is not None:
        what = f"Indexed Note {meta['note_number']} (planner page {page.page + 1})"
    else:
        what = f"Notes page {page.page + 1}"
    body = [f"{what}. Route: {route}.", ""]
    if getattr(page, "index_title", None):
        body += [f"Index title: {page.index_title}", ""]
    if getattr(page, "index_date", None):
        body += [f"Index entry date: {page.index_date}", ""]
    elif prov.get("undated", True):
        body += ["Undated note: not attached to a planner day, so no "
                 "calendar invite. Date below is provenance only "
                 "(stroke timestamp when available, else sync-day "
                 "fallback), never a page date.", ""]
    records = getattr(page, "index_records", None) or []
    if records:
        body.append("Index entries with ink:")
        for rec in records:
            bits = [f"Note {rec.get('note_number')}"]
            if rec.get("title"):
                bits.append(str(rec["title"]))
            bits.append(rec.get("date") or "undated")
            body.append("- " + " - ".join(bits))
        body.append("")
    md = getattr(page, "notes_markdown", "") or ""
    html_notes = getattr(page, "notes_html", "") or ""
    _work_dest = route == "work" or config.work_only
    include_ocr = bool(md) and (
        config.notes_ocr == "on"
        or (config.notes_ocr == "work" and _work_dest))
    if include_ocr:
        plain = (md if config.email_format in ("markdown", "both")
                 and not config.email_body_fallback
                 else markdown_to_plain(md))
        body += ["Notes (OCR):", "", plain, ""]
    elif md:
        body += ["Notes OCR withheld by BPS_NOTES_OCR route gate; "
                 "extract PDF attached.", ""]
    else:
        body += ["No OCR text (OCR off or nothing read); extract "
                 "PDF attached.", ""]
    for rec in getattr(page, "ocr_reports", None) or []:
        if rec.get("low_confidence"):
            conf = rec.get("confidence")
            pct = f"{round(conf * 100)}%" if conf is not None else "?"
            body.append(
                f"- OCR low confidence ({pct}) [{rec.get('context')}]: "
                f"{rec.get('text')!r}")
    if any(r.get("low_confidence")
           for r in getattr(page, "ocr_reports", None) or []):
        body.append("")
    taken: set[str] = set()
    attachments: list[tuple[Path, str, str, str]] = []
    for ics in getattr(page, "entry_ics_paths", None) or []:
        attachments.append((Path(ics), windows_unique_name(
            Path(ics).name, taken), "text", "calendar"))
    extract_path = getattr(page, "extract_path", None)
    extract_name = None
    if extract_path:
        extract_name = windows_unique_name(Path(extract_path).name, taken)
        attachments.append((Path(extract_path), extract_name,
                            "application", "pdf"))
    body.append("Attached: " + ", ".join(
        name + (" (calendar invite)" if main == "text" else "")
        for _path, name, main, _sub in attachments) + ".")
    from datetime import date as _date

    from .provenance import as_provenance
    fallback = _date.fromisoformat(prov["date"]) if prov.get("date") else _date.today()
    body += ["", as_provenance(prov or None, fallback).line()]
    uid = (f"planner-note-{meta['note_number']}@boox-planner-sync"
           if meta.get("note_number") is not None
           else f"planner-page-{page.page + 1}@boox-planner-sync")
    body.append(tag_line(uid))
    msg = EmailMessage()
    msg["From"] = config.sender_for(route)
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = _page_subject(page)
    msg["X-Boox-Planner-Sync"] = "1"
    msg["X-Planner-UID"] = uid
    msg["X-Planner-Route"] = route
    if config.email_folder and not config.work_only:
        msg["X-Planner-Folder"] = config.email_folder
    html_body = None
    if config.email_html:
        import html as _html
        html_body = ('<html><body style="user-select:text;'
                     '-webkit-user-select:text"><pre>') + _html.escape(
            "\n".join(body)) + "</pre>"
        if include_ocr and html_notes:
            html_body += "<h3>Notes (OCR)</h3>" + html_notes
        html_body += "</body></html>"
    if config.email_plain:
        msg.set_content("\n".join(body) + "\n")
        if html_body is not None:
            msg.add_alternative(html_body, subtype="html")
    else:
        msg.set_content(html_body, subtype="html")
    for path, name, main, sub in attachments:
        try:
            payload = path.read_bytes()
        except OSError:
            continue
        if main == "text":
            payload = _timed_ics_for_email(
                path, _bare_address(config.sender_for(route)),
                [_bare_address(a) for a in recipients]) or payload
            msg.add_attachment(payload, maintype=main, subtype=sub,
                               filename=name,
                               params={"method": "REQUEST",
                                       "charset": "utf-8"})
        else:
            msg.add_attachment(payload, maintype=main, subtype=sub,
                               filename=name)
    return msg


def deliver_page(config, page, smtp_factory=None, route="personal",
                 imap_factory=None, graph_sender=None) -> bool:
    if not config.enabled or not config.recipients_for(route):
        return False
    msg = build_page_message(config, page, route=route)
    if route == "work" and config.graph_token_file:
        if graph_sender is not None:
            graph_sender(msg)
        else:
            from .graph_adapter import GraphClient, GraphConfig
            GraphClient(GraphConfig(
                token_file=config.graph_token_file,
                tenant=config.graph_tenant)).send_mail(msg)
    else:
        send_message(config, msg, smtp_factory=smtp_factory, route=route)
    if route == "personal" and not config.work_only:
        _append_folder_copy(config, msg, imap_factory)
    return True


def _pending_page_record(page, route="personal", config=None) -> dict:
    prov = getattr(page, "provenance", None) or {}
    return {
        "page_email": True,
        "page_key": page_email_key(page),
        "date": prov.get("date") or "",
        "route": route,
        "page": page.page, "kind": page.kind,
        "meta": dict(getattr(page, "meta", None) or {}),
        "extract_path": str(page.extract_path) if page.extract_path else None,
        "entry_ics_paths": [str(x) for x in page.entry_ics_paths or []],
        "index_records": list(page.index_records or []),
        "notes_markdown": page.notes_markdown or "",
        "notes_html": page.notes_html or "",
        "ocr_reports": list(page.ocr_reports or []),
        "index_title": page.index_title,
        "index_date": page.index_date,
        "provenance": prov,
        "routes": list(page.routes or ["personal"]),
        "output_prefix": getattr(page, "output_prefix", "") or "",
        "email_to_work": getattr(config, "email_to_work", None),
        "attempts": 0,
    }


def _pending_notes_record(pages, route="personal", config=None) -> dict:
    records = [_pending_page_record(p, route, config=config) for p in pages]
    return {
        "notes_email": True,
        "page_key": "notes-" + "-".join(r["page_key"] for r in records),
        "date": records[0]["date"] if records else "",
        "route": route,
        "pages": records,
        "email_to_work": getattr(config, "email_to_work", None),
        "attempts": 0,
    }


def _page_from_record(record: dict):
    from .pipeline import PageResult
    return PageResult(
        page=record["page"], kind=record["kind"],
        meta=record.get("meta") or {},
        extract_path=Path(record["extract_path"]) if record.get("extract_path") else None,
        entry_ics_paths=[Path(x) for x in record.get("entry_ics_paths") or []],
        index_records=record.get("index_records") or [],
        notes_markdown=record.get("notes_markdown") or "",
        notes_html=record.get("notes_html") or "",
        ocr_reports=record.get("ocr_reports") or [],
        index_title=record.get("index_title"),
        index_date=record.get("index_date"),
        provenance=record.get("provenance") or {},
        routes=record.get("routes") or ["personal"],
        output_prefix=record.get("output_prefix") or "")


def deliver_pages_detailed(config, pages, smtp_factory=None,
                           imap_factory=None, state=None,
                           graph_sender=None) -> dict:
    """ONE aggregate email per route for all indexed pages touched.

    Returns {"notes": {route: sent_bool}, "page_keys": [...]}.
    Best-effort; failures queue one aggregate pending record.
    Non-note pages ignored (overviews/ranges keep existing paths).
    """
    detail: dict = {"notes": {}, "page_keys": []}
    if config is None or not config.enabled:
        return detail
    note_pages = [p for p in pages if p.kind in ("note", "notes-index")]
    detail["page_keys"] = [page_email_key(p) for p in note_pages]
    routes = sorted({r for p in note_pages for r in (p.routes or ["personal"])})
    for route in routes:
        if not config.recipients_for(route):
            continue
        route_pages = [p for p in note_pages
                       if route in (p.routes or ["personal"])]
        try:
            msg = build_notes_message(config, route_pages, route=route)
            if route == "work" and config.graph_token_file:
                if graph_sender is not None:
                    graph_sender(msg)
                else:
                    from .graph_adapter import GraphClient, GraphConfig
                    GraphClient(GraphConfig(
                        token_file=config.graph_token_file,
                        tenant=config.graph_tenant)).send_mail(msg)
            else:
                send_message(config, msg, smtp_factory=smtp_factory,
                             route=route)
            if route == "personal" and not config.work_only:
                _append_folder_copy(config, msg, imap_factory)
            detail["notes"][route] = True
        except Exception as exc:
            print(f"indexed notes email failed ({route}): {exc}",
                  file=sys.stderr)
            detail["notes"][route] = False
            _queue_pending(state, _pending_notes_record(
                route_pages, route, config=config))
    return detail

def deliver_days_detailed(
    config: SmtpConfig | None,
    days: list[DayResult],
    smtp_factory: SmtpFactory | None = None,
    extract_base_url: str | None = None,
    imap_factory=None,
    state=None,
    graph_sender=None,
) -> dict:
    """Email every touched day; returns {date: {route: sent_bool}}."""
    return _deliver_days(
        config, days, smtp_factory, extract_base_url, imap_factory, state, graph_sender
    )[1]


def _deliver_days(
    config,
    days,
    smtp_factory=None,
    extract_base_url=None,
    imap_factory=None,
    state=None,
    graph_sender=None,
):
    """Email every touched day, best-effort. Returns how many were sent.

    Never raises: a failure for one day is logged, queued in
    state["pending_deliveries"] for the next poll, and the remaining
    days are still attempted. Disabled config is a silent no-op.
    """
    detail: dict = {}
    if config is None or not config.enabled:
        return 0, detail
    sent = 0
    seen_jobs: set = set()
    for day in days:
        if day.skipped_erasure:
            continue
        # Cancellations to removed routes first, then invites to the
        # current routes. Detail keys: "<route>" invite, "cancel:<route>".
        cancel_routes = list(getattr(day, "removed_routes", None) or [])
        all_day_uids = {event_uid(day.date), work_variant_uid(event_uid(day.date))}
        for cancel in getattr(day, "cancellations", None) or []:
            # A split appearing/disappearing changes the work copy's
            # UID within the work route: the old UID must be
            # cancelled there even though the route itself remains.
            if (
                cancel.get("kind") == "event"
                and cancel.get("uid") in all_day_uids
                and cancel.get("route") not in cancel_routes
            ):
                cancel_routes.append(cancel["route"])
        jobs = [(route, True) for route in cancel_routes]
        jobs += [(route, False) for route in getattr(day, "routes", None) or ["personal"]]
        for route, cancellation in jobs:
            # Same date/UID/route once per delivery run, however
            # many planner variants produced it.
            job_key = (day.date.isoformat(), _route_uid(day, route), route, cancellation)
            if job_key in seen_jobs:
                continue
            seen_jobs.add(job_key)
            if not config.recipients_for(route):
                continue
            detail_key = f"cancel:{route}" if cancellation else route
            # Sent-object dedupe: drop unchanged objects; skip the
            # email entirely when nothing changed and no fresh
            # resend-glyph sighting asks for it again.
            send_day, include_all_day, to_record, sightings = day, True, [], []
            if state is not None:
                try:
                    objects = _objects_for_day(config, day, route, cancellation)
                except Exception:
                    objects = []
                if objects:
                    targets, sightings = _resend_targets(state, day, objects)
                    keep = [o for o in objects
                            if o["obj"]["uid"] in targets
                            or not is_unchanged(state, o["planner"], route,
                                                o["obj"], o["kind"])]
                    if not keep:
                        detail.setdefault(day.date.isoformat(), {})[detail_key] = True
                        suppressed = getattr(day, "sent_suppressed", None)
                        if suppressed is None:
                            day.sent_suppressed = suppressed = []
                        suppressed.append({
                            "route": route, "cancellation": cancellation,
                            "uids": [o["obj"]["uid"] for o in objects]})
                        continue
                    to_record = keep
                    include_all_day = any(o["path"] is None for o in keep)
                    kept_paths = [o["path"] for o in keep if o["path"] is not None]
                    if len(kept_paths) != len(_timed_paths_for_route(day, route)):
                        from dataclasses import replace as _rep
                        send_day = _rep(day, timed_ics_paths=kept_paths)
            try:
                if deliver_day(
                    config,
                    send_day,
                    smtp_factory=smtp_factory,
                    extract_base_url=extract_base_url,
                    imap_factory=imap_factory,
                    route=route,
                    cancellation=cancellation,
                    graph_sender=graph_sender,
                    include_all_day=include_all_day,
                ):
                    sent += 1
                    if state is not None:
                        root = getattr(state, "_root", state)
                        for entry in to_record:
                            record_sent(
                                state, entry["planner"], route,
                                day.date.isoformat(), entry["obj"],
                                kind=entry["kind"],
                                resend=entry["obj"]["uid"] in
                                _resend_targets(state, day, to_record)[0])
                        if sightings:
                            done = root.setdefault("resend_triggered", [])
                            done.extend(k for k in sightings if k not in done)
                    detail.setdefault(day.date.isoformat(), {})[detail_key] = True
            except Exception as exc:  # email must never fail the poll
                print(
                    f"email delivery failed for {day.date.isoformat()} ({detail_key}): {exc}",
                    file=sys.stderr,
                )
                detail.setdefault(day.date.isoformat(), {})[detail_key] = False
                record = _pending_record(day, extract_base_url, route, config=config)
                record["cancellation"] = cancellation
                _queue_pending(state, record)
    return sent, detail


def deliver_days(
    config,
    days,
    smtp_factory=None,
    extract_base_url=None,
    imap_factory=None,
    state=None,
    graph_sender=None,
) -> int:
    return _deliver_days(
        config, days, smtp_factory, extract_base_url, imap_factory, state, graph_sender
    )[0]

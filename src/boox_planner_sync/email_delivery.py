"""Email delivery of the per-day ICS invite + extract PDF.

Optional and off by default: nothing is sent unless both BPS_SMTP_HOST
and BPS_EMAIL_TO are configured. When on, each touched day is emailed
as a METHOD:REQUEST calendar invitation (same deterministic UID and
SEQUENCE as the uploaded .ics, so revisions update the same event)
with the flattened extract PDF attached and any glyph-gated OCR lines
(12-hour display, e.g. ``1:00 PM ...``) in the body.

Delivery is best-effort by design: it runs after the WebDAV upload has
succeeded, and a failure is logged to stderr and swallowed -- it must
never fail the poll or block the baseline/ETag from advancing (the
uploaded extracts/ICS remain the record; a missed email is not retried).

WARNING: extracts can contain personal/reflect pages. Deliver to a
personal mailbox only -- never a work mailbox.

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
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from typing import TYPE_CHECKING

from .ics import PROJECT_TAG, build_ics, event_summary, event_uid, tag_line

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
    email_from: str | None = None
    email_to: str | None = None  # one address, or comma-separated list
    extract_base_url: str | None = None
    email_folder: str | None = None  # test-folder routing, see module doc

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.email_to)

    @property
    def sender(self) -> str:
        # From falls back to the SMTP login, then to the recipient
        # (mailing yourself from yourself still beats no From at all).
        return self.email_from or self.username or (self.recipients[0] if self.recipients else "")

    @property
    def recipients(self) -> list[str]:
        if not self.email_to:
            return []
        raw = [a.strip() for a in self.email_to.split(",") if a.strip()]
        if not self.email_folder:
            return raw
        return [plus_address(a, self.email_folder) for a in raw]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SmtpConfig:
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            return env.get(name) or None

        starttls_raw = get("BPS_SMTP_STARTTLS")
        try:
            port = int(env.get("BPS_SMTP_PORT") or 587)
        except ValueError:
            raise ValueError("BPS_SMTP_PORT must be an integer") from None
        return cls(
            host=get("BPS_SMTP_HOST"),
            port=port,
            username=get("BPS_SMTP_USER"),
            password=get("BPS_SMTP_PASSWORD"),
            starttls=(True if starttls_raw is None else starttls_raw.strip().lower() not in _FALSE),
            email_from=get("BPS_EMAIL_FROM"),
            email_to=get("BPS_EMAIL_TO"),
            extract_base_url=get("BPS_EXTRACT_BASE_URL"),
            email_folder=get("BPS_EMAIL_FOLDER"),
        )


def extract_url_for(config: SmtpConfig, day: DayResult, base_url: str | None = None) -> str | None:
    """Link to the uploaded extract, mirroring the pipeline's layout
    (extracts/YYYY/MM/YYYY-MM-DD.pdf under the output path)."""
    base = base_url if base_url is not None else config.extract_base_url
    if not base:
        return None
    d = day.date
    return f"{base.rstrip('/')}/extracts/{d:%Y}/{d:%m}/{d.isoformat()}.pdf"


def build_message(
    config: SmtpConfig,
    day: DayResult,
    extract_pdf: bytes | None = None,
    extract_base_url: str | None = None,
) -> EmailMessage:
    """Build the invitation email for one touched day.

    Subject is the event summary; body carries the OCR lines and, when
    BPS_EXTRACT_BASE_URL is set, a link to the uploaded extract. The
    ICS is attached as text/calendar; method=REQUEST (with ORGANIZER /
    ATTENDEE) and the extract as application/pdf. If *extract_pdf* is
    not given it is read from ``day.extract_path`` when that exists.
    """
    d = day.date
    extract_name = Path(day.extract_path).name if day.extract_path else f"{d.isoformat()}.pdf"
    url = extract_url_for(config, day, extract_base_url)

    body_lines = [
        f"Planner pages for {d.isoformat()} ({', '.join(day.kinds)}).",
        "",
    ]
    if day.ocr_lines:
        body_lines += ["OCR:", *day.ocr_lines, ""]
    if url:
        body_lines += [f"Extract: {url}", ""]
    body_lines.append(f"Attached: {d.isoformat()}.ics (calendar invite) and {extract_name}.")
    from .provenance import as_provenance

    body_lines += ["", as_provenance(day.provenance or None, d).line(), tag_line(event_uid(d))]

    msg = EmailMessage()
    msg["From"] = config.sender
    msg["To"] = ", ".join(config.recipients)
    msg["Subject"] = f"{PROJECT_TAG} {event_summary(d)}"
    msg["X-Boox-Planner-Sync"] = "1"
    msg["X-Planner-UID"] = event_uid(d)
    if config.email_folder:
        msg["X-Planner-Folder"] = config.email_folder
    msg.set_content("\n".join(body_lines) + "\n")

    ics_text = build_ics(
        d,
        day.sequence,
        extract_name,
        day.kinds,
        extract_url=url,
        ocr_lines=day.ocr_lines,
        method="REQUEST",
        organizer=_bare_address(config.sender),
        attendees=[_bare_address(a) for a in config.recipients],
    )
    msg.add_attachment(
        ics_text.encode(),
        maintype="text",
        subtype="calendar",
        filename=f"{d.isoformat()}.ics",
        params={"method": "REQUEST"},
    )

    if extract_pdf is None and day.extract_path is not None:
        path = Path(day.extract_path)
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


def _default_smtp_factory(host: str, port: int) -> smtplib.SMTP:
    return smtplib.SMTP(host, port, timeout=30)


def send_message(
    config: SmtpConfig,
    msg: EmailMessage,
    smtp_factory: SmtpFactory | None = None,
) -> None:
    factory = smtp_factory or _default_smtp_factory
    with factory(config.host, config.port) as smtp:
        if config.starttls:
            smtp.starttls()
        if config.username:
            smtp.login(config.username, config.password or "")
        smtp.send_message(msg)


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
) -> bool:
    """Email one day. Returns False (sending nothing) when disabled.

    Raises on SMTP/build failure; callers that must not fail (the
    poller) should use deliver_days(), which logs and swallows.
    """
    if not config.enabled or day.skipped_erasure:
        return False
    msg = build_message(config, day, extract_base_url=extract_base_url)
    send_message(config, msg, smtp_factory=smtp_factory)
    _append_folder_copy(config, msg, imap_factory)
    return True


def deliver_days(
    config: SmtpConfig | None,
    days: list[DayResult],
    smtp_factory: SmtpFactory | None = None,
    extract_base_url: str | None = None,
    imap_factory=None,
) -> int:
    """Email every touched day, best-effort. Returns how many were sent.

    Never raises: a failure for one day is logged to stderr and the
    remaining days are still attempted. Disabled/unconfigured config
    is a silent no-op.
    """
    if config is None or not config.enabled:
        return 0
    sent = 0
    for day in days:
        try:
            if deliver_day(
                config,
                day,
                smtp_factory=smtp_factory,
                extract_base_url=extract_base_url,
                imap_factory=imap_factory,
            ):
                sent += 1
        except Exception as exc:  # email must never fail the poll
            print(
                f"email delivery failed for {day.date.isoformat()}: {exc}",
                file=sys.stderr,
            )
    return sent

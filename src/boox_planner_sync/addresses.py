"""Email-address recognition from OCR text (report-only).

Sean, 2026-12-24: a handwritten address may wrap over two lines
(local part on one line, ``@gmail.com`` alone on the next), and the
domain must never OCR as ``.cam``/``.chem`` -- the part after ``@``
is fuzzy-corrected against known domains/TLDs while the local part
is preserved exactly. Recognized addresses are reported in the
poll/email output only; nothing is ever sent to them.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

KNOWN_DOMAINS = (
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com",
    "hotmail.de", "yahoo.com", "yahoo.de", "icloud.com", "me.com",
    "gmx.de", "gmx.net", "web.de", "t-online.de", "freenet.de",
    "posteo.de", "proton.me", "protonmail.com", "vtg.com",
    "hyplus-group.com", "example.com",
)
KNOWN_TLDS = (
    "com", "de", "net", "org", "eu", "io", "info", "biz", "me",
    "co.uk", "at", "ch", "nl", "fr", "be", "pl",
)

_LOCAL = r"[A-Za-z0-9][A-Za-z0-9._%+\-]*"
_DOMAIN = r"[A-Za-z0-9][A-Za-z0-9.\-]*\.[A-Za-z]{2,}"
_ADDR_RE = re.compile(rf"({_LOCAL})\s*@\s*({_DOMAIN})")
_DOMAIN_ONLY_RE = re.compile(rf"^\s*@\s*({_DOMAIN})\s*$")
_LOCAL_ONLY_RE = re.compile(rf"^\s*({_LOCAL})\s*$")


def _clean_domain(raw: str) -> str:
    domain = raw.strip().lower().strip(".,;:)>]")
    domain = domain.replace(",", ".").replace(" ", "")
    domain = re.sub(r"\.+", ".", domain)
    # Common OCR digit/letter confusions inside the domain only.
    domain = domain.replace("0", "o").replace("1", "l")
    return domain


def correct_domain(raw: str) -> tuple[str, bool]:
    """(domain, corrected?) fuzzy-matched to known domains/TLDs.

    A close known domain wins outright (gmail.cam -> gmail.com);
    otherwise only the TLD is corrected when it is a near miss of a
    known one (.chem -> .com is *not* assumed for unknown domains
    unless the whole domain is close to a known one -- here the
    TLD edit distance is small, so it corrects). Unknown but
    plausible domains pass through unchanged.
    """
    domain = _clean_domain(raw)
    if domain in KNOWN_DOMAINS:
        return domain, domain != raw.strip().lower()
    best, score = None, 0.0
    for known in KNOWN_DOMAINS:
        s = SequenceMatcher(None, domain, known).ratio()
        if s > score:
            best, score = known, s
    if best is not None and score >= 0.78:
        return best, True
    if "." in domain:
        head, _, tld = domain.rpartition(".")
        if tld not in KNOWN_TLDS and head:
            best_tld, tld_score = None, 0.0
            for known in KNOWN_TLDS:
                s = SequenceMatcher(None, tld, known).ratio()
                if s > tld_score:
                    best_tld, tld_score = known, s
            # .cam/.chem/.corn style near misses of .com/.de etc.
            if best_tld is not None and tld_score >= 0.6 and len(tld) <= 4:
                return f"{head}.{best_tld}", True
    return domain, domain != raw.strip().lower()


def _record(local: str, raw_domain: str, raw: str, lines: list[int]) -> dict:
    domain, corrected = correct_domain(raw_domain)
    return {
        "address": f"{local}@{domain}",
        "raw": raw,
        "domain_corrected": corrected,
        "lines": lines,
        "report_only": True,
    }


def recognize_addresses(lines: list[str]) -> list[dict]:
    """Addresses in OCR *lines*, including two-line wrapped ones.

    A line containing only ``@domain`` joins with the line above
    (its last token is the local part). Report-only records.
    """
    found: list[dict] = []
    seen: set[str] = set()

    def add(rec: dict) -> None:
        if rec["address"] not in seen:
            seen.add(rec["address"])
            found.append(rec)

    for i, line in enumerate(lines):
        text = str(line or "")
        for m in _ADDR_RE.finditer(text):
            add(_record(m.group(1), m.group(2), m.group(0), [i]))
        only = _DOMAIN_ONLY_RE.match(text)
        if only and i > 0:
            above = str(lines[i - 1] or "").strip()
            # Last whitespace token above, stripped of list markers.
            token = above.split()[-1].strip("-*•0123456789.)") if above.split() else ""
            local_match = _LOCAL_ONLY_RE.match(token)
            if local_match and "@" not in above:
                add(_record(local_match.group(1), only.group(1),
                            f"{token} @{only.group(1)}", [i - 1, i]))
    return found

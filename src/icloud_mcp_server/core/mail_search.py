"""Validated search inputs and conservative sender-controlled thread identifiers."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email import policy
from email.header import decode_header
from email.parser import BytesHeaderParser
from typing import Any

from .mail_models import MailMessage, mail_error


@dataclass
class SearchFilters:
    values: dict[str, str]
    since: date | None = None
    before: date | None = None
    unread_only: bool = False
    flagged_only: bool = False
    has_attachments: bool | None = None


def validate_filters(values: dict[str, Any]) -> SearchFilters:
    if values.keys() - {
        "from",
        "to",
        "subject",
        "text",
        "since",
        "before",
        "unread_only",
        "flagged_only",
        "has_attachments",
    }:
        raise mail_error("INVALID_INPUT")
    terms = {}
    for key in ("from", "to", "subject", "text"):
        value = values.get(key)
        if value is not None:
            if (
                not isinstance(value, str)
                or not 1 <= len(value) <= 200
                or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value)
            ):
                raise mail_error("INVALID_INPUT")
            terms[key] = value
    dates = {}
    for key in ("since", "before"):
        value = values.get(key)
        if value is not None:
            if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise mail_error("INVALID_INPUT")
            try:
                dates[key] = date.fromisoformat(value)
            except ValueError:
                raise mail_error("INVALID_INPUT") from None
    today = datetime.now(UTC).date()
    if "text" in terms:
        dates.setdefault("since", today - timedelta(days=90))
        end = dates.get("before", today + timedelta(days=1))
        if not 0 < (end - dates["since"]).days <= 366:
            raise mail_error("INVALID_INPUT")
    if "since" in dates and "before" in dates and dates["since"] >= dates["before"]:
        raise mail_error("INVALID_INPUT")
    for key in ("unread_only", "flagged_only", "has_attachments"):
        if values.get(key) is not None and not isinstance(values[key], bool):
            raise mail_error("INVALID_INPUT")
    return SearchFilters(
        terms,
        dates.get("since"),
        dates.get("before"),
        values.get("unread_only", False),
        values.get("flagged_only", False),
        values.get("has_attachments"),
    )


def base_subject(value: str | bytes) -> str:
    """Decode RFC 2047 and remove repeated reply/forward/list prefixes for SEARCH."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    pieces = []
    for part, charset in decode_header(value):
        if isinstance(part, bytes):
            try:
                part = part.decode(charset or "ascii", errors="replace")
            except LookupError:
                part = part.decode("utf-8", errors="replace")
        pieces.append(part)
    subject = "".join(pieces)
    subject = "".join(c for c in subject if unicodedata.category(c) not in {"Cc", "Cf", "Cs"})
    # Recognize full-width Latin prefixes without normalizing the actual subject:
    # the resulting literal must still match the server's original subject text.
    prefix = re.compile(
        r"^(?:[rｒＲ][eｅＥ]\s*[:：]|[fｆＦ][wｗＷ](?:[dｄＤ])?\s*[:：]|"
        r"\[[^\]]*\]|［[^］]*］)\s*", re.IGNORECASE
    )
    subject = subject.strip()
    while match := prefix.match(subject):
        subject = subject[match.end():].lstrip()
    return subject[:200]


def thread_ids(raw: bytes, *, limit: int = 20) -> list[str]:
    """Only complete whitespace-delimited <tokens>; never search malformed substrings.

    Parse the bounded 64 KiB header. Callers may request one overflow sentinel.
    """
    parsed = BytesHeaderParser(policy=policy.compat32).parsebytes(raw)
    result = []
    for key in ("Message-ID", "In-Reply-To", "References"):
        for header in parsed.get_all(key, []):
            for token in str(header).split():
                if 3 <= len(token) <= 255 and token.startswith("<") and token.endswith(">"):
                    # Exclude delimiter characters explicitly, including nested brackets.
                    if any(not 33 <= ord(c) <= 126 or c in '<>"()\\' for c in token[1:-1]):
                        continue
                    if token not in result:
                        result.append(token)
                        if len(result) == limit:
                            return result
    return result


def oldest(msg: MailMessage) -> datetime:
    value = msg.received or datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)

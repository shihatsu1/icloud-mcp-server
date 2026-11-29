"""Bounded, faithful plain-text drafts. No transport or credentials."""

from __future__ import annotations

import re
import secrets
import unicodedata
from datetime import UTC, datetime
from email import encoders, policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, make_msgid
from typing import Any

from .mail_models import address_key, mail_error

RAW_DRAFT_CAP = 256 * 1024
FIELDS = ("from_address", "to", "cc", "bcc", "subject", "body_text")
ALLOWED_HEADERS = frozenset(
    {
        "from",
        "to",
        "cc",
        "bcc",
        "subject",
        "date",
        "message-id",
        "in-reply-to",
        "references",
        "mime-version",
        "content-type",
        "content-transfer-encoding",
    }
)
WARNING_TEXT = {
    "NEVER_MAILED": "You have never mailed this address.",
    "SENT_CHECK_INCOMPLETE": "Could not complete the Sent check.",
    "UNUSUAL_DOMAIN": "This address uses an unusual domain.",
    "OLD_DRAFT_STAYS": "The old draft stays in Drafts because safe moves are unsupported.",
}


def warning(code: str, address: str | None = None) -> dict[str, str]:
    result = {"code": code, "text": WARNING_TEXT[code]}
    if address is not None:
        result["address"] = address
    return result


def address(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 320 or not value.isascii():
        raise mail_error("INVALID_ADDRESS")
    # Deliberately exclude quoted local parts, comments, literals and display names.
    if not re.fullmatch(
        r"[A-Za-z0-9!#$%&*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&*+/=?^_`{|}~-]+)*@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?",
        value,
    ):
        raise mail_error("INVALID_ADDRESS")
    labels = value.rsplit("@", 1)[1].split(".")
    if len(labels) < 2 or any(
        not l or len(l) > 63 or l.startswith("-") or l.endswith("-") for l in labels
    ):
        raise mail_error("INVALID_ADDRESS")
    return value


def clean(value: Any, cap: int, *, single: bool = False) -> str:
    if not isinstance(value, str):
        raise mail_error("INVALID_INPUT")
    if len(value) > cap:
        raise mail_error("TOO_LARGE")
    if single and any(unicodedata.category(c) == "Cc" for c in value):
        raise mail_error("INVALID_INPUT")
    return "".join(c for c in value if unicodedata.category(c) not in {"Cc", "Cf"} or c in "\n\t")


def validate(fields: dict[str, Any], own: tuple[str, ...]) -> dict[str, Any]:
    if set(fields) - set(FIELDS) - {"in_reply_to", "references"}:
        raise mail_error("INVALID_INPUT")
    supplied_sender = fields.get("from_address")
    sender = address((own[0] if own else "") if supplied_sender is None else supplied_sender)
    if address_key(sender) not in {address_key(a) for a in own}:
        raise mail_error("FROM_NOT_ALLOWED")
    result: dict[str, Any] = {"from_address": sender}
    recipients: list[str] = []
    for key in ("to", "cc", "bcc"):
        values = fields.get(key, [])
        if not isinstance(values, list) or (key == "to" and not values):
            raise mail_error("INVALID_ADDRESS")
        if len(values) > 10:
            raise mail_error("TOO_MANY_RECIPIENTS")
        result[key] = [address(v) for v in values]
        recipients.extend(result[key])
    if len(recipients) > 10:
        raise mail_error("TOO_MANY_RECIPIENTS")
    if len({a.casefold() for a in recipients}) != len(recipients):
        raise mail_error("INVALID_ADDRESS")
    result["subject"] = clean(fields.get("subject", ""), 500, single=True)
    result["body_text"] = clean(fields.get("body_text"), 20000)
    for key in ("in_reply_to", "references"):
        if fields.get(key):
            result[key] = clean(fields[key], 10000, single=True)
    return result


def compose(fields: dict[str, Any]) -> tuple[bytes, str]:
    msg = EmailMessage(policy=policy.SMTP)
    for key, header in (
        ("from_address", "From"),
        ("to", "To"),
        ("cc", "Cc"),
        ("bcc", "Bcc"),
        ("subject", "Subject"),
        ("in_reply_to", "In-Reply-To"),
        ("references", "References"),
    ):
        value = fields.get(key)
        if value is not None and value != []:
            msg[header] = ", ".join(value) if isinstance(value, list) else value
    msg["Date"] = format_datetime(datetime.now(UTC))
    mid = make_msgid(
        idstring=secrets.token_hex(16), domain=fields["from_address"].rsplit("@", 1)[1]
    )
    msg["Message-ID"] = mid
    msg["MIME-Version"] = "1.0"
    msg["Content-Type"] = 'text/plain; charset="utf-8"'
    msg.set_payload(fields["body_text"].encode("utf-8"))
    encoders.encode_base64(msg)
    return msg.as_bytes(), mid


def parse_draft(raw: bytes) -> tuple[dict[str, Any], list[str]]:
    if len(raw) > RAW_DRAFT_CAP:
        raise mail_error("TOO_LARGE")
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    if (
        msg.defects
        or msg.is_multipart()
        or msg.get_content_type() != "text/plain"
        or msg.get_filename()
        or msg.get_content_disposition() == "attachment"
        or any(k.lower() in {"reply-to", "sender"} or k.lower().startswith("resent-") for k in msg)
    ):
        raise mail_error("UNSUPPORTED_DRAFT")
    if str(msg.get("Content-Transfer-Encoding", "7bit")).lower() not in {
        "7bit",
        "8bit",
        "binary",
        "base64",
        "quoted-printable",
    }:
        raise mail_error("UNSUPPORTED_DRAFT")
    if any(len(msg.get_all(k, [])) > 1 for k in ALLOWED_HEADERS):
        raise mail_error("UNSUPPORTED_DRAFT")
    result: dict[str, Any] = {}
    for key, header in (("from_address", "From"), ("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")):
        pairs = getaddresses([str(v) for v in msg.get_all(header, [])])
        if any(name for name, _ in pairs) or (key == "from_address" and len(pairs) != 1):
            raise mail_error("UNSUPPORTED_DRAFT")
        result[key] = pairs[0][1] if key == "from_address" else [a for _, a in pairs]
    try:
        result["body_text"] = msg.get_content(errors="strict")
    except (LookupError, UnicodeError, ValueError):
        raise mail_error("UNSUPPORTED_DRAFT") from None
    if msg.defects:
        raise mail_error("UNSUPPORTED_DRAFT")
    result["subject"] = str(msg.get("Subject", ""))
    for key, header in (("in_reply_to", "In-Reply-To"), ("references", "References")):
        if msg.get(header):
            result[key] = str(msg[header])
    return result, sorted({k for k in msg if k.lower() not in ALLOWED_HEADERS})

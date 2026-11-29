"""Faithful send-only MIME parsing and allowlisted message rebuilding."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import replace
from email import encoders, policy
from email.headerregistry import Address
from email.message import Message
from email.parser import BytesParser
from typing import Any
from uuid import uuid4

from .mail_compose import ALLOWED_HEADERS, compose, parse_draft, validate
from .mail_models import MailPart, mail_error
from .mail_parse import clean, decoded, raw_parts, risks

SEND_RAW_CAP = 15 * 1024 * 1024
FORWARD_CAP = 10 * 1024 * 1024


def attachment_name(name: str) -> str:
    return (
        clean(name.replace("\\", "/").rsplit("/", 1)[-1], 200)
        .replace("\n", "")
        .replace("\r", "")
        .replace("\t", "")
        or "attachment"
    )


def checked_attachment_name(part: MailPart, data: bytes | None = None) -> str:
    """Check both source and final names; callers must preserve the returned name."""
    name = attachment_name(part.name)
    if risks(part, data) or risks(replace(part, name=name), data):
        raise mail_error("UNSUPPORTED_ATTACHMENT")
    return name


def attachment_descriptors(attachments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": a["name"],
            "type": a["type"],
            "size_bytes": len(a["content"]),
            "sha256": hashlib.sha256(a["content"]).hexdigest(),
        }
        for a in attachments
    ]


def compose_outgoing(
    fields: dict[str, Any], attachments: list[dict[str, Any]], *, sending: bool = False,
    from_name: str | None = None
) -> tuple[bytes, str]:
    raw, mid = compose(fields)
    if not attachments and not sending:
        return raw, mid
    msg = BytesParser(policy=policy.SMTP).parsebytes(raw)
    if sending:
        sender = fields["from_address"]
        if from_name is not None:
            msg.replace_header("From", Address(display_name=from_name, addr_spec=sender))
        mid = f"<{str(uuid4()).upper()}@{sender.rsplit('@', 1)[1]}>"
        msg.replace_header("Message-ID", mid)
        if "Bcc" in msg:
            del msg["Bcc"]
        # Draft storage keeps its proven base64 format. Only sealed SMTP text
        # uses readable 7bit or wrapped quoted-printable; never negotiate 8BITMIME.
        body = fields["body_text"].replace("\r\n", "\n").encode("utf-8")
        del msg["Content-Transfer-Encoding"]
        msg.set_payload(body)
        if body.isascii() and all(len(line) <= 998 for line in body.split(b"\n")):
            msg.set_param("charset", "us-ascii")
            msg["Content-Transfer-Encoding"] = "7bit"
        else:
            encoders.encode_quopri(msg)
    for a in attachments:
        kind = a["type"]
        if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", kind):
            raise mail_error("UNSUPPORTED_ATTACHMENT")
        part = MailPart("", kind, name=a["name"])
        if checked_attachment_name(part, a["content"]) != a["name"]:
            raise mail_error("UNSUPPORTED_ATTACHMENT")
        main, sub = kind.split("/", 1)
        msg.add_attachment(
            a["content"], maintype=main, subtype=sub, filename=a["name"]
        )
    result = msg.as_bytes()
    if len(result) > SEND_RAW_CAP:
        raise mail_error("TOO_LARGE")
    return result, mid


def decode_attachment(part: MailPart, *, error_code: str = "UNSUPPORTED_ATTACHMENT") -> bytes:
    """Decode supported transfer encodings without silently accepting malformed bytes."""
    if part.encoding not in {"base64", "quoted-printable", "7bit", "8bit", "binary"}:
        raise mail_error(error_code)
    wire = part.content or b""
    if len(wire) > 14 * 1024 * 1024:
        raise mail_error("TOO_LARGE")
    if part.encoding == "base64":
        try:
            base64.b64decode(re.sub(rb"[ \t\r\n]", b"", wire), validate=True)
        except (ValueError, binascii.Error):
            raise mail_error(error_code) from None
    if part.encoding == "quoted-printable" and re.search(rb"=(?![0-9A-Fa-f]{2}|\r?\n)", wire):
        raise mail_error(error_code)
    if part.encoding == "7bit" and not wire.isascii():
        raise mail_error(error_code)
    return decoded(part, FORWARD_CAP)


def parse_send_draft(
    raw: bytes, own: tuple[str, ...]
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], str]:
    if len(raw) > SEND_RAW_CAP:
        raise mail_error("TOO_LARGE")
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    if any(getattr(value, "defects", ()) for value in msg.values()):
        raise mail_error("UNSUPPORTED_DRAFT")
    if any(k.lower() in {"reply-to", "sender"} or k.lower().startswith("resent-") for k in msg):
        raise mail_error("UNSUPPORTED_DRAFT")
    if msg.get_filename() or msg.get_content_disposition() is not None:
        raise mail_error("UNSUPPORTED_DRAFT")
    if msg.defects or any(len(msg.get_all(k, [])) > 1 for k in ALLOWED_HEADERS):
        raise mail_error("UNSUPPORTED_DRAFT")
    mid = str(msg.get("Message-ID", ""))
    if not re.fullmatch(r"<[^<>\s@]+@[^<>\s@]+>", mid) or len(mid) > 1000:
        raise mail_error("UNSUPPORTED_DRAFT")
    attachments: list[dict[str, Any]] = []
    if msg.is_multipart():
        payload = msg.get_payload()
        if (
            msg.get_content_type() != "multipart/mixed"
            or not isinstance(payload, list)
            or not 2 <= len(payload) <= 100
        ):
            raise mail_error("UNSUPPORTED_DRAFT")
        parts = [p for p in payload if isinstance(p, Message)]
        if len(parts) != len(payload):
            raise mail_error("UNSUPPORTED_DRAFT")
        first = parts[0]
        if first.is_multipart() or any(
            k.lower() not in {"content-type", "content-transfer-encoding", "mime-version"}
            for k in first
        ):
            raise mail_error("UNSUPPORTED_DRAFT")
        # Preserve outer fields while parse_draft checks the only supported body part.
        body_msg = BytesParser(policy=policy.default).parsebytes(first.as_bytes())
        for k, v in msg.items():
            if k.lower() not in {"content-type", "content-transfer-encoding", "mime-version"}:
                body_msg[k] = str(v)
        fields, _ = parse_draft(body_msg.as_bytes())
        for node in parts[1:]:
            if (
                node.is_multipart()
                or node.defects
                or node.get_content_disposition() != "attachment"
            ):
                raise mail_error("UNSUPPORTED_DRAFT")
            if any(
                k.lower()
                not in {
                    "content-type",
                    "content-disposition",
                    "content-transfer-encoding",
                    "mime-version",
                }
                for k in node
            ):
                raise mail_error("UNSUPPORTED_DRAFT")
            if any(
                len(node.get_all(k, [])) > 1
                for k in (
                    "content-type",
                    "content-disposition",
                    "content-transfer-encoding",
                    "mime-version",
                )
            ):
                raise mail_error("UNSUPPORTED_DRAFT")
            if any(getattr(v, "defects", ()) for v in node.values()):
                raise mail_error("UNSUPPORTED_DRAFT")
            _, parsed = raw_parts(node.as_bytes())
            if len(parsed) != 1:
                raise mail_error("UNSUPPORTED_DRAFT")
            part = parsed[0]
            data = decode_attachment(part, error_code="UNSUPPORTED_DRAFT")
            name = checked_attachment_name(part, data)
            attachments.append(
                {"name": name, "type": part.content_type, "content": data}
            )
        if sum(len(a["content"]) for a in attachments) > FORWARD_CAP:
            raise mail_error("TOO_LARGE")
    else:
        # parse_draft's ordinary edit limit must not prevent bounded send parsing.
        if len(raw) > 256 * 1024:
            raise mail_error("TOO_LARGE")
        fields, _ = parse_draft(raw)
    fields["body_text"] = fields["body_text"].replace("\r\n", "\n")
    checked = validate(fields, own)
    if checked != fields:
        raise mail_error("UNSUPPORTED_DRAFT")
    for key in ("in_reply_to", "references"):
        if fields.get(key) and not re.fullmatch(r"<[^<>\s]+>(?:\s+<[^<>\s]+>)*", fields[key]):
            raise mail_error("UNSUPPORTED_DRAFT")
    ignored = sorted({k for k in msg if k.lower() not in ALLOWED_HEADERS})
    return checked, attachments, ignored, mid

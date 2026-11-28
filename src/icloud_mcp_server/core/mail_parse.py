"""Bounded stdlib MIME decoding and sanitization shared by both mail backends."""

from __future__ import annotations

import base64
import binascii
import quopri
import unicodedata
from difflib import SequenceMatcher
from email import policy
from email.header import decode_header
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import PurePosixPath
from typing import Any

from .mail_html import html_to_text
from .mail_models import ATTACHMENT_CAP, BODY_CAP, ENCODED_ATTACHMENT_CAP, MailPart, mail_error

SAFE_EXTENSIONS = {"txt", "csv", "md", "json", "ics"}


def clean(value: str, cap: int = 20000) -> str:
    return "".join(
        ch for ch in value if ch in "\n\t" or unicodedata.category(ch) not in {"Cc", "Cf"}
    )[:cap]


def decode_bytes(data: bytes, charset: str | None) -> str:
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except (LookupError, UnicodeError):
        return data.decode("utf-8", errors="replace")


def header(value: object, cap: int = 500) -> str:
    text = str(value or "")
    try:
        text = "".join(
            decode_bytes(bit, charset) if isinstance(bit, bytes) else bit
            for bit, charset in decode_header(text)
        )
    except (ValueError, LookupError, UnicodeError):
        pass
    return clean(text, cap).replace("\n", "").replace("\r", "")


HEADER_CAP = 65536


def headers_truncated(raw: bytes) -> bool:
    return len(raw) >= HEADER_CAP or not (b"\r\n\r\n" in raw or b"\n\n" in raw)


def headers(raw: bytes, envelope: Any = None) -> dict[str, Any]:
    msg = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    result: dict[str, Any] = {}
    incomplete = headers_truncated(raw)

    def etext(value: Any) -> str:
        return (
            value.decode("utf-8", errors="replace")
            if isinstance(value, bytes)
            else str(value or "")
        )

    for key in ("from", "reply-to", "to", "cc", "bcc"):
        try:
            addresses = getaddresses([str(v) for v in msg.get_all(key, [])])
        except (ValueError, IndexError):
            addresses = []
        if key not in msg and envelope is not None:
            field = "from_" if key == "from" else key.replace("-", "_")
            addresses = [
                (
                    etext(getattr(a, "name", "")),
                    etext(getattr(a, "mailbox", "")) + "@" + etext(getattr(a, "host", "")),
                )
                for a in (getattr(envelope, field, None) or [])
            ]
        items = [
            {"name": header(name, 200), "address": header(address, 320)}
            for name, address in addresses[:50]
        ]
        name = key.replace("-", "_")
        result[name] = (
            (items[0] if items else {"name": "", "address": ""}) if key == "from" else items
        )
        result[name + "_truncated"] = incomplete or len(addresses) > (1 if key == "from" else 50)
    for key, target, cap in [
        ("Subject", "subject", 500),
        ("Date", "date_header", 500),
        ("Message-ID", "message_id", 1000),
        ("In-Reply-To", "in_reply_to", 1000),
        ("References", "references", 4000),
    ]:
        value = msg.get(key)
        if key not in msg and envelope is not None:
            field = {"Date": "date", "Message-ID": "message_id", "In-Reply-To": "in_reply_to"}.get(
                key, target
            )
            value = etext(getattr(envelope, field, ""))
        result[target] = header(value, cap)
    return result


def raw_headers(raw: bytes) -> bytes:
    prefix = raw[:HEADER_CAP]
    ends = [i + len(sep) for sep in (b"\r\n\r\n", b"\n\n") if (i := prefix.find(sep)) >= 0]
    return prefix[: min(ends)] if ends else prefix


def raw_parts(raw: bytes) -> tuple[bytes, list[MailPart]]:
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except (RecursionError, ValueError):
        raise mail_error("TOO_LARGE") from None
    parts: list[MailPart] = []
    stack = [(msg, "", 0, False)]
    count = 0
    while stack:
        node, number, depth, embedded = stack.pop()
        count += 1
        if depth > 10 or count > 100:
            raise mail_error("TOO_LARGE")
        if node.is_multipart():
            is_embedded = bool(
                node.get_content_type() == "message/rfc822"
                or node.get_filename()
                or node.get_content_disposition() == "attachment"
            )
            if is_embedded and not embedded:
                parts.append(
                    MailPart(
                        number or "1",
                        node.get_content_type(),
                        name=str(node.get_filename() or ""),
                        disposition="attachment",
                    )
                )
            payload = node.get_payload()
            if isinstance(payload, list):
                stack.extend(
                    (
                        child,
                        f"{number}.{i}" if number else str(i),
                        depth + 1,
                        embedded or is_embedded,
                    )
                    for i, child in reversed(list(enumerate(payload, 1)))
                )
            continue
        if embedded:
            continue
        payload = getattr(node, "_payload", "")
        encoded = payload.encode("ascii", "surrogateescape") if isinstance(payload, str) else b""
        parts.append(
            MailPart(
                number or "1",
                node.get_content_type(),
                node.get_content_charset(),
                str(node.get("Content-Transfer-Encoding", "7bit")).lower(),
                str(node.get_filename() or ""),
                node.get_content_disposition() or "",
                len(encoded),
                encoded,
            )
        )
    return raw_headers(raw), parts


def decoded(part: MailPart, cap: int) -> bytes:
    data = part.content or b""
    try:
        if part.encoding == "base64":
            if part.truncated:
                data = b"".join(data.split())
                data = data[: len(data) // 4 * 4]
            data = base64.b64decode(data, validate=False)
        elif part.encoding == "quoted-printable":
            data = quopri.decodestring(data)
    except (ValueError, binascii.Error):
        raise mail_error("ATTACHMENT_UNREADABLE") from None
    if len(data) > cap:
        raise mail_error("TOO_LARGE")
    return data


def risks(part: MailPart, data: bytes | None = None) -> list[str]:
    name, kind = part.name.lower(), part.content_type.lower()
    ext = PurePosixPath(name).suffix.lstrip(".")
    flags: set[str] = set()
    groups = {
        "executable": {"exe", "com", "dll", "msi", "dmg", "app", "bin", "scr"},
        "script": {"js", "vbs", "ps1", "sh", "bat", "cmd", "py", "jar"},
        "html": {"html", "htm", "svg", "xhtml"},
        "archive": {"zip", "rar", "7z", "gz", "tar", "bz2"},
        "macro_document": {"docm", "xlsm", "pptm", "dotm", "xlam", "doc", "xls"},
    }
    for flag, extensions in groups.items():
        if ext in extensions:
            flags.add(flag)
    for needle, flag in [
        ("html", "html"),
        ("svg", "html"),
        ("javascript", "script"),
        ("executable", "executable"),
        ("msdownload", "executable"),
        ("zip", "archive"),
        ("compressed", "archive"),
        ("macroenabled", "macro_document"),
    ]:
        if needle in kind:
            flags.add(flag)
    if len(PurePosixPath(name).suffixes) > 1:
        flags.add("double_extension")
    expected = {
        "txt": {"text/plain"},
        "md": {"text/plain", "text/markdown"},
        "csv": {"text/csv", "text/plain"},
        "json": {"application/json", "text/plain"},
        "ics": {"text/calendar", "text/plain"},
    }
    if ext in expected and kind not in expected[ext]:
        flags.add("type_mismatch")
    if data is not None:
        stripped = data.lstrip().lower()
        magic = None
        for signature, flag in [
            (b"MZ", "executable"),
            (b"\x7fELF", "executable"),
            (b"\xcf\xfa\xed\xfe", "executable"),
            (b"PK\x03\x04", "archive"),
            (b"\x1f\x8b", "archive"),
            (b"Rar!", "archive"),
            (b"7z\xbc\xaf", "archive"),
            (b"\xd0\xcf\x11\xe0", "macro_document"),
        ]:
            if data.startswith(signature):
                magic = flag
        if stripped.startswith((b"<!doctype html", b"<html", b"<svg", b"<script")):
            magic = "html"
        if stripped.startswith(b"#!"):
            magic = "script"
        if magic:
            flags.update({magic, "type_mismatch"})
        if data.startswith(b"%PDF-") and kind != "application/pdf":
            flags.add("type_mismatch")
    return sorted(flags)


def attachment_info(part: MailPart) -> dict[str, Any]:
    risk = risks(part)
    return {
        "attachment_id": part.part_id,
        "size_bytes": part.size,
        "risk": risk,
        "text_available": not risk
        and PurePosixPath(part.name.lower()).suffix.lstrip(".") in SAFE_EXTENSIONS,
        "untrusted": {"name": header(part.name, 200), "type": clean(part.content_type, 200)},
    }


def parse_parts(raw_headers: bytes, parts: list[MailPart], envelope: Any = None) -> dict[str, Any]:
    plain: list[str] = []
    html: list[str] = []
    links: list[dict[str, str]] = []
    hidden = False
    hidden_check_incomplete = False
    used = 0
    for part in sorted(parts, key=lambda p: p.content_type != "text/plain"):
        if part.attachment or part.content is None:
            continue
        remaining = BODY_CAP - used
        if len(part.content) > remaining:
            part.content = part.content[:remaining]
            part.truncated = True
        used += len(part.content)
        text = clean(decode_bytes(decoded(part, BODY_CAP), part.charset), BODY_CAP)
        if part.content_type == "text/plain":
            plain.append(text)
        elif part.content_type == "text/html":
            visible = html_to_text(text)
            html.append(visible.text)
            links.extend(visible.links)
            hidden |= visible.hidden_content_removed
            hidden_check_incomplete |= visible.hidden_check_incomplete
    ptext, htext = "\n".join(plain).strip(), "\n".join(html).strip()
    body = ptext if plain else htext
    # Bound comparison cost independently of sender-controlled body size.
    differs = bool(
        plain
        and html
        and SequenceMatcher(
            None, " ".join(ptext.split())[:20000], " ".join(htext.split())[:20000], autojunk=True
        ).ratio()
        < 0.6
    )
    untrusted = headers(raw_headers, envelope)
    untrusted.update(
        body=clean(body),
        links=[
            {"text": clean(link["text"], 500), "url": clean(link["url"], 1000)}
            for link in links[:50]
        ],
    )
    return {
        "untrusted": untrusted,
        "attachments": [attachment_info(p) for p in parts if p.attachment],
        "hidden_content_removed": hidden,
        "hidden_check_incomplete": hidden_check_incomplete,
        "headers_truncated": headers_truncated(raw_headers),
        "body_truncated": len(body) > 20000 or any(p.truncated for p in parts if not p.attachment),
        "parts_differ": differs,
    }


def parse_message(raw: bytes) -> dict[str, Any]:
    return parse_parts(*raw_parts(raw))


def validate_attachment(part: MailPart) -> None:
    if not attachment_info(part)["text_available"]:
        raise mail_error("UNSUPPORTED_ATTACHMENT")
    if part.size > ENCODED_ATTACHMENT_CAP:
        raise mail_error("TOO_LARGE")


def part_text(part: MailPart) -> dict[str, Any]:
    validate_attachment(part)
    data = decoded(part, ATTACHMENT_CAP)
    if risks(part, data) or b"\x00" in data:
        raise mail_error("UNSUPPORTED_ATTACHMENT")
    text = decode_bytes(data, part.charset)
    if "\ufffd" in text or any(unicodedata.category(c) == "Cc" and c not in "\r\n\t" for c in text):
        raise mail_error("UNSUPPORTED_ATTACHMENT")
    return {
        "attachment_id": part.part_id,
        "size_bytes": len(data),
        "truncated": len(text) > 20000,
        "untrusted": {"name": header(part.name, 200), "text": clean(text)},
    }


def attachment_text(raw: bytes, attachment_id: str) -> dict[str, Any]:
    for part in raw_parts(raw)[1]:
        if part.part_id == attachment_id and part.attachment:
            return part_text(part)
    raise mail_error("NOT_FOUND")

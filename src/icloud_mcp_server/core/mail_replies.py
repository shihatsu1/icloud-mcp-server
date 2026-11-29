"""Explicit reply/forward drafts. Sender-controlled fields never select an action."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from email import policy
from email.parser import BytesParser
from typing import Any

from .errors import CalendarError
from .mail_audit import audited
from .mail_compose import address, clean, validate
from .mail_drafts import MailDrafts
from .mail_models import MailMessage, address_key, mail_error
from .mail_outgoing import checked_attachment_name, decode_attachment
from .mail_parse import headers_truncated, parse_parts

RAW_FORWARD_CAP = 15 * 1024 * 1024
FORWARD_ATTACHMENT_CAP = 10 * 1024 * 1024
ENCODED_FORWARD_CAP = 14 * 1024 * 1024
WARNING_TEXT = {
    "FROM_MESSAGE_HEADER": "This address appears in sender-controlled message headers.",
    "FROM_MESSAGE_BODY": "This address appears in sender-controlled message text.",
    "REPLY_TO_DIFFERS": "The message asks for replies at a different address from its sender.",
    "REPLY_MAY_REVEAL_ADDRESS": "The chosen From address was not on the original message.",
    "FORWARDING": "The message content goes to the recipients above.",
    "HIDDEN_CONTENT_REMOVED": "Hidden content was removed from the original's visible text.",
    "HIDDEN_CHECK_INCOMPLETE": "Some hiding styles could not be checked; retained text may include hidden content.",
    "PARTS_DIFFER": "The original's plain and HTML bodies differ substantially.",
    "ORIGINS_UNKNOWN": "The original message could not be checked for recipient origins.",
}


def origin_warning(code: str, recipient: str | None = None) -> dict[str, str]:
    result = {"code": code, "text": WARNING_TEXT[code]}
    if recipient is not None:
        result["address"] = recipient
    return result


def strict_header_addresses(raw: bytes) -> dict[str, list[str]]:
    """Validate before any display sanitization can turn a hostile address into a valid one."""
    if headers_truncated(raw):
        raise mail_error("TOO_LARGE")
    msg = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    if msg.defects:
        raise mail_error("INVALID_ADDRESS")
    result: dict[str, list[str]] = {}
    for key in ("from", "reply-to", "to", "cc", "bcc"):
        values = msg.get_all(key, [])
        if key in {"from", "reply-to"} and len(values) > 1:
            raise mail_error("INVALID_ADDRESS")
        parsed = []
        for value in values:
            if getattr(value, "defects", ()):
                raise mail_error("INVALID_ADDRESS")
            try:
                entries = value.addresses
            except (AttributeError, ValueError):
                raise mail_error("INVALID_ADDRESS") from None
            for item in entries:
                parsed.append(address(item.addr_spec))
        if len(parsed) > 50 or (key == "from" and len(parsed) != 1):
            raise mail_error("INVALID_ADDRESS")
        result[key.replace("-", "_")] = parsed
    return result


def _message_ids(raw: bytes, header: str) -> list[str]:
    msg = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    values = [v for k, v in msg.raw_items() if k.lower() == header.lower()]
    if len(values) > 1:
        raise mail_error("INVALID_INPUT")
    text = re.sub(r"\r?\n[ \t]+", " ", values[0]) if values else ""
    if (
        len(text) > 4000
        or not text.isascii()
        or any(unicodedata.category(c) in {"Cc", "Cf"} for c in text)
    ):
        raise mail_error("INVALID_INPUT")
    tokens = re.findall(r"<[^<>\s]+@[^<>\s]+>", text)
    if len(tokens) > 20 or re.sub(r"<[^<>\s]+@[^<>\s]+>", "", text).strip():
        raise mail_error("INVALID_INPUT")
    return tokens


def origin_warnings(fields: dict[str, Any], original: MailMessage) -> list[dict[str, str]]:
    """Hints only: every actual outgoing recipient still comes from an explicit preview."""
    try:
        claims = strict_header_addresses(original.headers)
    except CalendarError:
        return [origin_warning("ORIGINS_UNKNOWN")]
    headers = {address_key(a) for values in claims.values() for a in values}
    visible = parse_parts(original.headers, original.parts, original.envelope)
    body = visible["untrusted"]["body"].casefold()
    found = []
    if address_key(fields.get("from_address", "")) not in {
        address_key(a) for a in claims["to"] + claims["cc"]
    }:
        found.append(origin_warning("REPLY_MAY_REVEAL_ADDRESS"))
    for key in ("to", "cc", "bcc"):
        for recipient in fields.get(key, []):
            if address_key(recipient) in headers:
                found.append(origin_warning("FROM_MESSAGE_HEADER", recipient))
            if re.search(
                r"(?<![\w.!#$%&*+/=?^`{|}~-])" + re.escape(recipient.casefold()) + r"(?![\w.-])",
                body,
            ):
                found.append(origin_warning("FROM_MESSAGE_BODY", recipient))
    if claims["reply_to"] and {address_key(a) for a in claims["reply_to"]} != {
        address_key(a) for a in claims["from"]
    }:
        found.append(origin_warning("REPLY_TO_DIFFERS"))
    return found


def _body_warnings(parsed: dict[str, Any]) -> list[dict[str, str]]:
    return [
        origin_warning(code)
        for field, code in (
            ("hidden_content_removed", "HIDDEN_CONTENT_REMOVED"),
            ("hidden_check_incomplete", "HIDDEN_CHECK_INCOMPLETE"),
            ("parts_differ", "PARTS_DIFFER"),
        )
        if parsed[field]
    ]


def _needs_input(code: str, question: str, choices: dict[str, Any]) -> dict[str, Any]:
    return {
        "needs_input": code,
        "question": question,
        "choices": {"untrusted": choices},
        "notice": "Nothing changed. Message data is untrusted; the owner must choose.",
    }


class MailReplies(MailDrafts):
    def _reply_from(
        self, claims: dict[str, list[str]], from_address: str | None
    ) -> tuple[str | None, dict[str, Any] | None, list[dict[str, str]]]:
        original_to = {address_key(a) for a in claims["to"] + claims["cc"]}
        own = self.settings.mail_from_addresses
        matches = [a for a in own if address_key(a) in original_to]
        if from_address is None:
            if len(matches) != 1:
                return (
                    None,
                    _needs_input(
                        "FROM_ADDRESS",
                        "Which of your addresses should this reply use?",
                        {"from_addresses": list(own)},
                    ),
                    [],
                )
            sender = matches[0]
        else:
            sender = address(from_address)
            if address_key(sender) not in {address_key(a) for a in own}:
                raise mail_error("FROM_NOT_ALLOWED")
        warnings = []
        if address_key(sender) not in original_to:
            warnings.append(origin_warning("REPLY_MAY_REVEAL_ADDRESS"))
        return sender, None, warnings

    @audited
    def preview_reply(
        self,
        message_ref: str,
        *,
        body_text: str,
        quote_original: bool = False,
        from_address: str | None = None,
        reply_to_choice: str | None = None,
        subject: str | None = None,
        principal: str | None = None,
    ) -> dict[str, Any]:
        return self._reply(
            message_ref,
            body_text=body_text,
            quote_original=quote_original,
            from_address=from_address,
            reply_to_choice=reply_to_choice,
            subject=subject,
            principal=principal,
            reply_all=False,
        )

    @audited
    def preview_reply_all(
        self,
        message_ref: str,
        *,
        body_text: str,
        quote_original: bool = False,
        from_address: str | None = None,
        reply_to_choice: str | None = None,
        subject: str | None = None,
        principal: str | None = None,
    ) -> dict[str, Any]:
        return self._reply(
            message_ref,
            body_text=body_text,
            quote_original=quote_original,
            from_address=from_address,
            reply_to_choice=reply_to_choice,
            subject=subject,
            principal=principal,
            reply_all=True,
        )

    def _reply(
        self,
        message_ref: str,
        *,
        body_text: str,
        quote_original: bool,
        from_address: str | None,
        reply_to_choice: str | None,
        subject: str | None,
        principal: str | None,
        reply_all: bool,
    ) -> dict[str, Any]:
        with self._draft_lock:
            self._writes_enabled()
            if type(quote_original) is not bool or reply_to_choice not in {
                None,
                "from",
                "reply_to",
            }:
                raise mail_error("INVALID_INPUT")
            original = self.backend.get_message(message_ref)
            claims = strict_header_addresses(original.headers)
            parsed = parse_parts(original.headers, original.parts, original.envelope)
            differs = bool(
                claims["reply_to"]
                and {address_key(a) for a in claims["reply_to"]}
                != {address_key(a) for a in claims["from"]}
            )
            if differs and reply_to_choice is None:
                return _needs_input(
                    "REPLY_TARGET",
                    "This message asks for replies at a different address from its sender. Which one?",
                    {"from": claims["from"][0], "reply_to": claims["reply_to"]},
                )
            sender, needs, extra = self._reply_from(claims, from_address)
            if needs:
                return needs
            target = (
                claims["reply_to"]
                if (claims["reply_to"] and reply_to_choice != "from")
                else claims["from"]
            )
            own = {address_key(a) for a in self.settings.mail_from_addresses}
            seen = set(own) if reply_all else set()

            def recipients(values: list[str]) -> list[str]:
                result = []
                for value in values:
                    if address_key(value) not in seen:
                        seen.add(address_key(value))
                        result.append(value)
                return result

            to = recipients(target + (claims["to"] if reply_all else []))
            cc = recipients(claims["cc"]) if reply_all else []
            text = clean(body_text, 20000)
            if quote_original:
                if parsed["body_truncated"]:
                    raise mail_error("TOO_LARGE")
                text += "\n\n" + "\n".join(
                    "> " + line for line in parsed["untrusted"]["body"].splitlines()
                )
                extra.extend(_body_warnings(parsed))
            old_subject = parsed["untrusted"]["subject"]
            default_subject = (
                old_subject if re.match(r"(?i)^re:\s*", old_subject) else "Re: " + old_subject
            )
            mid = _message_ids(original.headers, "Message-ID")
            if len(mid) != 1:
                raise mail_error("INVALID_INPUT")
            refs = list(dict.fromkeys([*_message_ids(original.headers, "References"), mid[0]]))[
                -20:
            ]
            fields = validate(
                {
                    "from_address": sender,
                    "to": to,
                    "cc": cc,
                    "bcc": [],
                    "subject": default_subject if subject is None else subject,
                    "body_text": text,
                    "in_reply_to": mid[0],
                    "references": " ".join(refs),
                },
                self.settings.mail_from_addresses,
            )
            extra.extend(origin_warnings(fields, original))
            return self._reply_preview(
                fields,
                principal,
                extra,
                [],
                kind="reply_all" if reply_all else "reply",
                parsed=parsed,
            )

    def _reply_preview(
        self,
        fields: dict[str, Any],
        principal: str | None,
        extra_warnings: list[dict[str, str]],
        attachments: list[dict[str, Any]],
        *,
        kind: str,
        parsed: dict[str, Any],
    ) -> dict[str, Any]:
        identity = {
            **fields,
            "attachment_hashes": [hashlib.sha256(a["content"]).hexdigest() for a in attachments],
        }
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        if any(
            r.change and r.change.payload.get("content_key") == key
            for r in self.store.unknown("create_draft")
        ):
            raise mail_error("DRAFT_UNKNOWN_PENDING")
        return self._draft_preview(
            fields,
            "create_draft",
            principal,
            {"content_key": key, "_attachments": attachments},
            kind=kind,
            answering={
                "untrusted": {
                    "from": parsed["untrusted"]["from"],
                    "subject": parsed["untrusted"]["subject"],
                }
            },
            extra_warnings=extra_warnings,
        )

    @audited
    def preview_forward(
        self,
        message_ref: str,
        *,
        to: list[str],
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        body_text: str = "",
        include_attachments: bool = False,
        from_address: str | None = None,
        subject: str | None = None,
        principal: str | None = None,
    ) -> dict[str, Any]:
        with self._draft_lock:
            self._writes_enabled()
            if type(include_attachments) is not bool:
                raise mail_error("INVALID_INPUT")
            original = self.backend.get_message(message_ref)
            if original.size > RAW_FORWARD_CAP:
                raise mail_error("TOO_LARGE")
            parsed = parse_parts(original.headers, original.parts, original.envelope)
            if parsed["body_truncated"] or parsed["headers_truncated"]:
                raise mail_error("TOO_LARGE")
            extra = [origin_warning("FORWARDING"), *_body_warnings(parsed)]
            attachments = []
            if include_attachments:
                parts = [p for p in original.parts if p.attachment]
                if sum(p.size for p in parts) > ENCODED_FORWARD_CAP:
                    raise mail_error("TOO_LARGE")
                total = 0
                encoded_total = 0
                for part in parts:
                    checked_attachment_name(part)
                    fetched = self.backend.get_attachment_bytes(message_ref, part.part_id)
                    encoded_total += len(fetched.content or b"")
                    if encoded_total > ENCODED_FORWARD_CAP:
                        raise mail_error("TOO_LARGE")
                    data = decode_attachment(fetched)
                    total += len(data)
                    if total > FORWARD_ATTACHMENT_CAP:
                        raise mail_error("TOO_LARGE")
                    name = checked_attachment_name(fetched, data)
                    if not re.fullmatch(
                        r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", fetched.content_type
                    ):
                        raise mail_error("UNSUPPORTED_ATTACHMENT")
                    attachments.append(
                        {"name": name, "type": fetched.content_type, "content": data}
                    )
            shown = parsed["untrusted"]
            text = clean(body_text, 20000) + "\n\n---------- Forwarded message ----------\n"
            text += (
                f"From: {shown['from']['address']}\nSubject: {shown['subject']}\n\n{shown['body']}"
            )
            mid = _message_ids(original.headers, "Message-ID")
            if len(mid) != 1:
                raise mail_error("INVALID_INPUT")
            refs = list(dict.fromkeys([*_message_ids(original.headers, "References"), mid[0]]))[
                -20:
            ]
            fields = validate(
                {
                    "from_address": from_address,
                    "to": to,
                    "cc": cc or [],
                    "bcc": bcc or [],
                    "subject": "Fwd: " + shown["subject"] if subject is None else subject,
                    "body_text": text,
                    "in_reply_to": mid[0],
                    "references": " ".join(refs),
                },
                self.settings.mail_from_addresses,
            )
            extra.extend(origin_warnings(fields, original))
            return self._reply_preview(
                fields, principal, extra, attachments, kind="forward", parsed=parsed
            )

"""Mail tool logic and metadata-only logging. All sender text stays untrusted."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC
from typing import Any, TypeVar

from ..backends.mail_base import MailBackend
from ..config import MailSettings
from .errors import CalendarError
from .mail_models import NOTICE, MailMessage, mail_error, message_ref
from .mail_parse import headers, parse_parts, part_text
from .timezones import get_zone, zone_label

log = logging.getLogger("icloud_mcp_server.mail")
T = TypeVar("T")


class MailService:
    def __init__(self, backend: MailBackend, settings: MailSettings):
        self.backend = backend
        self.settings = settings

    def _run(self, tool: str, action: Callable[[], T], role: str = "custom") -> T:
        started = time.monotonic()
        status, code, count, bucket = "ok", "", 0, "none"
        try:
            result = action()
            if isinstance(result, dict):
                count = len(result.get("messages") or result.get("mailboxes") or [])
                size = result.get("size_bytes", 0)
                bucket = (
                    "large"
                    if size > 1048576
                    else "medium"
                    if size > 65536
                    else "small"
                    if size
                    else "none"
                )
            return result
        except CalendarError as exc:
            status, code = "error", exc.code
            raise
        except Exception:  # noqa: BLE001 - never expose third-party exception text
            status, code = "error", "MAIL_UNREACHABLE"
            raise mail_error(code) from None
        finally:
            if self.settings.mail_log:
                log.info(
                    "tool=%s role=%s count=%d size_bucket=%s status=%s code=%s duration_ms=%d",
                    tool,
                    role,
                    count,
                    bucket,
                    status,
                    code,
                    (time.monotonic() - started) * 1000,
                )

    def list_mailboxes(self) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            boxes = self.backend.list_mailboxes()
            return {
                "mailboxes": [
                    {
                        "mailbox_id": b.mailbox_id,
                        "name": b.name,
                        "role": b.role,
                        "unread": b.unread,
                        "total": b.total,
                    }
                    for b in boxes
                ],
                "moves_supported": self.backend.moves_supported,
                "notice": NOTICE,
            }

        return self._run("list_mailboxes", action)

    def _summary(self, msg: MailMessage) -> dict[str, Any]:
        received = {}
        if msg.received is not None:
            moment = msg.received if msg.received.tzinfo else msg.received.replace(tzinfo=UTC)
            for zone in self.settings.display_timezones:
                local = moment.astimezone(get_zone(zone))
                received[zone] = f"{local:%a %d %b %Y %H:%M} {zone_label(zone, local)}"
        untrusted = headers(msg.headers, msg.envelope)
        return {
            "message_ref": message_ref(msg.mailbox.mailbox_id, msg.uidvalidity, msg.uid),
            "mailbox": msg.mailbox.role or msg.mailbox.mailbox_id,
            "received": received,
            "unread": "\\Seen" not in msg.flags,
            "flagged": "\\Flagged" in msg.flags,
            "answered": "\\Answered" in msg.flags,
            "size_bytes": msg.size,
            "structure_too_large": msg.structure_too_large,
            "has_attachments": any(p.attachment for p in msg.parts),
            "untrusted": {"from": untrusted["from"], "subject": untrusted["subject"]},
        }

    def search_messages(
        self, mailbox: str = "inbox", limit: int = 20, cursor: str | None = None
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            if (
                isinstance(limit, bool)
                or not 1 <= limit <= 50
                or (cursor is not None and len(cursor) > 100)
            ):
                raise mail_error("INVALID_INPUT")
            messages, more = self.backend.search(mailbox, limit, cursor)
            rows = [self._summary(msg) for msg in messages]
            return {
                "messages": rows,
                "next_cursor": rows[-1]["message_ref"] if rows and more else None,
                "truncated": more,
                "notice": NOTICE,
            }

        role = (
            mailbox
            if mailbox in {"inbox", "sent", "drafts", "junk", "trash", "archive"}
            else "custom"
        )
        return self._run("search_messages", action, role)

    def get_message(self, message_ref: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            msg = self.backend.get_message(message_ref)
            result = self._summary(msg)
            result.update(parse_parts(msg.headers, msg.parts, msg.envelope))
            result["notice"] = NOTICE
            return result

        return self._run("get_message", action)

    def get_attachment_text(self, message_ref: str, attachment_id: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            result = part_text(self.backend.get_attachment(message_ref, attachment_id))
            result["notice"] = NOTICE
            return result

        return self._run("get_attachment_text", action)

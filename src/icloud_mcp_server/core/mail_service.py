"""Mail tool logic and metadata-only logging. All sender text stays untrusted."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from ..backends.mail_base import MailBackend
from ..config import MailSettings
from .errors import CalendarError
from .mail_audit import emit
from .mail_models import NOTICE, MailMessage, mail_error, message_ref
from .mail_organize import MailOrganize
from .mail_parse import headers, parse_parts, part_text
from .mail_replies import MailReplies
from .mail_search import oldest, validate_filters
from .mail_send import MailSend, SendTransport
from .send_ledger import SendLedger
from .timezones import get_zone, zone_label
from .writes import PendingStore

log = logging.getLogger("icloud_mcp_server.mail")
T = TypeVar("T")


class MailService(MailOrganize, MailSend, MailReplies):
    def __init__(
        self,
        backend: MailBackend,
        settings: MailSettings,
        *,
        store: PendingStore | None = None,
        smtp: SendTransport | None = None,
        send_ledger: SendLedger | None = None,
    ):
        if settings.allow_mail_send and (smtp is None or send_ledger is None):
            raise ValueError("ALLOW_MAIL_SEND requires a durable send store and SMTP transport.")
        self.smtp = smtp
        self.send_ledger = send_ledger
        self.backend = backend
        self.settings = settings
        self._init_drafts(store)

    def _run(self, tool: str, action: Callable[[], T], role: str = "custom") -> T:
        started = time.monotonic()
        status, code, count, bucket = "ok", "", 0, "none"
        try:
            result = action()
            if isinstance(result, dict):
                count = result.get(
                    "scanned", len(result.get("messages") or result.get("mailboxes") or [])
                )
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
                emit(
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
            "has_attachments": None
            if msg.structure_too_large
            else any(p.attachment for p in msg.parts),
            "untrusted": {"from": untrusted["from"], "subject": untrusted["subject"]},
        }

    def search_messages(
        self, mailbox: str = "inbox", limit: int = 20, cursor: str | None = None, **filters: Any
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            if (
                isinstance(limit, bool)
                or not isinstance(limit, int)
                or not 1 <= limit <= 50
                or (cursor is not None and (not isinstance(cursor, str) or len(cursor) > 100))
            ):
                raise mail_error("INVALID_INPUT")
            validated = validate_filters(filters)
            messages, more, next_cursor = self.backend.search_page(
                mailbox, limit, cursor, validated
            )
            rows = [self._summary(msg) for msg in messages]
            return {
                "messages": rows,
                "next_cursor": next_cursor,
                "searched_from": validated.since.isoformat() if validated.since else None,
                "truncated": more,
                "notice": NOTICE,
            }

        role = (
            mailbox
            if mailbox in {"inbox", "sent", "drafts", "junk", "trash", "archive"}
            else "custom"
        )
        return self._run("search_messages", action, role)

    def get_thread(self, message_ref: str, limit: int = 50) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
                raise mail_error("INVALID_INPUT")
            messages, truncated = self.backend.get_thread(message_ref, limit)
            return {
                "messages": [self._summary(m) for m in messages],
                "may_be_incomplete": True,
                "truncated": truncated,
                "notice": NOTICE,
            }

        return self._run("get_thread", action)

    def inbox_overview(
        self,
        mailbox: str = "inbox",
        since_days: int = 7,
        max_senders: int = 10,
        include_subjects: bool = False,
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            if (
                isinstance(since_days, bool)
                or not isinstance(since_days, int)
                or not 1 <= since_days <= 90
                or isinstance(max_senders, bool)
                or not isinstance(max_senders, int)
                or not 1 <= max_senders <= 25
                or not isinstance(include_subjects, bool)
            ):
                raise mail_error("INVALID_INPUT")
            since = datetime.now(UTC).date() - timedelta(days=since_days)
            total, messages, truncated = self.backend.overview(mailbox, since)
            groups: dict[str, dict[str, Any]] = {}
            for msg in sorted(messages, key=oldest, reverse=True):
                summary = self._summary(msg)
                sender = summary["untrusted"]["from"] or {}
                key = sender.get("address", "").casefold()
                if key not in groups:
                    groups[key] = {
                        "unread": 0,
                        "latest": summary["received"],
                        "untrusted": {
                            "name": sender.get("name", ""),
                            "address": sender.get("address", ""),
                        },
                    }
                    if include_subjects:
                        groups[key]["untrusted"]["subjects"] = []
                group = groups[key]
                group["unread"] += 1
                if include_subjects and len(group["untrusted"]["subjects"]) < 3:
                    group["untrusted"]["subjects"].append(summary["untrusted"]["subject"])
            # Insertion order already breaks equal counts by newest internal date.
            senders = sorted(groups.values(), key=lambda g: -g["unread"])[:max_senders]
            return {
                "mailbox": mailbox,
                "unread_total": total,
                "since_days": since_days,
                "scanned": len(messages),
                "truncated": truncated,
                "senders": senders,
                "notice": NOTICE,
            }

        return self._run("inbox_overview", action)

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

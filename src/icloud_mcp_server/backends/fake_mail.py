"""In-memory raw RFC 5322 mail, exclusively for offline callers and tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from ..core.errors import CalendarError
from ..core.mail_models import Mailbox, MailMessage, MailPart, mail_error, parse_ref
from ..core.mail_parse import raw_headers, raw_parts, validate_attachment
from .imap_backend import assign_roles, resolve


class FakeMailBackend:
    moves_supported = False

    def __init__(self, mailboxes: dict[str, list[bytes]], *, uidvalidity: int = 17):
        self.mailboxes = mailboxes
        self.uidvalidity = uidvalidity

    def list_mailboxes(self) -> list[Mailbox]:
        boxes = [
            Mailbox(name, total=len(messages), unread=len(messages))
            for name, messages in self.mailboxes.items()
        ]
        assign_roles(boxes)
        return boxes

    def _message(self, box: Mailbox, uid: int, *, body: bool = False) -> MailMessage:
        try:
            raw = self.mailboxes[box.name][uid - 1]
        except (KeyError, IndexError):
            raise mail_error("NOT_FOUND") from None
        too_large = False
        try:
            headers, parts = raw_parts(raw)
        except CalendarError as exc:
            if exc.code != "TOO_LARGE" or body:
                raise
            headers, parts = raw_headers(raw), []
            too_large = True
        parts = [
            replace(p, content=p.content if body and not p.attachment else None) for p in parts
        ]
        return MailMessage(
            box,
            self.uidvalidity,
            uid,
            len(raw),
            (),
            datetime(2026, 1, 1, tzinfo=UTC),
            headers,
            parts,
            structure_too_large=too_large,
        )

    def search(
        self, mailbox: str, limit: int, cursor: str | None
    ) -> tuple[list[MailMessage], bool]:
        box = resolve(self.list_mailboxes(), mailbox)
        before = box.total + 1
        if cursor:
            try:
                box_id, validity, before = parse_ref(cursor)
            except CalendarError:
                raise mail_error("INVALID_INPUT") from None
            if box_id != box.mailbox_id or validity != self.uidvalidity:
                raise mail_error("INVALID_INPUT")
        uids = list(range(min(before - 1, box.total), 0, -1))
        return [self._message(box, uid) for uid in uids[:limit]], len(uids) > limit

    def _open(self, ref: str) -> tuple[Mailbox, int]:
        box_id, validity, uid = parse_ref(ref)
        if validity != self.uidvalidity:
            raise mail_error("NOT_FOUND")
        matches = [b for b in self.list_mailboxes() if b.mailbox_id == box_id]
        if len(matches) != 1:
            raise mail_error("NOT_FOUND")
        return matches[0], uid

    def get_message(self, message_ref: str) -> MailMessage:
        box, uid = self._open(message_ref)
        return self._message(box, uid, body=True)

    def get_attachment(self, message_ref: str, attachment_id: str) -> MailPart:
        box, uid = self._open(message_ref)
        self._message(box, uid)  # bounds check, same as a read of a vanished UID
        for part in raw_parts(self.mailboxes[box.name][uid - 1])[1]:
            if part.part_id == attachment_id and part.attachment:
                validate_attachment(part)
                return part
        raise mail_error("NOT_FOUND")

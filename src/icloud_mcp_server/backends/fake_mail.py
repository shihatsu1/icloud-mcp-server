"""In-memory raw RFC 5322 mail, exclusively for offline callers and tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from email import policy
from email.parser import BytesParser
from typing import Any

from ..core.errors import CalendarError
from ..core.mail_models import Mailbox, MailMessage, MailPart, mail_error, parse_ref
from ..core.mail_parse import raw_headers, raw_parts, validate_attachment
from .imap_backend import assign_roles
from .mail_queries import MailQueries


def matches(
    items: list[Any], parsed: Any, flags: tuple[str, ...], received: date, uid: int
) -> bool:
    def one(index: int) -> tuple[bool, int]:
        key = items[index]
        if isinstance(key, list):
            return matches(key, parsed, flags, received, uid), index + 1
        key = str(key).upper()
        if key == "OR":
            left, end = one(index + 1)
            right, end = one(end)
            return left or right, end
        if key == "ALL":
            return True, index + 1
        if key in {"UNSEEN", "FLAGGED"}:
            return ("\\Seen" not in flags if key == "UNSEEN" else "\\Flagged" in flags), index + 1
        value = items[index + 1]
        if key in {"SINCE", "BEFORE"}:
            assert isinstance(value, date)
            return (received >= value if key == "SINCE" else received < value), index + 2
        if key == "UID":
            low, high = map(int, value.split(":"))
            return low <= uid <= high, index + 2
        if key == "HEADER":
            value = items[index + 2]
            haystack = " ".join(str(h) for h in parsed.get_all(items[index + 1], []))
            end = index + 3
        elif key == "TEXT":
            texts = [str(v) for v in parsed.values()]
            for part in parsed.walk():
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    texts.append(
                        payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                    )
            haystack, end = " ".join(texts), index + 2
        else:
            haystack, end = str(parsed.get(key, "")), index + 2
        needle = value.decode("utf-8") if isinstance(value, bytes) else value
        return needle.casefold() in haystack.casefold(), end

    checks = []
    index = 0
    while index < len(items):
        check, index = one(index)
        checks.append(check)
    return all(checks)


class FakeMailBackend(MailQueries):
    moves_supported = False

    def __init__(self, mailboxes: dict[str, list[bytes]], *, uidvalidity: int = 17):
        self.mailboxes = mailboxes
        self.uidvalidity = uidvalidity
        self.flags: dict[tuple[str, int], tuple[str, ...]] = {}
        self.received: dict[tuple[str, int], datetime] = {}
        self.now = datetime.now(UTC)
        self.selected: Mailbox | None = None

    def list_mailboxes(self) -> list[Mailbox]:
        boxes = [
            Mailbox(
                name,
                total=len(messages),
                unread=sum(
                    "\\Seen" not in self.flags.get((name, uid), ())
                    for uid in range(1, len(messages) + 1)
                ),
            )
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
            _, parts = raw_parts(raw)
            headers = raw_headers(raw)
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
            self.flags.get((box.name, uid), ()),
            self.received.get((box.name, uid), self.now),
            headers,
            parts,
            structure_too_large=too_large,
        )

    def _read(self, operation: Any) -> Any:
        return operation(self)

    def _boxes(self, client: Any) -> list[Mailbox]:
        return self.list_mailboxes()

    def _select(self, client: Any, box: Mailbox) -> int:
        self.selected = box
        return self.uidvalidity

    def _metadata(
        self,
        client: Any,
        box: Mailbox,
        validity: int,
        uids: list[int],
        *,
        headers: bool = False,
        overview: bool = False,
    ) -> list[MailMessage]:
        if overview:
            return [
                MailMessage(
                    box,
                    validity,
                    uid,
                    0,
                    self.flags.get((box.name, uid), ()),
                    self.received.get((box.name, uid), self.now),
                    raw_headers(self.mailboxes[box.name][uid - 1]),
                )
                for uid in uids
                if 1 <= uid <= len(self.mailboxes[box.name])
            ]
        return [
            self._message(box, uid) for uid in uids if 1 <= uid <= len(self.mailboxes[box.name])
        ]

    def _search_uids(self, client: Any, criteria: list[Any], *, utf8: bool = False) -> list[int]:
        assert self.selected is not None
        box = self.selected
        result = []
        for uid, raw in enumerate(self.mailboxes[box.name], 1):
            parsed = BytesParser(policy=policy.default).parsebytes(raw)
            flags = self.flags.get((box.name, uid), ())
            received = self.received.get((box.name, uid), self.now).date()

            if matches(criteria, parsed, flags, received, uid):
                result.append(uid)
        return result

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

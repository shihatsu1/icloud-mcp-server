"""In-memory raw RFC 5322 mail, exclusively for offline callers and tests."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from typing import Any

from ..core.errors import CalendarError
from ..core.mail_compose import RAW_DRAFT_CAP
from ..core.mail_models import (
    Mailbox,
    MailMessage,
    MailPart,
    address_key,
    mail_error,
    message_ref,
    parse_ref,
    persistent_flags,
)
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

    def __init__(
        self,
        mailboxes: dict[str, list[bytes]],
        *,
        uidvalidity: int = 17,
        allow_writes: bool = False,
    ):
        self.allow_writes = allow_writes
        self.moves_supported = True
        self.fault: str | None = None
        self.last_appenduid = True
        self.last_copyuid = True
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
                total=sum(bool(raw) for raw in messages),
                unread=sum(
                    "\\Seen" not in persistent_flags(self.flags.get((name, uid), ()))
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
            if not raw:
                raise mail_error("NOT_FOUND")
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
                if 1 <= uid <= len(self.mailboxes[box.name]) and self.mailboxes[box.name][uid - 1]
            ]
        return [
            self._message(box, uid)
            for uid in uids
            if 1 <= uid <= len(self.mailboxes[box.name]) and self.mailboxes[box.name][uid - 1]
        ]

    def _search_uids(self, client: Any, criteria: list[Any], *, utf8: bool = False) -> list[int]:
        assert self.selected is not None
        box = self.selected
        result = []
        for uid, raw in enumerate(self.mailboxes[box.name], 1):
            if not raw:
                continue
            parsed = BytesParser(policy=policy.default).parsebytes(raw)
            flags = persistent_flags(self.flags.get((box.name, uid), ()))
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

    def _write_guard(self) -> None:
        if not self.allow_writes:
            raise mail_error("WRITES_DISABLED")

    def read_raw(self, ref: str, *, cap: int = RAW_DRAFT_CAP) -> tuple[bytes, tuple[str, ...]]:
        box, uid = self._open(ref)
        self._message(box, uid)
        raw = self.mailboxes[box.name][uid - 1]
        if len(raw) > cap:
            raise mail_error("TOO_LARGE")
        return raw, persistent_flags(self.flags.get((box.name, uid), ()))

    def get_attachment_bytes(self, message_ref: str, attachment_id: str) -> MailPart:
        box, uid = self._open(message_ref)
        raw = self.mailboxes[box.name][uid - 1]
        if len(raw) > 15 * 1024 * 1024:
            raise mail_error("TOO_LARGE")
        for part in raw_parts(raw)[1]:
            if part.part_id == attachment_id and part.attachment:
                if part.size > 14 * 1024 * 1024:
                    raise mail_error("TOO_LARGE")
                return part
        raise mail_error("NOT_FOUND")

    def append_sent(self, raw: bytes, mailbox_id: str) -> bool:
        from .imap_backend import resolve

        self._write_guard()
        box = resolve(self.list_mailboxes(), "sent")
        if box.mailbox_id != mailbox_id:
            raise mail_error("MAILBOX_NOT_FOUND")
        self.mailboxes[box.name].append(raw)
        self.flags[(box.name, len(self.mailboxes[box.name]))] = ("\\Seen",)
        return True

    def find_original(self, mid: str) -> MailMessage | None:
        found = []
        for box in self.list_mailboxes():
            if box.role not in {"inbox", "sent", "archive"}:
                continue
            for uid, raw in enumerate(self.mailboxes[box.name], 1):
                if raw and str(BytesParser().parsebytes(raw).get("Message-ID", "")) == mid:
                    found.append(self._message(box, uid, body=True))
        return found[0] if len(found) == 1 else None

    def sent_before(self, address: str) -> tuple[bool, bool]:
        from .imap_backend import resolve

        if self.fault == "sent_check":
            raise mail_error("MAIL_UNREACHABLE")
        box = resolve(self.list_mailboxes(), "sent")
        candidates = []
        for raw in reversed(self.mailboxes[box.name]):
            if address.casefold() in raw.decode("utf-8", errors="replace").casefold():
                candidates.append(raw)
        found = any(
            address_key(address) == address_key(addr)
            for raw in candidates[:50]
            for _, addr in getaddresses(
                [
                    str(v)
                    for key in ("To", "Cc", "Bcc")
                    for v in BytesParser(policy=policy.default).parsebytes(raw).get_all(key, [])
                ]
            )
        )
        return found, len(candidates) <= 50

    def find_appended(self, raw: bytes, mailbox_id: str) -> str | None:
        from .imap_backend import resolve

        box = resolve(self.list_mailboxes(), "drafts")
        mid = BytesParser().parsebytes(raw)["Message-ID"]
        candidates = [
            (uid, value)
            for uid, value in enumerate(self.mailboxes[box.name], 1)
            if value and BytesParser().parsebytes(value)["Message-ID"] == mid
        ]
        if box.mailbox_id != mailbox_id or len(candidates) != 1 or candidates[0][1] != raw:
            return None
        return message_ref(box.mailbox_id, self.uidvalidity, candidates[0][0])

    def append_draft(self, raw: bytes, mailbox_id: str | None = None) -> str | None:
        from .imap_backend import resolve

        self._write_guard()
        box = resolve(self.list_mailboxes(), "drafts")
        if mailbox_id is not None and mailbox_id != box.mailbox_id:
            raise mail_error("MAILBOX_NOT_FOUND")
        if self.fault == "reject_append":
            raise mail_error("APPEND_REJECTED")
        self.mailboxes[box.name].append(raw)
        uid = len(self.mailboxes[box.name])
        self.flags[(box.name, uid)] = ("\\Draft", "\\Seen")
        self.last_appenduid = self.fault != "missing_appenduid"
        if self.fault == "lost_append":
            raise mail_error("OUTCOME_UNKNOWN")
        return self.find_appended(raw, box.mailbox_id)

    def safe_move(
        self,
        ref: str,
        destination: str,
        *,
        expected_hash: str | None = None,
        expected_flags: list[str] | None = None,
        expected_snapshot: dict | None = None,
    ) -> str:
        from .imap_backend import resolve

        self._write_guard()
        source, uid = self._open(ref)
        from ..core.mail_organize import is_trash

        if is_trash(source):
            raise mail_error("SOURCE_IS_TRASH")
        dest = resolve(self.list_mailboxes(), destination)
        if source.mailbox_id == dest.mailbox_id:
            raise mail_error("INVALID_INPUT")
        if not self.moves_supported:
            raise mail_error("MOVE_UNSUPPORTED")
        raw, flags = self.read_raw(ref, cap=2**63 - 1)
        from ..core.mail_organize import snapshot

        if "\\Deleted" in flags or (
            expected_snapshot is not None
            and snapshot(self.inspect_message(ref)) != expected_snapshot
        ):
            raise mail_error("MESSAGE_CHANGED")
        if (expected_hash and hashlib.sha256(raw).hexdigest() != expected_hash) or (
            expected_flags is not None and sorted(flags) != list(persistent_flags(expected_flags))
        ):
            raise mail_error("MESSAGE_CHANGED")
        if self.fault == "copy":
            raise mail_error("OUTCOME_UNKNOWN")
        self.mailboxes[dest.name].append(raw)
        new_uid = len(self.mailboxes[dest.name])
        self.flags[(dest.name, new_uid)] = flags
        self.last_copyuid = self.fault != "missing_copyuid"
        if self.fault in {"missing_copyuid", "verify_copy", "store"}:
            raise mail_error("OUTCOME_UNKNOWN")
        self.flags[(source.name, uid)] = (*flags, "\\Deleted")
        if self.fault == "expunge":
            raise mail_error("OUTCOME_UNKNOWN")
        self.mailboxes[source.name][uid - 1] = b""  # tombstone: IMAP UIDs never renumber
        if self.fault == "verify_gone":
            raise mail_error("OUTCOME_UNKNOWN")
        return message_ref(dest.mailbox_id, self.uidvalidity, new_uid)

    def inspect_message(self, ref: str) -> MailMessage:
        box, uid = self._open(ref)
        if not 1 <= uid <= len(self.mailboxes[box.name]) or not self.mailboxes[box.name][uid - 1]:
            raise mail_error("NOT_FOUND")
        raw = self.mailboxes[box.name][uid - 1]
        header = raw_headers(raw)
        if not header.endswith((b"\r\n\r\n", b"\n\n")):
            raise mail_error("TOO_LARGE")
        return MailMessage(
            box,
            self.uidvalidity,
            uid,
            len(raw),
            self.flags.get((box.name, uid), ()),
            self.received.get((box.name, uid), self.now),
            header,
        )

    def set_message_flag(
        self, ref: str, flag: str, value: bool, *, expected_snapshot: dict
    ) -> None:
        from ..core.mail_organize import snapshot

        self._write_guard()
        if flag not in {"\\Seen", "\\Flagged"} or type(value) is not bool:
            raise mail_error("INVALID_INPUT")
        msg = self.inspect_message(ref)
        if snapshot(msg) != expected_snapshot or "\\Deleted" in msg.flags:
            raise mail_error("MESSAGE_CHANGED")
        if (flag in msg.flags) == value:
            return
        if self.fault == "store":
            raise mail_error("OUTCOME_UNKNOWN")
        flags = set(msg.flags)
        flags.add(flag) if value else flags.discard(flag)
        self.flags[(msg.mailbox.name, msg.uid)] = tuple(sorted(flags))
        if self.fault == "verify_flag":
            raise mail_error("OUTCOME_UNKNOWN")

    def create_mailbox(self, name: str) -> str:
        from ..core.mail_models import mailbox_id
        from ..core.mail_organize import validate_mailbox

        self._write_guard()
        validate_mailbox(name, self.list_mailboxes())
        if self.fault == "create":
            raise mail_error("OUTCOME_UNKNOWN")
        self.mailboxes[name] = []
        if self.fault == "lost_create":
            raise mail_error("OUTCOME_UNKNOWN")
        return mailbox_id(name)

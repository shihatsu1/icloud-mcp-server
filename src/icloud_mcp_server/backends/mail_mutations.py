"""Non-retrying UID mailbox mutations. Only safe_move selects writable folders."""

from __future__ import annotations

import hashlib
import re
from email import policy
from email.parser import BytesParser
from typing import Any

from imapclient.imapclient import literal
from imapclient.util import to_bytes

from ..core.errors import CalendarError
from ..core.mail_compose import RAW_DRAFT_CAP
from ..core.mail_models import address_key, mail_error, message_ref


def append_once(client: Any, folder: str, raw: bytes, *, sent: bool = False) -> bytes:
    """IMAPClient 4.3 append framing, retaining the tagged response type.

    Public append() calls _checkok then discards typ. Its exception type is also
    used for unclassified protocol failures, which cannot prove non-application.
    Stored MIME already has CRLF line endings; transmit these exact bytes once.
    """
    typ, data = client._raw_command(
        b"APPEND",
        [
            to_bytes(client._normalise_folder(folder)),
            b"(\\Seen)" if sent else b"(\\Draft \\Seen)",
            literal(raw),
        ],
        uid=False,
    )
    if typ in {"NO", "BAD"}:
        raise mail_error("APPEND_REJECTED")
    if typ != "OK" or not data or not isinstance(data[0], bytes):
        raise mail_error("OUTCOME_UNKNOWN")
    return data[0]


def response_code(client: Any, kind: str, answer: Any) -> list[bytes]:
    """4.3 returns tagged data[0]; imaplib also saves bracketed response codes.

    Call with answer=None before each mutation to drain stale codes. A recording
    transport can return only tagged data, exactly as IMAPClient.append/copy do.
    """
    values = []
    if isinstance(answer, bytes):
        values.extend(re.findall(rb"\[" + kind.encode() + rb" ([^\]]+)\]", answer, re.IGNORECASE))
    raw = getattr(client, "_imap", None)
    if raw is not None:
        _, data = raw.response(kind)
        if data:
            values.extend(v for v in data if isinstance(v, bytes))
    return list(dict.fromkeys(values))


def uid_mapping(values: list[bytes], source: int | None = None) -> tuple[int, int] | None:
    if len(values) != 1:
        return None
    pattern = (
        rb"([1-9][0-9]*) ([1-9][0-9]*)"
        if source is None
        else rb"([1-9][0-9]*) ([1-9][0-9]*) ([1-9][0-9]*)"
    )
    match = re.fullmatch(pattern, values[0])
    if match is None:
        return None
    nums = tuple(map(int, match.groups()))
    if any(n > 4294967295 for n in nums) or (source is not None and nums[1] != source):
        return None
    return nums[0], nums[-1]


def stored_as_sent(stored: bytes, sent: bytes) -> bool:
    """iCloud appends one CRLF to an APPENDed message (seen 2026-11-28). Allow that and nothing else."""
    return stored == sent or stored == sent + b"\r\n"


class ImapDrafts:
    """Transport hooks supplied by ImapBackend; writes never enter _read."""

    def _write_guard(self) -> None:
        if not self.allow_writes:
            raise mail_error("WRITES_DISABLED")

    def _raw_read(
        self, client: Any, ref: str, *, cap: int = RAW_DRAFT_CAP
    ) -> tuple[bytes, tuple[str, ...]]:
        _, _, uid = self._open(client, ref)
        row = client.fetch([uid], ["RFC822.SIZE", "FLAGS", "BODYSTRUCTURE"]).get(uid)
        if not row:
            raise mail_error("NOT_FOUND")
        if int(row.get(b"RFC822.SIZE", cap + 1)) > cap:
            raise mail_error("TOO_LARGE")
        from .imap_backend import structure_parts
        structure_parts(row.get(b"BODYSTRUCTURE", ()))
        raw = self._peek(client, uid, "", cap + 1)
        if len(raw) > cap or len(raw) != int(row[b"RFC822.SIZE"]):
            raise mail_error("TOO_LARGE")
        return raw, tuple(
            f.decode() if isinstance(f, bytes) else str(f) for f in row.get(b"FLAGS", ())
        )

    def read_raw(self, ref: str, *, cap: int = RAW_DRAFT_CAP) -> tuple[bytes, tuple[str, ...]]:
        return self._read(lambda c: self._raw_read(c, ref, cap=cap))

    def sent_before(self, address: str) -> tuple[bool, bool]:
        from .imap_backend import resolve, text

        def operation(client: Any) -> tuple[bool, bool]:
            box = resolve(self._boxes(client), "sent")
            self._select(client, box)
            arg = literal(address.encode("ascii"))
            uids = sorted(
                set(client.search(["OR", "TO", arg, "OR", "CC", arg, "BCC", arg])), reverse=True
            )
            newest = uids[:50]
            rows = client.fetch(newest, ["ENVELOPE"]) if newest else {}
            found = False
            for uid in newest:
                envelope = rows.get(uid, {}).get(b"ENVELOPE")
                if envelope is None:
                    return False, False
                for field in ("to", "cc", "bcc"):
                    for item in getattr(envelope, field, None) or ():
                        addr = text(item.mailbox) + "@" + text(item.host)
                        found |= address_key(addr) == address_key(address)
            return found, len(uids) <= 50 and len(rows) == len(newest)

        return self._read(operation)

    def _find_appended(self, client: Any, raw: bytes, box_id: str) -> str | None:
        from .imap_backend import resolve

        box = resolve(self._boxes(client), "drafts")
        if box.mailbox_id != box_id:
            return None
        validity = self._select(client, box)
        mid = str(BytesParser(policy=policy.default).parsebytes(raw)["Message-ID"])
        uids = client.search(["HEADER", "Message-ID", literal(mid.encode("ascii"))])
        if len(uids) != 1:
            return None
        ref = message_ref(box.mailbox_id, validity, int(uids[0]))
        content, flags = self._raw_read(client, ref, cap=15 * 1024 * 1024)
        return ref if stored_as_sent(content, raw) and {"\\Draft", "\\Seen"} <= set(flags) else None

    def find_appended(self, raw: bytes, mailbox_id: str) -> str | None:
        return self._read(lambda c: self._find_appended(c, raw, mailbox_id))

    def append_draft(self, raw: bytes, mailbox_id: str | None = None) -> str | None:
        from .imap_backend import resolve

        self._write_guard()
        with self._lock:
            submitted = False
            try:
                client = self._connect()
                box = resolve(self._boxes(client), "drafts")
                if mailbox_id is not None and box.mailbox_id != mailbox_id:
                    raise mail_error("MAILBOX_NOT_FOUND")
                response_code(client, "APPENDUID", None)
                submitted = True
                try:
                    answer = append_once(client, box.name, raw)
                except CalendarError as exc:
                    if exc.code == "APPEND_REJECTED":  # tagged NO/BAD proves no save
                        submitted = False
                    raise
                mapping = uid_mapping(response_code(client, "APPENDUID", answer))
                self.last_appenduid = mapping is not None
                if mapping:
                    ref = message_ref(box.mailbox_id, *mapping)
                    content, flags = self._raw_read(client, ref, cap=15 * 1024 * 1024)
                    return (
                        ref
                        if stored_as_sent(content, raw) and {"\\Draft", "\\Seen"} <= set(flags)
                        else None
                    )
                return self._find_appended(client, raw, box.mailbox_id)
            except CalendarError:
                if submitted:
                    raise mail_error("OUTCOME_UNKNOWN") from None
                raise
            except Exception:  # noqa: BLE001 - never log wire response or retry a write
                self._disconnect()
                raise mail_error("OUTCOME_UNKNOWN" if submitted else "MAIL_UNREACHABLE") from None

    def append_sent(self, raw: bytes, mailbox_id: str) -> bool:
        from .imap_backend import resolve

        self._write_guard()
        with self._lock:
            try:
                client = self._connect()
                box = resolve(self._boxes(client), "sent")
                if box.mailbox_id != mailbox_id:
                    raise mail_error("MAILBOX_NOT_FOUND")
                response_code(client, "APPENDUID", None)
                answer = append_once(client, box.name, raw, sent=True)
                mapping = uid_mapping(response_code(client, "APPENDUID", answer))
                if mapping:
                    ref = message_ref(box.mailbox_id, *mapping)
                else:
                    validity = self._select(client, box)
                    mid = str(BytesParser().parsebytes(raw)["Message-ID"])
                    uids = client.search(["HEADER", "Message-ID", literal(mid.encode("ascii"))])
                    if len(uids) != 1:
                        return False
                    ref = message_ref(box.mailbox_id, validity, int(uids[0]))
                content, flags = self._raw_read(client, ref, cap=15 * 1024 * 1024)
                return stored_as_sent(content, raw) and "\\Seen" in flags
            except Exception:  # noqa: BLE001 - never repeat APPEND after a lost answer
                self._disconnect()
                raise mail_error("OUTCOME_UNKNOWN") from None

    def find_original(self, mid: str) -> Any:
        def operation(client: Any) -> str | None:
            found = []
            for box in self._boxes(client):
                if box.role not in {"inbox", "sent", "archive"}:
                    continue
                validity = self._select(client, box)
                uids = sorted(
                    client.search(["HEADER", "Message-ID", literal(mid.encode("ascii"))])
                )[-50:]
                for uid in uids:
                    h = self._peek(client, int(uid), "HEADER", 65536)
                    if str(BytesParser().parsebytes(h).get("Message-ID", "")) == mid:
                        found.append(message_ref(box.mailbox_id, validity, int(uid)))
            return found[0] if len(found) == 1 else None

        ref = self._read(operation)
        return self.get_message(ref) if ref else None

    def safe_move(
        self,
        ref: str,
        destination: str,
        *,
        expected_hash: str | None = None,
        expected_flags: list[str] | None = None,
    ) -> str:
        from .imap_backend import resolve, text

        self._write_guard()
        with self._lock:
            client = None
            writable = False
            try:
                client = self._connect()
                source, validity, uid = self._open(client, ref)
                trash = resolve(self._boxes(client), "trash")
                if source.mailbox_id == trash.mailbox_id:
                    raise mail_error("SOURCE_IS_TRASH")
                dest = resolve(self._boxes(client), destination)
                if source.mailbox_id == dest.mailbox_id:
                    raise mail_error("INVALID_INPUT")
                caps = {text(c).upper() for c in client.capabilities()}
                if not caps & {"MOVE", "UIDPLUS"}:
                    raise mail_error("MOVE_UNSUPPORTED")
                old, flags = self._raw_read(client, ref, cap=15 * 1024 * 1024)
                if (expected_hash and hashlib.sha256(old).hexdigest() != expected_hash) or (
                    expected_flags is not None and sorted(flags) != expected_flags
                ):
                    raise mail_error("MESSAGE_CHANGED")
                status = client.select_folder(source.name, readonly=False)
                writable = True
                if int(status[b"UIDVALIDITY"]) != validity:
                    raise mail_error("MESSAGE_CHANGED")
                # Recheck source after writable SELECT; UIDVALIDITY alone is insufficient.
                row = client.fetch([uid], ["RFC822.SIZE", "FLAGS"]).get(uid, {})
                current = self._peek(client, uid, "", 15 * 1024 * 1024 + 1)
                if current != old or sorted(text(f) for f in row.get(b"FLAGS", ())) != sorted(
                    flags
                ):
                    raise mail_error("MESSAGE_CHANGED")
                response_code(client, "COPYUID", None)
                answer = (
                    client.move([uid], dest.name)
                    if "MOVE" in caps
                    else client.copy([uid], dest.name)
                )
                mapping = uid_mapping(response_code(client, "COPYUID", answer), uid)
                self.last_copyuid = mapping is not None
                if mapping is None:
                    raise mail_error("OUTCOME_UNKNOWN")
                dest_ref = message_ref(dest.mailbox_id, *mapping)
                copied, _ = self._raw_read(
                    client, dest_ref, cap=15 * 1024 * 1024
                )  # EXAMINE destination
                writable = False
                mid = str(BytesParser().parsebytes(old).get("Message-ID", ""))
                if (
                    not mid
                    or not stored_as_sent(copied, old)
                    or str(BytesParser().parsebytes(copied).get("Message-ID", "")) != mid
                ):
                    raise mail_error("OUTCOME_UNKNOWN")
                if "MOVE" not in caps:
                    status = client.select_folder(source.name, readonly=False)
                    writable = True
                    source_row = client.fetch([uid], ["FLAGS"]).get(uid, {})
                    if (
                        int(status[b"UIDVALIDITY"]) != validity
                        or self._peek(client, uid, "", 15 * 1024 * 1024 + 1) != old
                        or sorted(text(f) for f in source_row.get(b"FLAGS", ())) != sorted(flags)
                    ):
                        raise mail_error("MESSAGE_CHANGED")
                    client.add_flags([uid], ["\\Deleted"], silent=True)
                    client.uid_expunge([uid])
                self._select(client, source)
                writable = False
                if client.fetch([uid], ["RFC822.SIZE"]):
                    raise mail_error("OUTCOME_UNKNOWN")
                return dest_ref
            except CalendarError:
                raise
            except Exception:  # noqa: BLE001 - no retry after COPY/STORE/EXPUNGE
                self._disconnect()
                raise mail_error("OUTCOME_UNKNOWN") from None
            finally:
                if writable and client is not None:
                    try:
                        if "UNSELECT" in caps and hasattr(client, "unselect_folder"):
                            client.unselect_folder()
                        else:
                            self._select(client, source)
                    except Exception:  # noqa: BLE001 - shutdown never expunges
                        self._disconnect()

"""Serialized, UID-only IMAP reads. No mailbox mutating operations exist here."""

from __future__ import annotations

import imaplib
import logging
import ssl
import threading
import time
from collections.abc import Callable
from email import policy
from email.message import Message
from email.parser import Parser
from typing import Any, TypeVar

import certifi
from imapclient import IMAPClient
from imapclient.exceptions import LoginError

from ..core.errors import CalendarError
from ..core.mail_models import (
    BODY_CAP,
    ENCODED_ATTACHMENT_CAP,
    Mailbox,
    MailMessage,
    MailPart,
    mail_error,
    parse_ref,
)
from ..core.mail_parse import validate_attachment
from ..secrets import MailCredentials

T = TypeVar("T")
ROLE_NAMES = {
    "inbox": {"inbox"},
    "sent": {"sent", "sent messages"},
    "drafts": {"drafts"},
    "junk": {"junk"},
    "trash": {"deleted messages", "trash"},
    "archive": {"archive"},
}


def silence_libraries() -> None:
    # IMAPClient logs complete command/response lines at DEBUG. Drop them at the source.
    for name in (
        "imapclient",
        "imapclient.imapclient",
        "imapclient.imaplib",
        "imapclient.util",
        "imaplib",
    ):
        logger = logging.getLogger(name)
        logger.disabled = True
        logger.propagate = False
    imaplib.Debug = 0


def prepare_client(client: Any) -> None:
    # IMAPClient itself defaults to wire debugging and local naive dates; override before login.
    raw = getattr(client, "_imap", None)
    if raw is not None:
        raw.debug = 0
    client.normalise_times = False


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=certifi.where())
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    return context


def text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")


def assign_roles(boxes: list[Mailbox]) -> None:
    for box in boxes:
        box.role = None
    for role, names in ROLE_NAMES.items():
        special = [b for b in boxes if "\\" + role in {a.lower() for a in b.attributes}]
        candidates = special or [b for b in boxes if b.name.lower() in names]
        if len(candidates) == 1:
            candidates[0].role = role


def resolve(boxes: list[Mailbox], name: str) -> Mailbox:
    matches = [b for b in boxes if (b.role == name if name in ROLE_NAMES else b.mailbox_id == name)]
    if len(matches) != 1:
        raise mail_error("MAILBOX_NOT_FOUND")
    return matches[0]


def structure_parts(structure: Any) -> list[MailPart]:
    """Accept IMAPClient BodyData (normalized multipart children in a list)."""
    result = []
    count = 0
    stack = [(structure, "", 0, False)]
    while stack:
        node, number, depth, embedded = stack.pop()
        count += 1
        if depth > 10 or count > 100:
            raise mail_error("TOO_LARGE")
        if not isinstance(node, (tuple, list)) or not node:
            raise mail_error("TOO_LARGE")
        if isinstance(node[0], (list, tuple)):
            if isinstance(node[0], list):
                children = node[0]
            else:
                children = []
                for child in node:
                    if not isinstance(child, tuple):
                        break
                    children.append(child)
            normalized = isinstance(node[0], list)
            base = 1 if normalized else len(children)
            if base >= len(node):
                raise mail_error("TOO_LARGE")
            subtype = text(node[base]).lower()
            mparams = node[base + 1] if len(node) > base + 1 else None
            mdisp = node[base + 2] if len(node) > base + 2 else None
            container = structure_parts(
                (b"MULTIPART", subtype, mparams, None, None, b"7BIT", 0, None, mdisp)
            )[0]
            if container.name or container.disposition == "attachment":
                container.part_id = number or "1"
                if not embedded:
                    result.append(container)
                embedded = True
            stack.extend(
                (child, f"{number}.{i}" if number else str(i), depth + 1, embedded)
                for i, child in reversed(list(enumerate(children, 1)))
            )
            continue
        if len(node) < 7:
            raise mail_error("TOO_LARGE")
        kind = text(node[0]).lower() + "/" + text(node[1]).lower()
        params = node[2] or ()
        params = {
            text(params[i]).lower(): text(params[i + 1]) for i in range(0, len(params) - 1, 2)
        }
        offset = 9 if kind.startswith("text/") else 11 if kind == "message/rfc822" else 8
        disposition = node[offset] if len(node) > offset else None
        mime = Message(policy=policy.default)
        mime["Content-Type"] = (
            kind
            + "; "
            + "; ".join(
                f'{key}="{value.replace(chr(34), chr(39))}"' for key, value in params.items()
            )
        )
        disp, name = "", str(mime.get_filename() or "")
        if isinstance(disposition, (list, tuple)) and disposition:
            disp = text(disposition[0]).lower()
            dparams = disposition[1] if len(disposition) > 1 and disposition[1] else ()
            # stdlib handles both RFC 2231 continuations and encoded words.
            line = "; ".join(
                f'{text(dparams[i])}="{text(dparams[i + 1]).replace(chr(34), "")}"'
                for i in range(0, len(dparams) - 1, 2)
            )
            parsed = Parser(policy=policy.default).parsestr(
                "Content-Disposition: " + disp + "; " + line + "\n\n"
            )
            name = str(parsed.get_filename() or name)
        if not embedded:
            result.append(
                MailPart(
                    number or "1",
                    kind,
                    params.get("charset"),
                    text(node[5]).lower(),
                    name,
                    disp,
                    int(node[6]),
                )
            )
        if kind == "message/rfc822" and len(node) > 8:
            # Validate embedded structure but never render it as the outer body.
            stack.append((node[8], (number or "1") + ".1", depth + 1, True))
    return result


class ImapBackend:
    def __init__(
        self,
        credentials: MailCredentials,
        *,
        client_factory: Callable[..., Any] = IMAPClient,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.credentials = credentials
        self.client_factory = client_factory
        self.clock = clock
        self._lock = threading.Lock()
        self._client: Any = None
        self._rejected_until = 0.0
        self.moves_supported = False
        silence_libraries()

    def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.shutdown()
            except Exception:  # noqa: BLE001, S110 - shutdown errors can contain message data
                pass

    def _connect(self) -> Any:
        if self.clock() < self._rejected_until:
            raise mail_error("CREDENTIALS_REJECTED")
        if self._client is None:
            self._client = self.client_factory(
                "imap.mail.me.com",
                port=993,
                ssl=True,
                ssl_context=tls_context(),
                timeout=30,
                use_uid=True,
            )
            prepare_client(self._client)
            try:
                self._client.login(self.credentials.imap_user, self.credentials.password)
            except LoginError:
                self._rejected_until = self.clock() + 300
                self._disconnect()
                raise mail_error("CREDENTIALS_REJECTED") from None
            capabilities = {text(c).upper() for c in self._client.capabilities()}
            self.moves_supported = bool(capabilities & {"MOVE", "UIDPLUS"})
        return self._client

    def _read(self, operation: Callable[[Any], T]) -> T:
        with self._lock:
            for attempt in range(2):
                try:
                    return operation(self._connect())
                except CalendarError:
                    raise
                except (OSError, EOFError, imaplib.IMAP4.abort):
                    self._disconnect()
                    if attempt:
                        raise mail_error("MAIL_UNREACHABLE") from None
                except Exception:  # noqa: BLE001 - never expose third-party exception text
                    self._disconnect()
                    raise mail_error("MAIL_UNREACHABLE") from None
        raise mail_error("MAIL_UNREACHABLE")

    def _boxes(self, client: Any, counts: bool = False) -> list[Mailbox]:
        boxes = [
            Mailbox(
                text(name), attributes=tuple(text(a) for a in attrs), delimiter=text(delim) or None
            )
            for attrs, delim, name in client.list_folders()
            if b"\\Noselect" not in attrs and "\\Noselect" not in attrs
        ]
        assign_roles(boxes)
        if counts:
            for box in boxes:
                status = client.folder_status(box.name, ["MESSAGES", "UNSEEN"])
                box.total, box.unread = int(status[b"MESSAGES"]), int(status[b"UNSEEN"])
        return boxes

    def list_mailboxes(self) -> list[Mailbox]:
        return self._read(lambda c: self._boxes(c, True))

    def _select(self, client: Any, box: Mailbox) -> int:
        try:
            return int(client.select_folder(box.name, readonly=True)[b"UIDVALIDITY"])
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise mail_error("MAILBOX_NOT_FOUND") from None

    def _open(self, client: Any, ref: str) -> tuple[Mailbox, int, int]:
        box_id, validity, uid = parse_ref(ref)
        matches = [b for b in self._boxes(client) if b.mailbox_id == box_id]
        if len(matches) != 1:
            raise mail_error("NOT_FOUND")
        box = matches[0]
        try:
            current = self._select(client, box)
        except CalendarError as exc:
            if exc.code == "MAILBOX_NOT_FOUND":
                raise mail_error("NOT_FOUND") from None
            raise
        if current != validity:
            raise mail_error("NOT_FOUND")
        return box, validity, uid

    def _metadata(
        self, client: Any, box: Mailbox, validity: int, uids: list[int]
    ) -> list[MailMessage]:
        if not uids:
            return []
        data = client.fetch(
            uids, ["RFC822.SIZE", "BODYSTRUCTURE", "FLAGS", "INTERNALDATE", "ENVELOPE"]
        )
        result = []
        for uid in uids:
            row = data.get(uid)
            if row is None:
                continue
            too_large = False
            try:
                parts = structure_parts(row[b"BODYSTRUCTURE"])
            except CalendarError as exc:
                if exc.code != "TOO_LARGE":
                    raise
                parts, too_large = [], True
            result.append(
                MailMessage(
                    box,
                    validity,
                    uid,
                    int(row[b"RFC822.SIZE"]),
                    tuple(text(f) for f in row.get(b"FLAGS", ())),
                    row.get(b"INTERNALDATE"),
                    b"",
                    parts,
                    row.get(b"ENVELOPE"),
                    structure_too_large=too_large,
                )
            )
        return result

    def _peek(self, client: Any, uid: int, section: str, cap: int) -> bytes:
        row = client.fetch([uid], [f"BODY.PEEK[{section}]<0.{cap}>"]).get(uid, {})
        for key, value in row.items():
            if key in (f"BODY[{section}]<0>".encode(), f"BODY[{section}]".encode()):
                if not isinstance(value, bytes):
                    break
                if len(value) > cap:
                    raise mail_error("TOO_LARGE")
                return value
        raise mail_error("NOT_FOUND")

    def search(
        self, mailbox: str, limit: int, cursor: str | None
    ) -> tuple[list[MailMessage], bool]:
        def operation(client: Any) -> tuple[list[MailMessage], bool]:
            box = resolve(self._boxes(client), mailbox)
            validity = self._select(client, box)
            before = 4294967296
            if cursor:
                try:
                    cbox, cvalidity, before = parse_ref(cursor)
                except CalendarError:
                    raise mail_error("INVALID_INPUT") from None
                if cbox != box.mailbox_id or cvalidity != validity:
                    raise mail_error("INVALID_INPUT")
            criteria = ["ALL"] if before == 4294967296 else ["UID", f"1:{before - 1}"]
            uids = (
                sorted(
                    (int(uid) for uid in client.search(criteria) if int(uid) < before), reverse=True
                )
                if before > 1
                else []
            )
            return self._metadata(client, box, validity, uids[:limit]), len(uids) > limit

        return self._read(operation)

    def get_message(self, message_ref: str) -> MailMessage:
        parse_ref(message_ref)

        def operation(client: Any) -> MailMessage:
            box, validity, uid = self._open(client, message_ref)
            messages = self._metadata(client, box, validity, [uid])
            if not messages:
                raise mail_error("NOT_FOUND")
            msg = messages[0]
            if msg.structure_too_large:
                raise mail_error("TOO_LARGE")
            msg.headers = self._peek(client, uid, "HEADER", 65536)
            remaining = BODY_CAP
            for part in sorted(msg.parts, key=lambda p: p.content_type != "text/plain"):
                if not part.attachment:
                    part.truncated = part.size > remaining
                    part.content = (
                        self._peek(client, uid, part.part_id, remaining) if remaining else b""
                    )
                    remaining -= len(part.content)
            return msg

        return self._read(operation)

    def get_attachment(self, message_ref: str, attachment_id: str) -> MailPart:
        parse_ref(message_ref)

        def operation(client: Any) -> MailPart:
            box, validity, uid = self._open(client, message_ref)
            messages = self._metadata(client, box, validity, [uid])
            if messages and messages[0].structure_too_large:
                raise mail_error("TOO_LARGE")
            if messages:
                for part in messages[0].parts:
                    if part.part_id == attachment_id and part.attachment:
                        validate_attachment(part)
                        part.content = self._peek(
                            client, uid, attachment_id, ENCODED_ATTACHMENT_CAP
                        )
                        return part
            raise mail_error("NOT_FOUND")

        return self._read(operation)

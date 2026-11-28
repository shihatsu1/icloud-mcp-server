"""Shared bounded read algorithms, used by both IMAP and the offline backend."""

from __future__ import annotations

from datetime import date
from typing import Any

from imapclient.imapclient import literal

from ..core.errors import CalendarError
from ..core.mail_models import Mailbox, MailMessage, mail_error, message_ref, parse_ref
from ..core.mail_search import SearchFilters, oldest, thread_ids


def criteria_for(filters: SearchFilters) -> list[Any]:
    criteria: list[Any] = []
    for key, value in filters.values.items():
        # IMAPClient 4.3 _normalise_search_criteria preserves literal; _raw_command
        # length-frames it even for ASCII parentheses. Never interpolate wire syntax.
        criteria.extend([key.upper(), literal(value.encode("utf-8"))])
    for key, value in (("SINCE", filters.since), ("BEFORE", filters.before)):
        if value is not None:
            criteria.extend([key, value])
    if filters.unread_only:
        criteria.append("UNSEEN")
    if filters.flagged_only:
        criteria.append("FLAGGED")
    return criteria or ["ALL"]


class MailQueries:
    """Transport hooks are supplied by each backend; no persistent query state."""

    def _read(self, operation: Any) -> Any:
        raise NotImplementedError

    def _boxes(self, client: Any) -> list[Mailbox]:
        raise NotImplementedError

    def _select(self, client: Any, box: Mailbox) -> int:
        raise NotImplementedError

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
        raise NotImplementedError

    def _search_uids(self, client: Any, criteria: list[Any], *, utf8: bool = False) -> list[int]:
        return (
            list(client.search(criteria, charset="UTF-8"))
            if utf8
            else list(client.search(criteria))
        )

    def search_page(
        self, mailbox: str, limit: int, cursor: str | None, filters: SearchFilters
    ) -> tuple[list[MailMessage], bool, str | None]:
        from .imap_backend import resolve

        def operation(client: Any) -> tuple[list[MailMessage], bool, str | None]:
            box = resolve(self._boxes(client), mailbox)
            validity = self._select(client, box)
            before = 4294967296
            if cursor is not None:
                try:
                    cbox, cvalidity, before = parse_ref(cursor)
                except CalendarError:
                    raise mail_error("INVALID_INPUT") from None
                if cbox != box.mailbox_id or cvalidity != validity:
                    raise mail_error("INVALID_INPUT")
            criteria = criteria_for(filters)
            if before <= 1:
                return [], False, None
            if cursor:
                criteria.extend(["UID", f"1:{before - 1}"])
            uids = sorted(
                (
                    int(u)
                    for u in self._search_uids(
                        client, criteria, utf8=any(not s.isascii() for s in filters.values.values())
                    )
                    if int(u) < before
                ),
                reverse=True,
            )
            result: list[MailMessage] = []
            scanned = 0
            maximum = min(len(uids), 500 if filters.has_attachments is not None else limit)
            while scanned < maximum and len(result) < limit:
                batch = uids[scanned : scanned + min(50, maximum - scanned)]
                messages = {m.uid: m for m in self._metadata(client, box, validity, batch)}
                # FETCH may return extra matches or omit vanished messages. Consume
                # in UID order and leave unconsumed prefetched UIDs for the cursor.
                for uid in batch:
                    scanned += 1
                    m = messages.get(uid)
                    if m is not None and (
                        filters.has_attachments is None
                        or (
                            not m.structure_too_large
                            and any(p.attachment for p in m.parts) == filters.has_attachments
                        )
                    ):
                        result.append(m)
                    if len(result) == limit:
                        break
            more = scanned < len(uids)
            cursor_out = (
                message_ref(box.mailbox_id, validity, uids[scanned - 1])
                if more and scanned
                else None
            )
            return result, more, cursor_out

        return self._read(operation)

    def search(
        self, mailbox: str, limit: int, cursor: str | None
    ) -> tuple[list[MailMessage], bool]:
        messages, more, _ = self.search_page(mailbox, limit, cursor, SearchFilters({}))
        return messages, more

    def overview(self, mailbox: str, since: date) -> tuple[int, list[MailMessage], bool]:
        from .imap_backend import resolve

        def operation(client: Any) -> tuple[int, list[MailMessage], bool]:
            box = resolve(self._boxes(client), mailbox)
            validity = self._select(client, box)
            total = len(self._search_uids(client, ["UNSEEN"]))
            uids = sorted(self._search_uids(client, ["UNSEEN", "SINCE", since]), reverse=True)
            messages = []
            for offset in range(0, min(500, len(uids)), 50):
                messages.extend(
                    self._metadata(
                        client, box, validity, uids[offset : min(offset + 50, 500)], overview=True
                    )
                )
            return total, messages, len(uids) > 500

        return self._read(operation)

    def get_thread(self, ref: str, limit: int) -> tuple[list[MailMessage], bool]:
        """At most 38 IMAP commands/attempt (76 with one reconnect retry).

        Connection CAPABILITY+LOGIN+authenticated CAPABILITY 3, LIST 1,
        target EXAMINE+FETCH 2; two rounds of
        at most four folders: EXAMINE+SEARCH+two FETCH batches = 32.
        At most 20 distinct IDs total, 100 candidates/folder/round, 50 per FETCH.
        No body sections are fetched. The result always reports possible incompleteness.
        """
        parse_ref(ref)

        def operation(client: Any) -> tuple[list[MailMessage], bool]:
            boxes = self._boxes(client)
            box_id, validity, uid = parse_ref(ref)
            own = next((b for b in boxes if b.mailbox_id == box_id), None)
            if own is None:
                raise mail_error("NOT_FOUND")
            try:
                current = self._select(client, own)
            except CalendarError as exc:
                if exc.code == "MAILBOX_NOT_FOUND":
                    raise mail_error("NOT_FOUND") from None
                raise
            if current != validity:
                raise mail_error("NOT_FOUND")
            target = self._metadata(client, own, validity, [uid], headers=True)
            if not target:
                raise mail_error("NOT_FOUND")
            found = {(own.name, uid): target[0]}
            tokens = thread_ids(target[0].headers, limit=21)
            ids = tokens[:20]
            searched: set[str] = set()
            truncated = len(tokens) > 20
            folders = [
                b for b in boxes if b.role in {"inbox", "sent", "archive"} or b.name == own.name
            ]
            for _ in range(2):
                pending = [i for i in ids if i not in searched]
                if not pending:
                    break
                searched.update(pending)
                clauses = [
                    ["HEADER", h, literal(i.encode("ascii"))]
                    for i in pending
                    for h in ("Message-ID", "References", "In-Reply-To")
                ]
                criteria = clauses[-1]
                for clause in reversed(clauses[:-1]):
                    criteria = ["OR", *clause, *criteria]
                for box in folders:
                    current = self._select(client, box)
                    candidates = sorted(set(self._search_uids(client, criteria)), reverse=True)
                    truncated |= len(candidates) > 100
                    for offset in range(0, min(100, len(candidates)), 50):
                        messages = self._metadata(
                            client, box, current, candidates[offset : offset + 50], headers=True
                        )
                        for msg in messages:
                            tokens = thread_ids(msg.headers, limit=21)
                            if not set(tokens[:20]).intersection(pending):
                                continue
                            found[(box.name, msg.uid)] = msg
                            truncated |= len(tokens) > 20
                            for token in tokens[:20]:
                                if token not in ids:
                                    if len(ids) < 20:
                                        ids.append(token)
                                    else:
                                        truncated = True
            messages = sorted(found.values(), key=lambda m: (oldest(m), m.mailbox.name, m.uid))
            truncated |= len(messages) > limit or bool(set(ids) - searched)
            return messages[:limit], truncated

        return self._read(operation)

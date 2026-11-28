"""Shared bounded read algorithms, used by both IMAP and the offline backend."""

from __future__ import annotations

from datetime import date
from email import policy
from email.parser import BytesHeaderParser
from typing import Any

from imapclient.imapclient import literal

from ..core.errors import CalendarError
from ..core.mail_models import Mailbox, MailMessage, mail_error, message_ref, parse_ref
from ..core.mail_search import SearchFilters, base_subject, oldest, thread_ids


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
        target EXAMINE+FETCH 2; one pass over at most four folders:
        EXAMINE+SEARCH+two FETCH batches = 16. Empty folders skip SEARCH.
        At most 100 candidates/folder, 50 per FETCH, 20 IDs/message.
        Only bounded thread headers and summary metadata are fetched, no bodies.
        When the subject pass finds only the target and it carries reply headers or \\Answered,
        one extra pass searches at most three target IDs across three headers per folder.
        That adds at most 16 commands; results always report possible incompleteness.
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
            linked = set(tokens[:20])
            truncated = len(tokens) > 20
            parsed = BytesHeaderParser(policy=policy.compat32).parsebytes(target[0].headers)
            subject = base_subject(
                getattr(target[0].envelope, "subject", None) or str(parsed.get("Subject", ""))
            )
            if len(subject) >= 3:
                criteria = ["SUBJECT", literal(subject.encode("utf-8"))]
            else:
                # The first References ID is the root; otherwise use Message-ID.
                roots = thread_ids(
                    ("References: " + str(parsed.get("References", "")) + "\r\n\r\n").encode(),
                    limit=1,
                )
                root = roots[0] if roots else next(iter(tokens), None)
                if root is None:
                    return target, truncated
                criteria = ["HEADER", "References", literal(root.encode("ascii"))]
            folders = [
                b for b in boxes if b.role in {"inbox", "sent", "archive"} or b.name == own.name
            ]
            candidates_by_key = {}
            for box in folders:
                current = self._select(client, box)
                if box.total == 0:
                    continue
                candidates = sorted(
                    set(
                        self._search_uids(
                            client, criteria, utf8=len(subject) >= 3 and not subject.isascii()
                        )
                    ),
                    reverse=True,
                )
                truncated |= len(candidates) > 100
                for offset in range(0, min(100, len(candidates)), 50):
                    for msg in self._metadata(
                        client, box, current, candidates[offset : offset + 50], headers=True
                    ):
                        tokens = thread_ids(msg.headers, limit=21)
                        candidates_by_key[(box.name, msg.uid)] = (
                            msg,
                            set(tokens[:20]),
                            len(tokens) > 20,
                        )
            # Revisit candidates locally until no further ID links are discovered.
            # This also connects chains fetched in reverse order or across folders.
            while True:
                added = False
                for key, (msg, ids, overflow) in candidates_by_key.items():
                    if key not in found and linked.intersection(ids):
                        found[key] = msg
                        linked.update(ids)
                        truncated |= overflow
                        added = True
                if not added:
                    break
            if (
                len(subject) >= 3
                and len(found) == 1
                and (
                    parsed.get("In-Reply-To")
                    or parsed.get("References")
                    or "\\Answered" in target[0].flags
                )
            ):
                fallback_ids = thread_ids(target[0].headers, limit=3)
                terms = [
                    ["HEADER", header, literal(token.encode("ascii"))]
                    for token in fallback_ids
                    for header in ("Message-ID", "References", "In-Reply-To")
                ]
                if terms:
                    flat: list[Any] = ["OR"] * (len(terms) - 1)
                    for term in terms:
                        flat.extend(term)
                    for box in folders:
                        current = self._select(client, box)
                        if box.total == 0:
                            continue
                        candidates = sorted(set(self._search_uids(client, flat)), reverse=True)
                        truncated |= len(candidates) > 100
                        for offset in range(0, min(100, len(candidates)), 50):
                            for msg in self._metadata(
                                client, box, current, candidates[offset : offset + 50], headers=True
                            ):
                                ids = thread_ids(msg.headers, limit=21)
                                candidates_by_key[(box.name, msg.uid)] = (
                                    msg,
                                    set(ids[:20]),
                                    len(ids) > 20,
                                )
                    while True:
                        added = False
                        for key, (msg, ids_set, overflow) in candidates_by_key.items():
                            if key not in found and linked.intersection(ids_set):
                                found[key] = msg
                                linked.update(ids_set)
                                truncated |= overflow
                                added = True
                        if not added:
                            break
            messages = sorted(found.values(), key=lambda m: (oldest(m), m.mailbox.name, m.uid))
            truncated |= len(messages) > limit
            return messages[:limit], truncated

        return self._read(operation)

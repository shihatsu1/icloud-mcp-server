#!/usr/bin/env python3
"""Owner-run, read-only check of the mail read tools against real iCloud.

Prints counts and error codes only: never addresses, subjects, bodies, attachment or folder names.
"""

from __future__ import annotations

import re
import sys
import time
from collections import Counter

from icloud_mcp_server.backends.imap_backend import ImapBackend
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_html import INCOMPLETE_REASONS, html_to_text
from icloud_mcp_server.core.mail_models import BODY_CAP
from icloud_mcp_server.core.mail_parse import decode_bytes, decoded
from icloud_mcp_server.core.mail_service import MailService
from icloud_mcp_server.secrets import load_mail_credentials

PAGES = 4  # newest 200 messages of each role
OPEN = 25  # of those, how many to open in full
ROLES = ("inbox", "sent")


def step2(service: MailService, rows: list[dict], opened: list[dict], errors: Counter[str]) -> None:
    """Only print fixed labels and booleans/counts/durations; derived terms stay local."""

    def check(label, action, *, expectation=None):
        started = time.monotonic()
        try:
            counts = action()
            if expectation is not None and counts is False:
                errors[f"{label} semantic_check_failed"] += 1
            if expectation is not None:
                counts = f"{expectation}={counts}"
            print(f"{label}: {counts} duration_ms={int((time.monotonic() - started) * 1000)}")
        except CalendarError as exc:
            errors[f"{label} {exc.code}"] += 1
            print(
                f"{label}: completed=False duration_ms={int((time.monotonic() - started) * 1000)}"
            )

    def search_status(ref, filters):
        cursor = None
        any_results = False
        for _ in range(PAGES):
            page = service.search_messages(limit=50, cursor=cursor, **filters)
            any_results |= bool(page["messages"])
            if any(r["message_ref"] == ref for r in page["messages"]):
                return True, any_results
            cursor = page["next_cursor"]
            if not cursor:
                break
        return False, any_results

    def found(ref, filters):
        return search_status(ref, filters)[0]

    if rows and rows[0]["untrusted"]["from"].get("address"):
        address = rows[0]["untrusted"]["from"]["address"]
        check(
            "from_search",
            lambda: found(rows[0]["message_ref"], {"from": address}),
            expectation="found",
        )
    else:
        print("from_search: candidate=False duration_ms=0")
    for label, pattern in (
        ("japanese_subject", r"[\u3040-\u30ff\u3400-\u9fff]{2,8}"),
        ("ascii_subject", r"\b[A-Za-z]{2,}\b"),
    ):
        candidate = next(
            (
                (r, re.search(pattern, r["untrusted"]["subject"] or ""))
                for r in rows
                if re.search(pattern, r["untrusted"]["subject"] or "")
            ),
            None,
        )
        if candidate:
            row, match = candidate
            term = match.group()[:8]
            check(
                label,
                lambda row=row, term=term: found(row["message_ref"], {"subject": term}),
                expectation="found",
            )
        else:
            print(f"{label}: candidate=False duration_ms=0")

    def text_search():
        tried = matched = any_results = 0
        for msg in opened[:5]:
            words = re.findall(r"\b[A-Za-z]{5,20}\b", msg["untrusted"]["body"])
            if not words:
                continue
            term = max(words, key=len)
            tried += 1
            matched_message, nonempty = search_status(msg["message_ref"], {"text": term})
            matched += matched_message
            any_results += nonempty
        if tried and not matched:
            errors["text_search semantic_check_failed"] += 1
        return f"tried={tried} found={matched} any_results={any_results}"

    check("text_search", text_search)
    candidates = [r for r in rows if r.get("answered")]
    candidates += [m for m in opened if m["untrusted"].get("in_reply_to")]
    candidates += rows
    refs = list(dict.fromkeys(m["message_ref"] for m in candidates))[:3]
    for index, ref in enumerate(refs, 1):
        check(
            "thread",
            lambda ref=ref, index=index: (
                f"candidate={index} members={len(service.get_thread(ref)['messages'])}"
            ),
        )
    if not refs:
        print("thread: candidate=False duration_ms=0")

    def overview():
        result = service.inbox_overview()
        if result["unread_total"] == 0:
            return "no unread mail"
        return f"unread_total={result['unread_total']} scanned={result['scanned']} senders={len(result['senders'])} truncated={result['truncated']}"

    check("overview", overview)

    attachment_rows = []

    def attachments():
        page = service.search_messages(has_attachments=True)
        attachment_rows.extend(page["messages"])
        return f"returned={len(attachment_rows)}"

    check("attachment_filter", attachments)

    def verify_attachments():
        actual = [service.get_message(r["message_ref"])["attachments"] for r in attachment_rows[:5]]
        valid = all(bool(a) for a in actual)
        if not valid:
            errors["attachment_filter semantic_check_failed"] += 1
        return f"checked={len(actual)} all_have_attachments={valid}"

    check("attachment_verification", verify_attachments)


def run(service: MailService) -> int:
    errors: Counter[str] = Counter()
    boxes = service.list_mailboxes()
    print(
        f"mailboxes={len(boxes['mailboxes'])} "
        f"roles={sum(bool(b['role']) for b in boxes['mailboxes'])} "
        f"moves_supported={boxes['moves_supported']}"
    )
    for role in ROLES:
        rows: list[dict] = []
        cursor = None
        try:
            for _ in range(PAGES):
                page = service.search_messages(role, 50, cursor)
                rows += page["messages"]
                cursor = page["next_cursor"]
                if not cursor:
                    break
        except CalendarError as exc:
            errors[f"{role} search {exc.code}"] += 1
        refs = [r["message_ref"] for r in rows]
        print(
            f"{role}: listed={len(rows)} unique={len(set(refs))} "
            f"with_attachments={sum(r['has_attachments'] for r in rows)} "
            f"too_large_structure={sum(r['structure_too_large'] for r in rows)} "
            f"no_date={sum(not r['received'] for r in rows)} "
            f"no_sender={sum(not r['untrusted']['from'] for r in rows)} "
            f"no_subject={sum(not r['untrusted']['subject'] for r in rows)}"
        )
        flags: Counter[str] = Counter()
        opened: list[dict] = []
        reasons: Counter[str] = Counter()
        for ref in refs[:OPEN]:
            try:
                msg = service.get_message(ref)
                raw = service.backend.get_message(ref)
                message_reasons: set[str] = set()
                for part in raw.parts:
                    if (
                        part.content_type == "text/html"
                        and not part.attachment
                        and part.content is not None
                    ):
                        html = decode_bytes(decoded(part, BODY_CAP), part.charset)
                        message_reasons.update(html_to_text(html).incomplete_reasons)
                reasons.update(message_reasons)
            except CalendarError as exc:
                errors[f"{role} get_message {exc.code}"] += 1
                continue
            opened.append(msg)
            flags["opened"] += 1
            flags["empty_body"] += not msg["untrusted"]["body"].strip()
            for key in (
                "body_truncated",
                "hidden_content_removed",
                "hidden_check_incomplete",
                "parts_differ",
                "headers_truncated",
            ):
                flags[key] += bool(msg.get(key))
            for item in msg["attachments"]:
                flags["attachments"] += 1
                flags["risky"] += bool(item["risk"])
                if item["text_available"]:
                    try:
                        service.get_attachment_text(ref, item["attachment_id"])
                        flags["attachment_text_read"] += 1
                    except CalendarError as exc:
                        errors[f"{role} attachment {exc.code}"] += 1
        print(f"{role} opened: {dict(sorted(flags.items()))}")
        for reason in sorted(INCOMPLETE_REASONS):
            print(f"{role} incomplete_reason {reason}={reasons[reason]}")
        if role == "inbox":
            step2(service, rows, opened, errors)
        # Reading must not change read status.
        try:
            after = service.search_messages(role, min(50, max(1, len(refs[:OPEN]))), None)[
                "messages"
            ]
            before = {r["message_ref"]: r["unread"] for r in rows}
            changed = sum(
                r["message_ref"] in before and r["unread"] != before[r["message_ref"]]
                for r in after
            )
            print(f"{role}: read status changed by this check={changed}")
        except CalendarError as exc:
            errors[f"{role} recheck {exc.code}"] += 1
    print(f"errors: {dict(errors) or 'none'}")
    return 1 if errors else 0


def main() -> int:
    try:
        creds = load_mail_credentials()
        service = MailService(ImapBackend(creds), MailSettings(mail_log=False))
        return run(service)
    except CalendarError as exc:
        print(f"failed: {exc.code}")
    except Exception as exc:  # noqa: BLE001 - class name only, never server or message text
        print(f"failed: {type(exc).__name__}")
    return 1


if __name__ == "__main__":
    sys.exit(main())

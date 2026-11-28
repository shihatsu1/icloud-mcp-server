#!/usr/bin/env python3
"""Owner-run, read-only check of the mail read tools against real iCloud.

Prints counts and error codes only: never addresses, subjects, bodies, attachment or folder names.
"""

from __future__ import annotations

import sys
from collections import Counter

from icloud_mcp_server.backends.imap_backend import ImapBackend
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_service import MailService
from icloud_mcp_server.secrets import load_mail_credentials

PAGES = 4  # newest 200 messages of each role
OPEN = 25  # of those, how many to open in full
ROLES = ("inbox", "sent")


def run(service: MailService) -> int:
    errors: Counter[str] = Counter()
    boxes = service.list_mailboxes()
    print(
        f"mailboxes={len(boxes['mailboxes'])} "
        f"roles={sorted(b['role'] for b in boxes['mailboxes'] if b['role'])} "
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
        for ref in refs[:OPEN]:
            try:
                msg = service.get_message(ref)
            except CalendarError as exc:
                errors[f"{role} get_message {exc.code}"] += 1
                continue
            flags["opened"] += 1
            flags["empty_body"] += not msg["untrusted"]["body"].strip()
            for key in (
                "body_truncated", "hidden_content_removed", "hidden_check_incomplete",
                "parts_differ", "headers_truncated",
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
        # Reading must not change read status.
        try:
            after = service.search_messages(role, min(50, max(1, len(refs[:OPEN]))), None)["messages"]
            before = {r["message_ref"]: r["unread"] for r in rows}
            changed = sum(r["message_ref"] in before and r["unread"] != before[r["message_ref"]] for r in after)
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

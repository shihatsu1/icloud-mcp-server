#!/usr/bin/env python3
"""Owner-run organising check. Disabled before application/credential imports.

Never send, retry, delete folders, or remove anything from Trash. On failure leave
all copies in place and report the possible locations as booleans.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

LEDGER = Path(__file__).resolve().parents[1] / "tests/integration/.mail_ledger.jsonl"


def run(service: Any, primary: str, *, ledger: Path = LEDGER) -> int:
    import json
    import secrets
    import time
    from email.parser import BytesParser

    from icloud_mcp_server.backends.mail_mutations import stored_as_sent
    from icloud_mcp_server.core.errors import CalendarError

    stage = "setup"
    possible = {"drafts"}
    started = time.monotonic()
    backend = service.backend
    principal = "smoke-organize"
    try:
        if os.environ.get("ICLOUD_TEST_WRITES") != "yes":
            print("enabled=False")
            return 0
        if service.settings.mail_from_addresses != (primary,):
            raise CalendarError("PRIMARY_ONLY", "Primary test address required.")
        boxes = backend.list_mailboxes()
        for role in ("drafts", "archive", "trash"):
            if len([b for b in boxes if b.role == role]) != 1:
                raise CalendarError("MAILBOX_NOT_FOUND", "Test role unavailable.")
        tests = [b for b in boxes if b.name == "TEST"]
        if not tests:
            stage = "create_folder"
            p = service.preview_create_mailbox("TEST", principal=principal)
            result = service.confirm_change(p["confirm_token"], principal)
            if result["result"] != "applied":
                raise CalendarError("OUTCOME_UNKNOWN", "Folder creation uncertain; do not retry.")
            tests = [b for b in backend.list_mailboxes() if b.name == "TEST"]
        if len(tests) != 1:
            raise CalendarError("MAILBOX_NOT_FOUND", "Test folder unavailable.")
        test_id = tests[0].mailbox_id
        stage = "append"
        p = service.preview_create_draft(
            to=[primary],
            from_address=primary,
            subject="icmcp-test " + secrets.token_hex(12),
            body_text="icmcp-test organising",
            principal=principal,
        )
        change = service.store._pending[p["confirm_token"]][0]
        raw, mid = change.payload["raw"], change.payload["message_id"]
        # Commit identity before the first APPEND, including on interruption.
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"operation_id": change.operation_id, "message_id": mid}) + "\n")
            f.flush()
            os.fsync(f.fileno())
        result = service.confirm_change(p["confirm_token"], principal)
        if result["result"] != "applied" or not result["message_ref"]:
            raise CalendarError("OUTCOME_UNKNOWN", "Test append uncertain; do not retry.")
        ref = result["message_ref"]

        def identity() -> tuple[str, ...]:
            content, flags = backend.read_raw(ref)
            if str(
                BytesParser().parsebytes(content).get("Message-ID", "")
            ) != mid or not stored_as_sent(content, raw):
                raise CalendarError("MESSAGE_CHANGED", "Test identity changed.")
            return flags

        actions = [
            ("move_test", "move", test_id, "test"),
            ("read_false", "read", False, "test"),
            ("read_true", "read", True, "test"),
            ("flag_true", "flag", True, "test"),
            ("flag_false", "flag", False, "test"),
            ("move_archive", "move", "archive", "archive"),
            ("move_trash", "move", "trash", "trash"),
        ]
        for stage, action, value, location in actions:
            identity()  # only this run's sealed Message-ID and MIME may be touched
            old_ref = ref
            if action == "move":
                p = service.preview_move_message(ref, value, principal=principal)
                possible.add(location)
            elif action == "read":
                p = service.preview_set_read(ref, value, principal=principal)
            else:
                p = service.preview_set_flag(ref, value, principal=principal)
            result = service.confirm_change(p["confirm_token"], principal)
            if result["result"] != "applied":
                raise CalendarError("OUTCOME_UNKNOWN", "Test change uncertain; do not retry.")
            if action == "move":
                if not result["message_ref"]:
                    raise CalendarError("OUTCOME_UNKNOWN", "Destination reference unavailable.")
                ref = result["message_ref"]
                try:
                    backend.inspect_message(old_ref)
                except CalendarError as exc:
                    if exc.code != "NOT_FOUND":
                        raise
                else:
                    raise CalendarError("OUTCOME_UNKNOWN", "Test source remains.")
                possible = {location}
            flags = identity()
            if (
                action in {"read", "flag"}
                and (("\\Seen" if action == "read" else "\\Flagged") in flags) != value
            ):
                raise CalendarError("OUTCOME_UNKNOWN", "Flag verification failed.")
            print(f"{stage}: verified=True")
        print(f"complete=True duration_ms={int((time.monotonic() - started) * 1000)}")
        return 0
    except CalendarError as exc:
        print(f"{stage}: verified=False error_code={exc.code} do_not_retry=True")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - never expose wire or message text
        print(f"{stage}: verified=False error_code=CHECK_FAILED do_not_retry=True")
    for location in ("drafts", "test", "archive", "trash"):
        print(f"may_be_in_{location}={location in possible}")
    return 1


def main() -> int:
    if os.environ.get("ICLOUD_TEST_WRITES") != "yes":
        print("enabled=False")
        return 0
    backend = None
    try:
        from dataclasses import replace

        from icloud_mcp_server.backends.imap_backend import ImapBackend
        from icloud_mcp_server.config import MailSettings
        from icloud_mcp_server.core.mail_service import MailService
        from icloud_mcp_server.secrets import load_mail_credentials

        credentials = load_mail_credentials()
        settings = replace(
            MailSettings.from_env(),
            allow_mail_writes=True,
            allow_mail_send=False,
            mail_from_addresses=(credentials.address,),
        )
        backend = ImapBackend(credentials, allow_writes=True)
        return run(MailService(backend, settings), credentials.address)
    except (Exception, KeyboardInterrupt):  # noqa: BLE001
        print("error_code=SETUP_FAILED")
        return 1
    finally:
        if backend is not None:
            backend._disconnect()


if __name__ == "__main__":
    sys.exit(main())

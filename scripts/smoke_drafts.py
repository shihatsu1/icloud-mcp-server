#!/usr/bin/env python3
"""Owner-run, opt-in real draft check. Never run automatically.

Only this run's fixed Message-IDs may be moved. The ledger is durable before
confirmation submits APPEND. Prints fixed labels, booleans/counts/timings/codes.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import time
from dataclasses import replace
from email.parser import BytesParser
from pathlib import Path
from typing import Any

from imapclient.imapclient import literal

from icloud_mcp_server.backends.imap_backend import ImapBackend, resolve
from icloud_mcp_server.backends.mail_mutations import stored_as_sent
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_models import message_ref
from icloud_mcp_server.core.mail_service import MailService
from icloud_mcp_server.secrets import load_mail_credentials

LEDGER = Path(__file__).resolve().parents[1] / "tests/integration/.mail_ledger.jsonl"


def main() -> int:
    if os.environ.get("ICLOUD_TEST_WRITES") != "yes":
        print("enabled=False")
        return 0
    planned: list[tuple[bytes, str, str]] = []
    failures = 0
    uncertain_cleanup: set[str] = set()
    backend: ImapBackend | None = None
    initial: dict[str, int] = {}
    try:
        settings = replace(MailSettings.from_env(), allow_mail_writes=True)
        credentials = load_mail_credentials()
        # The primary, rather than an alias, is the sole test recipient and sender.
        primary = credentials.address
        settings = replace(settings, mail_from_addresses=(primary,))
        backend = ImapBackend(credentials, allow_writes=True)
        service = MailService(backend, settings)
        boxes = backend.list_mailboxes()
        for role in ("drafts", "trash"):
            matches = [b for b in boxes if b.role == role]
            if len(matches) != 1:
                raise CalendarError("MAILBOX_NOT_FOUND", "Required role unavailable.")
            initial[role] = matches[0].total
        print(f"moves_supported={backend.moves_supported}")
        if not backend.moves_supported:
            raise CalendarError("MOVE_UNSUPPORTED", "Safe cleanup unavailable.")
        subject = "icmcp-test " + secrets.token_hex(12)

        def sent_check() -> None:
            started = time.monotonic()
            mailed, complete = backend.sent_before(primary)
            print(
                f"sent_check: found={mailed} complete={complete} duration_ms={int((time.monotonic() - started) * 1000)}"
            )

        def confirm(preview: dict[str, Any]) -> dict[str, Any]:
            change = service.store._pending[preview["confirm_token"]][0]
            raw = change.payload["raw"]
            mid = change.payload["message_id"]
            planned.append((raw, mid, change.calendar_id))
            LEDGER.parent.mkdir(parents=True, exist_ok=True)
            with LEDGER.open("a", encoding="utf-8") as ledger:
                ledger.write(
                    json.dumps({"operation_id": change.operation_id, "message_id": mid}) + "\n"
                )
                ledger.flush()
                os.fsync(ledger.fileno())
            if change.action == "update_draft":
                # Confirm may COPY before returning (or being interrupted).
                uncertain_cleanup.add(planned[0][1])
            result = service.confirm_change(preview["confirm_token"], "smoke-drafts")
            if result["result"] == "unknown":
                result = service.confirm_change(
                    preview["confirm_token"], "smoke-drafts"
                )  # reads only
            print(f"appenduid_returned={backend.last_appenduid}")
            return result

        sent_check()  # one independent Sent search for this preview's sole (own) recipient
        started = time.monotonic()
        first = confirm(
            service.preview_create_draft(
                to=[primary],
                from_address=primary,
                subject=subject,
                body_text="icmcp-test draft",
                principal="smoke-drafts",
            )
        )
        print(
            f"create: applied={first['result'] == 'applied'} unknown={first['result'] == 'unknown'} duration_ms={int((time.monotonic() - started) * 1000)}"
        )
        if first["result"] != "applied":
            raise CalendarError("OUTCOME_UNKNOWN", "Test draft save not verified.")
        sent_check()
        started = time.monotonic()
        second = confirm(
            service.preview_update_draft(
                first["message_ref"], body_text="icmcp-test updated draft", principal="smoke-drafts"
            )
        )
        print(
            f"update: applied={second['result'] == 'applied'} unknown={second['result'] == 'unknown'} duration_ms={int((time.monotonic() - started) * 1000)}"
        )
        print(f"copyuid_returned={backend.last_copyuid}")
        if second["detail"] == ["Old draft moved to Trash."]:
            uncertain_cleanup.discard(planned[0][1])
        if second["result"] != "applied":
            raise CalendarError("OUTCOME_UNKNOWN", "Test update not verified.")
        try:
            backend.read_raw(first["message_ref"])
            old_gone = False
        except CalendarError as exc:
            if exc.code != "NOT_FOUND":
                raise
            old_gone = True
        # Find only this run's old ID in Trash; use EXAMINE and BODY.PEEK.
        old_raw, old_mid, _ = planned[0]

        def old_in_trash(client: Any) -> bool:
            trash = resolve(backend._boxes(client), "trash")
            validity = backend._select(client, trash)
            uids = client.search(["HEADER", "Message-ID", literal(old_mid.encode("ascii"))])
            return len(uids) == 1 and stored_as_sent(
                backend._raw_read(client, message_ref(trash.mailbox_id, validity, uids[0]))[0],
                old_raw,
            )

        in_trash = backend._read(old_in_trash)
        print(f"old_left_drafts={old_gone} old_in_trash={in_trash}")
        if not old_gone or not in_trash:
            failures += 1
    except CalendarError as exc:
        print(f"error_code={exc.code}")
        failures += 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - report interrupts without retrying
        print("error_code=CHECK_FAILED")
        failures += 1
    finally:
        remaining = 0
        if backend is not None:
            for raw, mid, box_id in planned:
                started = time.monotonic()
                try:
                    if mid in uncertain_cleanup:
                        raise CalendarError("OUTCOME_UNKNOWN", "Old cleanup must not be retried.")

                    def locate(
                        client: Any, box_id: str = box_id, mid: str = mid, raw: bytes = raw
                    ) -> str | None:
                        box = resolve(backend._boxes(client), "drafts")
                        if box.mailbox_id != box_id:
                            raise CalendarError("MESSAGE_CHANGED", "Drafts role changed.")
                        validity = backend._select(client, box)
                        uids = client.search(["HEADER", "Message-ID", literal(mid.encode("ascii"))])
                        if not uids:
                            return None
                        if len(uids) != 1:
                            raise CalendarError("OUTCOME_UNKNOWN", "Ambiguous test identity.")
                        candidate = message_ref(box.mailbox_id, validity, uids[0])
                        if not stored_as_sent(backend._raw_read(client, candidate)[0], raw):
                            raise CalendarError("MESSAGE_CHANGED", "Test content changed.")
                        return candidate

                    ref = backend._read(locate)
                    if ref:
                        content, flags = backend.read_raw(ref)
                        if str(
                            BytesParser().parsebytes(content).get("Message-ID", "")
                        ) != mid or not stored_as_sent(content, raw):
                            raise CalendarError("MESSAGE_CHANGED", "Cleanup identity mismatch.")
                        backend.safe_move(
                            ref,
                            "trash",
                            expected_hash=hashlib.sha256(content).hexdigest(),
                            expected_flags=sorted(flags),
                        )
                        if backend.find_appended(raw, box_id):
                            raise CalendarError("OUTCOME_UNKNOWN", "Test draft remains.")
                    print(
                        f"cleanup: complete=True duration_ms={int((time.monotonic() - started) * 1000)}"
                    )
                except Exception:  # noqa: BLE001 - conservative count; cleanup never retries writes
                    remaining += 1
                    failures += 1
                    print("cleanup: complete=False error_code=CLEANUP_FAILED")
            try:
                final = {b.role: b.total for b in backend.list_mailboxes() if b.role in initial}
                print(
                    f"drafts_count_difference={final['drafts'] - initial['drafts']} trash_count_difference={final['trash'] - initial['trash']}"
                )
                print(
                    f"appenduid_returned={backend.last_appenduid} copyuid_returned={backend.last_copyuid}"
                )
            except Exception:  # noqa: BLE001
                failures += 1
                print("error_code=COUNTS_UNAVAILABLE")
            backend._disconnect()
        print(f"test_drafts_may_remain={remaining} failures={failures}")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())

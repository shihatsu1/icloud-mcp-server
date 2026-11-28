#!/usr/bin/env python3
"""Owner-run, one-email SMTP check. Never run automatically.

ICLOUD_TEST_SEND=yes is required before application imports or credentials. The
sole recipient and sender must equal ICLOUD_MAIL_ADDRESS at each send boundary.
The durable file ledger enforces rolling limits across runs. No write is retried.
"""
from __future__ import annotations

import os
import queue
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

LEDGER = Path(__file__).resolve().parents[1] / 'tests/integration/.send_ledger.json'
PRINCIPAL = 'smoke-send'


def _require_primary(primary: str, sender: str, to: list[str], cc: list[str], bcc: list[str]) -> None:
    from icloud_mcp_server.core.errors import CalendarError
    if (not primary or primary != os.environ.get('ICLOUD_MAIL_ADDRESS', '').strip()
            or sender != primary or to != [primary] or cc or bcc):
        raise CalendarError('PRIMARY_ONLY', 'The smoke test sends only to its primary address.')


class PrimaryOnlyTransport:
    """A second, independent gate at the actual SMTP submission boundary."""
    def __init__(self, smtp: Any, primary: str) -> None:
        self.smtp, self.primary = smtp, primary
        self.called = False

    def submit(self, sender: str, recipients: list[str], raw: bytes) -> Any:
        from icloud_mcp_server.core.errors import CalendarError
        _require_primary(self.primary, sender, recipients, [], [])
        if self.called:
            raise CalendarError('ALREADY_SENT', 'This smoke run permits only one submission.')
        self.called = True  # Set before delegation, including disconnects and interrupts.
        return self.smtp.submit(sender, recipients, raw)


def _observe(backend: Any, mid: str, draft_ref: str) -> tuple[int, int, bool]:
    """Exact Message-ID counts using EXAMINE and bounded BODY.PEEK headers only."""
    from email import policy
    from email.parser import BytesParser

    from imapclient.imapclient import literal

    from icloud_mcp_server.backends.imap_backend import resolve
    from icloud_mcp_server.core.errors import CalendarError
    from icloud_mcp_server.core.mail_models import parse_ref

    def read(client: Any) -> tuple[int, int, bool]:
        boxes = backend._boxes(client)
        counts = {}
        draft_left = False
        for role in ('inbox', 'sent', 'drafts'):
            box = resolve(boxes, role)
            validity = backend._select(client, box)  # readonly=True (EXAMINE)
            if role == 'drafts':
                old_box, old_validity, old_uid = parse_ref(draft_ref)
                if box.mailbox_id != old_box or validity != old_validity:
                    raise CalendarError('MESSAGE_CHANGED', 'Draft identity changed.')
                rows = client.fetch([old_uid], ['UID'])
                draft_left = old_uid not in rows
                continue
            matches = client.search(['HEADER', 'Message-ID', literal(mid.encode('ascii'))])
            if len(matches) > 50:
                raise CalendarError('TOO_LARGE', 'The test identity is ambiguous.')
            count = 0
            for uid in matches:
                header = backend._peek(client, uid, 'HEADER.FIELDS (MESSAGE-ID)', 65536)
                parsed = BytesParser(policy=policy.default).parsebytes(header, headersonly=True)
                if str(parsed.get('Message-ID', '')).strip() == mid:
                    count += 1
            counts[role] = count
        return counts['inbox'], counts['sent'], draft_left

    return backend._read(read)


def _poll(observe: Any, mid: str, draft_ref: str, seconds: float) -> tuple[int, int, bool, bool]:
    """Bound the owner's wait even if a read-only IMAP request is slow.

    A daemon worker does only reads. On timeout the process exits without waiting
    for a stalled read; there are no cleanup writes or reconnect-and-send paths.
    """
    results: queue.Queue[tuple[int, int, bool] | None] = queue.Queue()
    stop = threading.Event()
    def worker() -> None:
        try:
            while not stop.is_set():
                observation = observe(mid, draft_ref)
                results.put(observation)
                if observation[0] and observation[1]:
                    return
                stop.wait(2)
        except Exception:  # noqa: BLE001 -- only fixed status leaves the worker.
            results.put(None)
    thread = threading.Thread(target=worker, daemon=True)
    started = time.monotonic()
    thread.start()
    last = (0, 0, False)
    complete = False
    try:
        while time.monotonic() - started < seconds:
            try:
                value = results.get(timeout=max(0.001, seconds - (time.monotonic() - started)))
            except queue.Empty:
                break
            if value is None:
                return *last, False
            last, complete = value, True
            if last[0] and last[1]:
                break
    finally:
        stop.set()
    return *last, complete


def run(service: Any, primary: str, *, observe: Any = None, wait_seconds: float = 60) -> int:
    if os.environ.get('ICLOUD_TEST_SEND') != 'yes':
        print('enabled=False')
        return 0
    from icloud_mcp_server.core.errors import CalendarError
    from icloud_mcp_server.core.mail_pending import inspect_token

    transport = PrimaryOnlyTransport(service.smtp, primary)
    service.smtp = transport
    started = time.monotonic()
    try:
        if service.settings.mail_sent_copy != 'none':
            raise CalendarError('INVALID_INPUT', 'The smoke check never appends a Sent copy.')
        _require_primary(primary, primary, [primary], [], [])
        preview = service.preview_create_draft(to=[primary], from_address=primary,
            subject='icmcp-test ' + secrets.token_hex(12), body_text='icmcp-test send', principal=PRINCIPAL)
        draft_preview = preview['preview']
        _require_primary(primary, draft_preview['from'], draft_preview['to'], draft_preview['cc'], draft_preview['bcc'])
        saved = service.confirm_change(preview['confirm_token'], PRINCIPAL)
        if saved['result'] != 'applied':
            print('accepted=False error_code=DRAFT_NOT_SAVED')
            if saved['result'] == 'unknown':
                print('do_not_retry=True')
            return 1
        draft_ref = saved['message_ref']
        preview = service.preview_send_draft(draft_ref, principal=PRINCIPAL)
        fields = preview['preview']
        _require_primary(primary, fields['from'], fields['to'], fields['cc'], fields['bcc'])
        sealed = inspect_token(service.store, preview['confirm_token'], PRINCIPAL, sending=True)
        result = service.confirm_send(preview['confirm_token'], to=fields['to'], cc=fields['cc'],
            bcc=fields['bcc'], subject=fields['subject'], confirm_new_addresses=fields['needs_confirmation'],
            principal=PRINCIPAL)
        accepted = result['result'] == 'applied'
        print(f'accepted={accepted} duration_ms={int((time.monotonic() - started) * 1000)}')
        if result['result'] == 'unknown':
            print('do_not_retry=True')
            return 1
        if not accepted:
            print('error_code=' + result.get('code', 'SEND_REJECTED'))
            return 1

        duplicate = False
        try:
            # A fresh send preview must hit the same durable claim. If cleanup
            # moved the source, use its sealed hashes: its old ref no longer exists.
            service.preview_send_draft(draft_ref, principal=PRINCIPAL)
        except CalendarError as exc:
            if exc.code == 'ALREADY_SENT':
                duplicate = True
            elif exc.code == 'NOT_FOUND':
                try:
                    service.send_ledger.check(sealed.payload['content_key'], sealed.payload['message_id_key'])
                except CalendarError as ledger_error:
                    if ledger_error.code != 'ALREADY_SENT':
                        raise
                    duplicate = True
                    print('duplicate_checked_in_ledger=True')
            else:
                raise
        print(f'duplicate_refused={duplicate} error_code={"ALREADY_SENT" if duplicate else "CHECK_FAILED"}')
        inbox, sent_count, left, checked = _poll(
            observe or (lambda mid, ref: _observe(service.backend, mid, ref)),
            sealed.payload['message_id'], draft_ref, min(max(wait_seconds, 0.001), 60))
        print(f'arrived_in_inbox={bool(inbox)} appeared_in_sent_count={sent_count} draft_left_drafts={left} poll_complete={checked}')
        print(f'submissions_count={int(transport.called)} duration_ms={int((time.monotonic() - started) * 1000)}')
        return int(not (duplicate and checked and inbox))
    except CalendarError as exc:
        print(f'error_code={exc.code}')
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 -- never expose protocol or credential text.
        print('error_code=CHECK_FAILED')
        if transport.called:
            print('do_not_retry=True')
    return 1


def main() -> int:
    if os.environ.get('ICLOUD_TEST_SEND') != 'yes':
        print('enabled=False')
        return 0
    # No application or credential imports are reachable without the owner opt-in.
    from icloud_mcp_server.backends.imap_backend import ImapBackend
    from icloud_mcp_server.backends.smtp_backend import SMTPBackend
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.errors import CalendarError
    from icloud_mcp_server.core.mail_compose import address
    from icloud_mcp_server.core.mail_service import MailService
    from icloud_mcp_server.core.send_ledger import FileSendLedger
    from icloud_mcp_server.secrets import load_mail_credentials

    try:
        primary = address(os.environ.get('ICLOUD_MAIL_ADDRESS', '').strip())
        _require_primary(primary, primary, [primary], [], [])
        # Check durable quota availability before opening any mail connection.
        ledger = FileSendLedger(str(LEDGER))
        remaining = ledger.check('0' * 64, '0' * 64)
        if not remaining['this_hour'] or not remaining['today']:
            raise CalendarError('RATE_LIMITED', 'The rolling send limit has been reached.')
        credentials = load_mail_credentials()
        if credentials.address != primary:
            raise CalendarError('PRIMARY_ONLY', 'Primary credential address mismatch.')
        settings = MailSettings(mail_from_addresses=(primary,), mail_log=False,
            allow_mail_writes=True, allow_mail_send=True, mail_sent_copy='none',
            mail_send_store='file:' + str(LEDGER))
        service = MailService(ImapBackend(credentials, allow_writes=True), settings,
            smtp=SMTPBackend(primary, credentials.password), send_ledger=ledger)
        return run(service, primary)
    except CalendarError as exc:
        print(f'error_code={exc.code}')
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 -- fixed code only, no retry.
        print('error_code=CHECK_FAILED')
    return 1


if __name__ == '__main__':
    sys.exit(main())

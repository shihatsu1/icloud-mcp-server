"""Offline safety checks for durable send claims."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.send_ledger import (
    FileSendLedger,
    MemorySendLedger,
    content_key,
    ledger_from_env,
    message_id_key,
)

A = 'a' * 64
B = 'b' * 64


def code(call, expected):
    with pytest.raises(CalendarError) as caught:
        call()
    assert caught.value.code == expected


def test_canonical_content_ignores_order_line_endings_and_final_newlines():
    args = ('me@example.com', ['b@example.com', 'a@example.com'], [], [], 'subject')
    assert content_key(*args, 'body\r\nnext\n\n') == content_key(
        args[0], list(reversed(args[1])), [], [], args[4], 'body\nnext')
    assert content_key(*args, 'body') != content_key(*args, 'body', ['c' * 64])


def test_file_restart_and_unknown_claim(tmp_path):
    path = str(tmp_path / 'ledger.json')
    first = FileSendLedger(path)
    claim = first.reserve(A, B, 1)
    code(lambda: FileSendLedger(path).reserve(A, B, 1), 'SEND_UNKNOWN_PENDING')
    first.settle(claim, 'applied')
    code(lambda: FileSendLedger(path).check(A, B), 'ALREADY_SENT')
    data = json.loads((tmp_path / 'ledger.json').read_text())
    assert 'example.com' not in json.dumps(data)


def test_not_applied_releases_only_its_own_reservation():
    ledger = MemorySendLedger()
    claim = ledger.reserve(A, B, 1)
    ledger.settle(claim, 'not_applied')
    assert ledger.check(A, B) == {'this_hour': 5, 'today': 20}
    second = ledger.reserve(A, B, 1)
    ledger.settle(second, 'applied')
    code(lambda: ledger.settle(second, 'not_applied'), 'SEND_STORE_UNAVAILABLE')


def test_unknown_counts_limits_and_expiry():
    now = [1000000.0]
    ledger = MemorySendLedger(now=lambda: now[0])
    for i in range(5):
        claim = ledger.reserve(f'{i:064x}', f'{i+100:064x}', 1)
        ledger.settle(claim, 'unknown')
    code(lambda: ledger.reserve(A, B, 1), 'RATE_LIMITED')
    now[0] += 3601
    assert ledger.check(A, B)['this_hour'] == 5
    code(lambda: ledger.reserve('0' * 64, f'{100:064x}', 1), 'SEND_UNKNOWN_PENDING')
    now[0] += 86400
    ledger.reserve('0' * 64, f'{100:064x}', 1)


def test_daily_limit():
    now = [1000000.0]
    ledger = MemorySendLedger(now=lambda: now[0])
    for batch in range(4):
        for offset in range(5):
            i = batch * 5 + offset
            ledger.settle(ledger.reserve(f'{i:064x}', f'{100+i:064x}', 1), 'applied')
        now[0] += 3601
    code(lambda: ledger.reserve(A, B, 1), 'RATE_LIMITED')


def test_recipient_limit_and_message_id_claim():
    ledger = MemorySendLedger()
    code(lambda: ledger.reserve(A, B, 11), 'TOO_MANY_RECIPIENTS')
    ledger.reserve(A, B, 10)
    code(lambda: ledger.reserve('c' * 64, B, 1), 'SEND_UNKNOWN_PENDING')
    assert message_id_key('<id@example.com>') != '<id@example.com>'


def test_atomic_across_file_instances(tmp_path):
    path = str(tmp_path / 'ledger.json')
    def reserve(_):
        try:
            return FileSendLedger(path).reserve(A, B, 1)
        except CalendarError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(reserve, range(20)))
    assert results.count('SEND_UNKNOWN_PENDING') == 19


@pytest.mark.parametrize('data', ['', '{}', '{"version":1,"claims":[]}', '{"version":1,"claims":{"bad":{}}}', 'not json'])
def test_corrupt_store_fails_closed(tmp_path, data):
    path = tmp_path / 'ledger.json'
    path.write_text(data)
    code(lambda: FileSendLedger(str(path)).reserve(A, B, 1), 'SEND_STORE_UNAVAILABLE')


def test_unreadable_path_fails_closed(tmp_path):
    code(lambda: FileSendLedger(str(tmp_path)).reserve(A, B, 1), 'SEND_STORE_UNAVAILABLE')


def test_env_never_selects_memory_and_requires_absolute_path(tmp_path):
    for value in ['', 'memory', 'file:relative', 'unknown']:
        with pytest.raises(ValueError):
            ledger_from_env({'MAIL_SEND_STORE': value})
    assert isinstance(ledger_from_env({'MAIL_SEND_STORE': f'file:{tmp_path}/ledger.json'}), FileSendLedger)


@pytest.mark.parametrize('outcome', ['applied', 'unknown', None])
@pytest.mark.parametrize('elapsed', [86400, 86401])
def test_same_content_new_draft_blocked_for_twenty_four_hours(tmp_path, outcome, elapsed):
    now = [1000000.0]
    path = str(tmp_path / 'ledger.json')
    ledger = FileSendLedger(path, now=lambda: now[0])
    claim = ledger.reserve(A, B, 1)
    if outcome is not None:
        ledger.settle(claim, outcome)
    expected = 'ALREADY_SENT' if outcome == 'applied' else 'SEND_UNKNOWN_PENDING'
    now[0] += 23 * 3600 + 59 * 60
    restarted = FileSendLedger(path, now=lambda: now[0])
    code(lambda: restarted.reserve(A, 'c' * 64, 1), expected)
    now[0] = 1000000.0 + elapsed
    assert restarted.check(A, 'c' * 64) == {'this_hour': 5, 'today': 20}
    restarted.reserve(A, 'c' * 64, 1)
    if outcome == 'applied':
        # Reusing content must not discard the original draft's longer protection.
        code(lambda: restarted.reserve('d' * 64, B, 1), 'ALREADY_SENT')


def test_applied_draft_retention_thirty_days(tmp_path):
    now = [1000000.0]
    path = str(tmp_path / 'ledger.json')
    ledger = FileSendLedger(path, now=lambda: now[0])
    ledger.settle(ledger.reserve(A, B, 1), 'applied')
    now[0] += 86401
    # Persist pruning after the content window, then restart to check draft retention.
    assert ledger.check(A, 'c' * 64) == {'this_hour': 5, 'today': 20}
    ledger = FileSendLedger(path, now=lambda: now[0])
    now[0] = 1000000.0 + 29 * 86400
    code(lambda: ledger.reserve('d' * 64, B, 1), 'ALREADY_SENT')
    now[0] = 1000000.0 + 30 * 86400 + 1
    ledger.reserve('d' * 64, B, 1)


@pytest.mark.parametrize('outcome', ['unknown', None])
def test_unknown_draft_retention_twenty_four_hours(outcome):
    now = [1000000.0]
    ledger = MemorySendLedger(now=lambda: now[0])
    claim = ledger.reserve(A, B, 1)
    if outcome is not None:
        ledger.settle(claim, outcome)
    now[0] += 23 * 3600 + 59 * 60
    code(lambda: ledger.reserve('c' * 64, B, 1), 'SEND_UNKNOWN_PENDING')
    now[0] = 1000000.0 + 86401
    ledger.reserve('c' * 64, B, 1)


@pytest.mark.parametrize('outcome', ['applied', 'unknown', None])
def test_clock_rollback_keeps_duplicate_blocks_and_quota(outcome):
    now = [1000000.0]
    ledger = MemorySendLedger(now=lambda: now[0])
    claim = ledger.reserve(A, B, 1)
    if outcome is not None:
        ledger.settle(claim, outcome)
    now[0] -= 3600
    expected = 'ALREADY_SENT' if outcome == 'applied' else 'SEND_UNKNOWN_PENDING'
    code(lambda: ledger.reserve(A, 'c' * 64, 1), expected)
    code(lambda: ledger.reserve('c' * 64, B, 1), expected)
    assert ledger.check('c' * 64, 'd' * 64) == {'this_hour': 4, 'today': 19}


def test_file_write_failure_keeps_existing_claim(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.json'
    ledger = FileSendLedger(str(path))
    claim = ledger.reserve(A, B, 1)
    def fail(*args):
        raise OSError('sensitive server data')
    monkeypatch.setattr('icloud_mcp_server.core.send_ledger.os.replace', fail)
    code(lambda: ledger.settle(claim, 'applied'), 'SEND_STORE_UNAVAILABLE')
    code(lambda: FileSendLedger(str(path)).check(A, B), 'SEND_UNKNOWN_PENDING')


def test_firestore_transaction_uses_one_document_and_env(monkeypatch):
    from copy import deepcopy
    from types import SimpleNamespace

    from google.cloud import firestore

    from icloud_mcp_server.core.send_ledger import FirestoreSendLedger
    state = [None]
    calls = []
    class Document:
        def get(self, *, transaction):
            calls.append('get')
            return SimpleNamespace(exists=state[0] is not None, to_dict=lambda: deepcopy(state[0]))
    doc = Document()
    class Client:
        def __init__(self, **kwargs):
            assert kwargs == {'project': 'project', 'database': 'database'}
        def collection(self, name):
            assert name == 'icloud-mcp-mail-send'
            return self
        def document(self, name):
            assert name == 'ledger'
            return doc
        def transaction(self):
            return self
        def set(self, reference, value):
            assert reference is doc
            calls.append('set')
            state[0] = deepcopy(value)
    monkeypatch.setattr(firestore, 'Client', Client)
    monkeypatch.setattr(firestore, 'transactional', lambda call: call)
    ledger = FirestoreSendLedger({'GOOGLE_CLOUD_PROJECT': 'project', 'FIRESTORE_DATABASE': 'database'})
    claim = ledger.reserve(A, B, 1)
    assert calls == ['get', 'set']
    ledger.settle(claim, 'applied')
    code(lambda: ledger.check(A, B), 'ALREADY_SENT')
    state[0] = {}
    code(lambda: ledger.reserve('c'*64, 'd'*64, 1), 'SEND_STORE_UNAVAILABLE')


@pytest.mark.parametrize('data', [
    '{"version":1,"claims":{},"claims":{}}',
    '{"version":2,"version":1,"claims":{}}',
    '{"version":1,"claims":{"' + 'a' * 64 + '":{"content_key":"' + 'a' * 64
    + '","content_key":"' + 'b' * 64 + '","message_id_hash":"' + 'c' * 64
    + '","time":1,"outcome":"applied"}}}',
])
def test_duplicate_json_keys_fail_closed(tmp_path, data):
    path = tmp_path / 'ledger.json'
    path.write_text(data)
    code(lambda: FileSendLedger(str(path)).reserve(A, B, 1), 'SEND_STORE_UNAVAILABLE')
    assert path.read_text() == data


def test_preview_quota_shows_zero_but_reservation_is_refused():
    ledger = MemorySendLedger()
    for i in range(5):
        ledger.reserve(f'{i:064x}', f'{100+i:064x}', 1)
    assert ledger.check(A, B) == {'this_hour': 0, 'today': 15}
    code(lambda: ledger.reserve(A, B, 1), 'RATE_LIMITED')


@pytest.mark.parametrize('field', ['from_address', 'to', 'cc', 'bcc'])
@pytest.mark.parametrize('variant', ['Alice@EXAMPLE.NET', 'ALICE@example.net'])
def test_duplicate_content_claim_ignores_address_case(field, variant):
    fields = {'from_address': 'Alice@example.net', 'to': ['Alice@example.net'],
              'cc': ['Alice@example.net'], 'bcc': ['Alice@example.net'],
              'subject': 'subject', 'body_text': 'body'}
    original = content_key(**fields)
    fields[field] = variant if field == 'from_address' else [variant]
    ledger = MemorySendLedger()
    ledger.reserve(original, A, 1)
    code(lambda: ledger.reserve(content_key(**fields), B, 1), 'SEND_UNKNOWN_PENDING')

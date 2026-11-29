"""Smoke-send execution is opt-in and hard-bounded to one primary-only submission."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from icloud_mcp_server.backends.fake_mail import FakeMailBackend
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.mail_service import MailService
from icloud_mcp_server.core.send_ledger import FileSendLedger


def script():
    path = Path(__file__).resolve().parents[2] / 'scripts/smoke_send.py'
    spec = importlib.util.spec_from_file_location('smoke_send', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_disabled_does_not_import_credentials_or_service(monkeypatch, capsys):
    import builtins
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name.startswith('icloud_mcp_server'):
            pytest.fail('disabled smoke check imported application code')
        return original(name, *args, **kwargs)
    monkeypatch.delenv('ICLOUD_TEST_SEND', raising=False)
    monkeypatch.setattr(builtins, '__import__', guarded)
    assert script().main() == 0
    assert capsys.readouterr().out == 'enabled=False\n'


def service(tmp_path, outcome='applied'):
    calls = []
    class SMTP:
        def submit(self, sender, recipients, raw):
            calls.append((sender, recipients, raw))
            return SimpleNamespace(result=outcome, accepted=recipients, refused=[], code=None)
    backend = FakeMailBackend({'Drafts': [], 'Trash': [], 'Sent': [], 'INBOX': []}, allow_writes=True)
    settings = MailSettings(mail_from_addresses=('owner@example.com',), allow_mail_writes=True, allow_mail_send=True)
    ledger = FileSendLedger(str(tmp_path / 'ledger.json'))
    return MailService(backend, settings, smtp=SMTP(), send_ledger=ledger), calls


def test_one_send_and_durable_duplicate_refusal(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('ICLOUD_TEST_SEND', 'yes')
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    mail, calls = service(tmp_path)
    smoke = script()
    assert smoke.run(mail, 'owner@example.com', observe=lambda *_: (1, 1, True), bounce_observe=lambda *_: False, wait_seconds=0.01) == 0
    assert len(calls) == 1
    assert calls[0][0] == 'owner@example.com' and calls[0][1] == ['owner@example.com']
    output = capsys.readouterr().out
    assert 'duplicate_refused=True' in output
    assert 'exactly_one_sent_copy=True' in output
    assert len(mail.backend.mailboxes['Sent']) == 1
    assert 'owner@example.com' not in output and 'icmcp-test' not in output


def test_unknown_never_attempts_duplicate(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('ICLOUD_TEST_SEND', 'yes')
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    mail, calls = service(tmp_path, 'unknown')
    def forbidden(*args):
        pytest.fail('unknown should stop without polling or another send')
    assert script().run(mail, 'owner@example.com', observe=forbidden) == 1
    assert len(calls) == 1
    assert 'do_not_retry=True' in capsys.readouterr().out


def test_primary_guard_and_one_submission_limit(monkeypatch):
    from icloud_mcp_server.core.errors import CalendarError
    smoke = script()
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    submitted = []
    target = SimpleNamespace(submit=lambda *args: submitted.append(args))
    transport = smoke.PrimaryOnlyTransport(target, 'owner@example.com')
    for sender, recipients in [('other@example.com', ['owner@example.com']), ('owner@example.com', ['other@example.com']), ('owner@example.com', ['owner@example.com', 'other@example.com'])]:
        with pytest.raises(CalendarError):
            transport.submit(sender, recipients, b'bytes')
    assert not submitted
    transport.submit('owner@example.com', ['owner@example.com'], b'bytes')
    with pytest.raises(CalendarError):
        transport.submit('owner@example.com', ['owner@example.com'], b'bytes')
    assert len(submitted) == 1


def test_run_refuses_other_primary_without_draft_or_smtp(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('ICLOUD_TEST_SEND', 'yes')
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    mail, calls = service(tmp_path)
    assert script().run(mail, 'other@example.com') == 1
    assert not calls and mail.backend.mailboxes['Drafts'] == []
    assert 'check_failed=True' in capsys.readouterr().out


def test_primary_environment_rechecked_at_submission(monkeypatch):
    from icloud_mcp_server.core.errors import CalendarError
    smoke = script()
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    calls = []
    transport = smoke.PrimaryOnlyTransport(SimpleNamespace(submit=lambda *args: calls.append(args)), 'owner@example.com')
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'other@example.com')
    with pytest.raises(CalendarError):
        transport.submit('owner@example.com', ['owner@example.com'], b'bytes')
    assert not calls


@pytest.mark.parametrize('bounced', [False, True])
def test_bounce_after_poll_controls_exit_without_disclosing_headers(tmp_path, monkeypatch, capsys, bounced):
    monkeypatch.setenv('ICLOUD_TEST_SEND', 'yes')
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    mail, calls = service(tmp_path)
    tokens = []
    def bounce(token):
        tokens.append(token)
        return bounced
    result = script().run(mail, 'owner@example.com', observe=lambda *_: (1, 1, True),
                          bounce_observe=bounce, wait_seconds=0.01)
    assert result == int(bounced)
    assert len(calls) == 1 and len(tokens) >= 1
    assert tokens[0].encode() in calls[0][2]
    output = capsys.readouterr().out
    assert f'bounce_found={bounced}' in output
    assert tokens[0] not in output and 'owner@example.com' not in output



@pytest.mark.parametrize('folder', ['inbox', 'junk'])
@pytest.mark.parametrize('encoding', ['7bit', 'quoted-printable', 'base64'])
@pytest.mark.parametrize('identity', ['token', 'mid', 'unrelated'])
def test_bounce_search_reads_bounded_bodies_and_decodes(folder, encoding, identity):
    from datetime import date
    from email.message import EmailMessage
    token, mid = 'icmcp-test unique-token', '<RUN@example.com>'
    msg = EmailMessage()
    msg['Subject'] = 'Undelivered Mail Returned to Sender'
    content = {'token': token, 'mid': mid, 'unrelated': 'some other run'}[identity]
    msg.set_content(content, cte=encoding)
    raw = msg.as_bytes()
    if encoding == 'quoted-printable':
        raw = raw.replace(content.encode(), b''.join(f'={b:02X}'.encode() for b in content.encode()))
    if encoding != '7bit' and identity != 'unrelated':
        assert content.encode() not in raw
    selected, searches, peeks = [], [], []
    class Client:
        def search(self, criteria):
            searches.append(criteria)
            return list(range(1, 25)) if selected[-1] == folder else []
    def peek(client, uid, section, cap):
        peeks.append((uid, section, cap))
        return raw if uid == 15 else b'Subject: unrelated\r\n\r\n'
    backend = SimpleNamespace(
        _read=lambda read: read(Client()),
        _boxes=lambda client: [SimpleNamespace(role=r) for r in ('inbox', 'junk')],
        _select=lambda client, box: selected.append(box.role), _peek=peek,
    )
    assert script()._bounce_found(backend, token, mid) is (identity != 'unrelated')
    assert set(selected) == {'inbox', 'junk'}
    assert all(c == ['SUBJECT', 'Undelivered Mail Returned to Sender', 'SINCE', date.today()] for c in searches)
    assert [uid for uid, _, _ in peeks] == list(range(24, 14, -1))
    assert all(section == '' and 0 < cap <= 1024 * 1024 for _, section, cap in peeks)


def test_poll_waits_whole_window_for_late_bounce():
    import time
    smoke = script()
    started = time.monotonic()
    observations = []
    def bounce(token):
        observations.append(time.monotonic() - started)
        return observations[-1] >= 0.02
    result = smoke._poll(lambda *_: (1, 1, True), 'mid', 'ref', 0.05,
                         bounce_observe=bounce, token='token', interval=0.005)
    assert result == (1, 1, True, True, True, True)
    assert time.monotonic() - started >= 0.05
    assert len(observations) > 1


def test_incomplete_bounce_check_fails_closed():
    smoke = script()
    def failed(token):
        raise RuntimeError('private protocol text')
    result = smoke._poll(lambda *_: (1, 1, True), 'mid', 'ref', 0.02,
                         bounce_observe=failed, token='token', interval=0.001)
    assert result[3:] == (True, False, False)


def test_named_smoke_send_reports_only_booleans(tmp_path, monkeypatch, capsys):
    from dataclasses import replace
    monkeypatch.setenv('ICLOUD_TEST_SEND', 'yes')
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    mail, calls = service(tmp_path)
    mail.settings = replace(mail.settings, mail_from_name='Private Name')
    assert script().run(mail, 'owner@example.com', observe=lambda *_: (1, 1, True),
                        bounce_observe=lambda *_: False, wait_seconds=0.01) == 0
    output = capsys.readouterr().out
    assert 'from_name_set=True' in output
    assert 'bounce_check_complete=True' in output
    assert 'Private Name' not in output
    assert all(field.split('=')[1] in {'True', 'False'} for field in output.split())
    assert len(calls) == 1


def test_main_reads_from_name_without_real_credentials(tmp_path, monkeypatch, capsys):
    import icloud_mcp_server.secrets as credentials_module
    smoke = script()
    monkeypatch.setenv('ICLOUD_TEST_SEND', 'yes')
    monkeypatch.setenv('ICLOUD_MAIL_ADDRESS', 'owner@example.com')
    monkeypatch.setenv('MAIL_FROM_NAME', 'Private Name')
    monkeypatch.setattr(smoke, 'LEDGER', tmp_path / 'sends.json')
    # Only object construction; no IMAP/SMTP connections or Keychain reads.
    monkeypatch.setattr(credentials_module, 'load_mail_credentials',
                        lambda: SimpleNamespace(address='owner@example.com', password='fake'))
    def fake_run(mail, primary):
        assert mail.settings.mail_from_name == 'Private Name'
        return 0
    monkeypatch.setattr(smoke, 'run', fake_run)
    assert smoke.main() == 0
    assert 'Private Name' not in capsys.readouterr().out


def test_truncated_bounce_is_incomplete():
    backend = SimpleNamespace(
        _read=lambda read: read(SimpleNamespace(search=lambda criteria: [1])),
        _boxes=lambda client: [SimpleNamespace(role=r) for r in ('inbox', 'junk')],
        _select=lambda *args: None,
        _peek=lambda client, uid, section, cap: b'x' * cap,
    )
    with pytest.raises(RuntimeError, match='incomplete'):
        script()._bounce_found(backend, 'token', '<mid@example.com>')


def test_stalled_bounce_is_bounded_and_incomplete():
    import threading
    import time
    unblock = threading.Event()
    started = time.monotonic()
    try:
        result = script()._poll(lambda *_: (1, 1, True), 'mid', 'ref', 0.02,
                                bounce_observe=lambda _: unblock.wait(1), token='token')
        assert result[3:] == (False, False, False)
        assert time.monotonic() - started < 0.5
    finally:
        unblock.set()

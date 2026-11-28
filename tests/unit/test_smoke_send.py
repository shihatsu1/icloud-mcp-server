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
    assert smoke.run(mail, 'owner@example.com', observe=lambda *_: (1, 0, True), wait_seconds=0.01) == 0
    assert len(calls) == 1
    assert calls[0][0] == 'owner@example.com' and calls[0][1] == ['owner@example.com']
    output = capsys.readouterr().out
    assert 'duplicate_refused=True error_code=ALREADY_SENT' in output
    assert 'appeared_in_sent_count=0' in output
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
    assert 'PRIMARY_ONLY' in capsys.readouterr().out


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

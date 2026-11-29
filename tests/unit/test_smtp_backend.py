"""SMTP state-machine tests: injected transports only, never a real socket."""

import logging
import smtplib
import ssl
from unittest.mock import Mock

import pytest

from icloud_mcp_server.backends.smtp_backend import SMTPBackend

REAL_SMTP = smtplib.SMTP

PRIVATE = "owner@example.com private-subject private-body private-password"


class SMTPStub:
    def __init__(self):
        self.calls = []
        self.failure = None
        self.refused = set()
        self.data_reply = (250, b"private-body")
        self.debuglevel = 5

    def step(self, name, *args):
        self.calls.append((name, args))
        if self.failure and self.failure[0] == name:
            raise self.failure[1]

    def ehlo(self):
        self.step("ehlo")
        return 250, b"ok"

    def starttls(self, *, context):
        self.step("tls", context)
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return 220, b"ok"

    def login(self, address, password):
        self.step("login", address, password)
        assert "tls" in [n for n, _ in self.calls]
        assert self.debuglevel == 0
        return 235, b"ok"

    def mail(self, sender):
        self.step("mail", sender)
        return 250, b"ok"

    def rcpt(self, recipient):
        self.step("rcpt", recipient)
        return (550, PRIVATE.encode()) if recipient in self.refused else (250, b"ok")

    def data(self, raw):
        self.step("data", raw)
        return self.data_reply

    def close(self):
        self.step("close")


@pytest.fixture(autouse=True)
def forbid_default_factory(monkeypatch):
    factory = Mock(side_effect=AssertionError("Real SMTP is forbidden in tests"))
    monkeypatch.setattr(smtplib, "SMTP", factory)
    yield factory
    factory.assert_not_called()


@pytest.fixture
def setup_smtp():
    stub = SMTPStub()
    factory = Mock(return_value=stub)
    backend = SMTPBackend(
        "owner@example.com", "private-password", smtp_factory=factory, clock=lambda: 100.0
    )
    return backend, stub, factory


def submit(backend):
    return backend.submit("owner@example.com", ["to@example.com"], b"sealed-bytes\r\n")


def test_explicit_tls_context_full_login_and_sealed_bytes(setup_smtp, monkeypatch):
    backend, stub, factory = setup_smtp
    original = ssl.create_default_context
    context = Mock(wraps=original)
    monkeypatch.setattr(ssl, "create_default_context", context)
    result = submit(backend)
    assert result.result == "applied"
    factory.assert_called_once_with("smtp.mail.me.com", 587, timeout=30, local_hostname="[127.0.0.1]")
    assert context.call_args.kwargs["cafile"]
    names = [n for n, _ in stub.calls]
    assert names == ["ehlo", "tls", "ehlo", "login", "mail", "rcpt", "data", "close"]
    assert stub.calls[3] == ("login", ("owner@example.com", "private-password"))
    assert stub.calls[-2] == ("data", (b"sealed-bytes\r\n",))


@pytest.mark.parametrize("stage", ["ehlo", "tls", "login", "mail", "rcpt"])
@pytest.mark.parametrize("error", [OSError(PRIVATE), TimeoutError(PRIVATE), smtplib.SMTPServerDisconnected(PRIVATE), RuntimeError(PRIVATE)])
def test_failures_before_data_are_not_applied_without_retry(setup_smtp, stage, error, caplog):
    backend, stub, factory = setup_smtp
    stub.failure = stage, error
    with caplog.at_level(logging.DEBUG):
        result = submit(backend)
    assert result.result == "not_applied" and result.code == "MAIL_UNREACHABLE"
    assert not any(n == "data" for n, _ in stub.calls)
    assert factory.call_count == 1
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize("error", [OSError(PRIVATE), TimeoutError(PRIVATE), smtplib.SMTPServerDisconnected(PRIVATE), RuntimeError(PRIVATE)])
def test_uncertain_data_failure_is_unknown_and_never_retried(setup_smtp, error, caplog):
    backend, stub, factory = setup_smtp
    stub.failure = "data", error
    with caplog.at_level(logging.DEBUG):
        result = submit(backend)
    assert result.result == "unknown" and result.code != "MAIL_UNREACHABLE"
    assert [n for n, _ in stub.calls].count("data") == 1
    assert factory.call_count == 1 and PRIVATE not in caplog.text


@pytest.mark.parametrize("code", [400, 421, 450, 500, 550, 599])
@pytest.mark.parametrize("exception", [False, True])
def test_explicit_data_rejection_is_not_applied(setup_smtp, code, exception):
    backend, stub, _ = setup_smtp
    if exception:
        stub.failure = "data", smtplib.SMTPDataError(code, PRIVATE.encode())
    else:
        stub.data_reply = code, PRIVATE.encode()
    result = submit(backend)
    assert result.result == "not_applied" and result.code == "SEND_REJECTED"
    assert [n for n, _ in stub.calls].count("data") == 1
    assert PRIVATE not in repr(result)


@pytest.mark.parametrize("code", [199, 300, 354, 600])
def test_unexpected_data_response_is_unknown(setup_smtp, code):
    backend, stub, _ = setup_smtp
    stub.data_reply = code, PRIVATE.encode()
    assert submit(backend).result == "unknown"


def test_partial_rcpt_rejection_sends_once_to_accepted(setup_smtp):
    backend, stub, _ = setup_smtp
    stub.refused = {"bad@example.com"}
    result = backend.submit("owner@example.com", ["to@example.com", "bad@example.com"], b"bytes")
    assert result.result == "applied"
    assert result.accepted == ["to@example.com"] and result.refused == ["bad@example.com"]
    assert [n for n, _ in stub.calls].count("data") == 1


def test_all_rcpt_rejected_never_submits_data(setup_smtp):
    backend, stub, _ = setup_smtp
    stub.refused = {"to@example.com"}
    result = submit(backend)
    assert result.result == "not_applied" and result.code == "SEND_REJECTED"
    assert not any(n == "data" for n, _ in stub.calls)


def test_auth_rejection_cooldown_has_no_secret_details(setup_smtp):
    backend, stub, factory = setup_smtp
    stub.failure = "login", smtplib.SMTPAuthenticationError(535, PRIVATE.encode())
    for _ in range(2):
        result = submit(backend)
        assert result.result == "not_applied" and result.code == "CREDENTIALS_REJECTED"
        assert PRIVATE not in repr(result)
    assert factory.call_count == 1
    backend.clock = lambda: 401
    submit(backend)
    assert factory.call_count == 2


def test_connect_failure_is_not_applied_and_sanitized():
    factory = Mock(side_effect=OSError(PRIVATE))
    result = submit(SMTPBackend("owner@example.com", "private-password", smtp_factory=factory))
    assert result.result == "not_applied" and result.code == "MAIL_UNREACHABLE"
    assert PRIVATE not in repr(result)


@pytest.mark.parametrize("field", ["sender", "recipient"])
@pytest.mark.parametrize("bad", ["a@example.com\r\nRCPT TO:<evil@example.com>", "a@example.com\x00", "Name <a@example.com>"])
def test_envelope_injection_rejected_before_connect(setup_smtp, field, bad):
    backend, _, factory = setup_smtp
    result = backend.submit(bad if field == "sender" else "owner@example.com", [bad if field == "recipient" else "to@example.com"], b"bytes")
    assert result.result == "not_applied" and result.code == "INVALID_INPUT"
    factory.assert_not_called()


def test_close_failure_cannot_downgrade_success(setup_smtp):
    backend, stub, _ = setup_smtp
    stub.failure = "close", OSError(PRIVATE)
    assert submit(backend).result == "applied"


@pytest.mark.parametrize("stage", ["ehlo", "tls", "mail"])
def test_negative_setup_response_stops_before_data(setup_smtp, stage):
    backend, stub, _ = setup_smtp
    method = "starttls" if stage == "tls" else stage
    setattr(stub, method, lambda *args, **kwargs: (550, PRIVATE.encode()))
    result = submit(backend)
    assert result.result == "not_applied"
    assert not any(n == "data" for n, _ in stub.calls)
    if stage in {"ehlo", "tls"}:
        assert not any(n == "login" for n, _ in stub.calls)


@pytest.mark.parametrize("code", [450, 550])
def test_other_explicit_response_exception_after_data_is_rejected(setup_smtp, code):
    backend, stub, _ = setup_smtp
    stub.failure = "data", smtplib.SMTPResponseException(code, PRIVATE.encode())
    result = submit(backend)
    assert result.result == "not_applied" and result.code == "SEND_REJECTED"
    assert [n for n, _ in stub.calls].count("data") == 1


def test_unexpected_auth_exception_after_data_does_not_release_claim(setup_smtp):
    backend, stub, _ = setup_smtp
    stub.failure = "data", smtplib.SMTPAuthenticationError(250, PRIVATE.encode())
    assert submit(backend).result == "unknown"


def test_smtp_constructor_never_looks_up_machine_hostname(monkeypatch):
    import socket

    lookup = Mock(side_effect=AssertionError("Machine hostname must stay private"))
    monkeypatch.setattr(socket, "getfqdn", lookup)
    monkeypatch.setattr(REAL_SMTP, "connect", lambda *a, **k: (220, b"ok"))
    monkeypatch.setattr(REAL_SMTP, "ehlo", lambda *a, **k: (550, b"stop offline"))
    factory = Mock(side_effect=REAL_SMTP)
    backend = SMTPBackend("owner@example.com", "unused", smtp_factory=factory)
    assert submit(backend).result == "not_applied"
    lookup.assert_not_called()
    assert factory.call_args.kwargs["local_hostname"] == "[127.0.0.1]"

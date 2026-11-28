"""Run the owner smoke workflow exclusively with a recording, in-memory transport."""

import importlib.util
from pathlib import Path

import pytest

from icloud_mcp_server.backends.imap_backend import ImapBackend
from icloud_mcp_server.secrets import MailCredentials
from tests.unit.test_mail_draft_transport import Transport


def load_script():
    spec = importlib.util.spec_from_file_location(
        "smoke_drafts", Path(__file__).resolve().parents[2] / "scripts/smoke_drafts.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smoke_disabled_never_loads_credentials(monkeypatch, capsys):
    module = load_script()
    monkeypatch.delenv("ICLOUD_TEST_WRITES", raising=False)
    monkeypatch.setattr(
        module,
        "load_mail_credentials",
        lambda: (_ for _ in ()).throw(AssertionError("credentials read")),
    )
    assert module.main() == 0
    assert capsys.readouterr().out == "enabled=False\n"


def test_smoke_full_workflow_offline_ledger_before_each_append(monkeypatch, tmp_path, capsys):
    module = load_script()
    monkeypatch.setenv("ICLOUD_TEST_WRITES", "yes")
    creds = MailCredentials("owner@example.com", "owner", "synthetic")
    monkeypatch.setattr(module, "load_mail_credentials", lambda: creds)
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(module, "LEDGER", ledger)
    client = Transport()
    append = client.append

    def guarded_append(folder, raw, flags):
        from email.parser import BytesParser

        assert str(BytesParser().parsebytes(raw)["Message-ID"]) in ledger.read_text()
        return append(folder, raw, flags)

    client.append = guarded_append
    monkeypatch.setattr(
        module,
        "ImapBackend",
        lambda creds, allow_writes: ImapBackend(
            creds, allow_writes=allow_writes, client_factory=lambda *a, **k: client
        ),
    )
    assert module.main() == 0
    output = capsys.readouterr().out
    assert "old_left_drafts=True old_in_trash=True" in output
    assert "test_drafts_may_remain=0 failures=0" in output
    assert "owner@example.com" not in output and "icmcp-test" not in output
    assert len(client.boxes["Trash"]) == 2 and client.boxes["Drafts"] == {}
    assert len(ledger.read_text().splitlines()) == 2
    assert sum(c[0] == "search" and c[1] == "Sent" for c in client.commands) == 2


def test_smoke_uncertain_cleanup_never_retries_old_move(monkeypatch, tmp_path, capsys):
    module = load_script()
    monkeypatch.setenv("ICLOUD_TEST_WRITES", "yes")
    creds = MailCredentials("owner@example.com", "owner", "synthetic")
    monkeypatch.setattr(module, "load_mail_credentials", lambda: creds)
    monkeypatch.setattr(module, "LEDGER", tmp_path / "ledger.jsonl")
    client = Transport("missing_copyuid")
    monkeypatch.setattr(
        module,
        "ImapBackend",
        lambda creds, allow_writes: ImapBackend(
            creds, allow_writes=allow_writes, client_factory=lambda *a, **k: client
        ),
    )
    assert module.main() == 1
    output = capsys.readouterr().out
    assert "test_drafts_may_remain=2" in output
    copies = [c for c in client.commands if c[0] == "copy"]
    assert copies == [("copy", "Drafts", (1,)), ("copy", "Drafts", (2,))]


@pytest.mark.parametrize("interrupt", [RuntimeError, KeyboardInterrupt])
def test_smoke_interrupted_old_cleanup_never_copies_source_twice(
    monkeypatch, tmp_path, capsys, interrupt
):
    module = load_script()
    monkeypatch.setenv("ICLOUD_TEST_WRITES", "yes")
    creds = MailCredentials("owner@example.com", "owner", "synthetic")
    monkeypatch.setattr(module, "load_mail_credentials", lambda: creds)
    monkeypatch.setattr(module, "LEDGER", tmp_path / "ledger.jsonl")
    client = Transport("missing_copyuid")
    confirm = module.MailService.confirm_change

    def interrupted_confirm(service, token, principal):
        change = service.store._pending[token][0]
        result = confirm(service, token, principal)
        if change.action == "update_draft":
            raise interrupt()
        return result

    monkeypatch.setattr(module.MailService, "confirm_change", interrupted_confirm)
    monkeypatch.setattr(
        module,
        "ImapBackend",
        lambda creds, allow_writes: ImapBackend(
            creds, allow_writes=allow_writes, client_factory=lambda *a, **k: client
        ),
    )
    assert module.main() == 1
    assert "test_drafts_may_remain=2" in capsys.readouterr().out
    assert [c for c in client.commands if c == ("copy", "Drafts", (1,))] == [
        ("copy", "Drafts", (1,))
    ]


@pytest.mark.parametrize("edit", ["body", "flags"])
def test_smoke_cleanup_refuses_draft_changed_after_verification(
    monkeypatch, tmp_path, capsys, edit
):
    module = load_script()
    monkeypatch.setenv("ICLOUD_TEST_WRITES", "yes")
    creds = MailCredentials("owner@example.com", "owner", "synthetic")
    monkeypatch.setattr(module, "load_mail_credentials", lambda: creds)
    monkeypatch.setattr(module, "LEDGER", tmp_path / "ledger.jsonl")
    client = Transport()
    backend = ImapBackend(creds, allow_writes=True, client_factory=lambda *a, **k: client)
    safe_move = backend.safe_move
    calls = 0

    def edit_before_move(ref, destination, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:  # update cleanup is first; final smoke cleanup is second
            uid = next(iter(client.boxes["Drafts"]))
            if edit == "body":
                client.boxes["Drafts"][uid] += b"edited"
            else:
                client.flags[("Drafts", uid)] = (b"\\Draft",)
        return safe_move(ref, destination, **kwargs)

    monkeypatch.setattr(backend, "safe_move", edit_before_move)
    monkeypatch.setattr(module, "ImapBackend", lambda *a, **k: backend)
    assert module.main() == 1
    assert "test_drafts_may_remain=1" in capsys.readouterr().out
    assert len(client.boxes["Drafts"]) == 1
    assert len(client.boxes["Trash"]) == 1

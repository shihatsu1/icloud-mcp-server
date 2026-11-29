"""Run the owner script against fakes only; never load credentials."""

import importlib.util
from pathlib import Path

import pytest

from tests.unit.test_mail_organize import setup


def script():
    spec = importlib.util.spec_from_file_location(
        "smoke_organize", Path(__file__).resolve().parents[2] / "scripts/smoke_organize.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_disabled_no_application_imports(monkeypatch, capsys):
    import builtins

    original = builtins.__import__

    def guard(name, *a, **kw):
        if name.startswith("icloud_mcp_server"):
            pytest.fail("disabled script imported application")
        return original(name, *a, **kw)

    monkeypatch.delenv("ICLOUD_TEST_WRITES", raising=False)
    monkeypatch.setattr(builtins, "__import__", guard)
    assert script().main() == 0
    assert capsys.readouterr().out == "enabled=False\n"


def test_full_flow_only_run_message_and_durable_ledger(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ICLOUD_TEST_WRITES", "yes")
    b, s, _ = setup()
    original = {k: list(v) for k, v in b.mailboxes.items()}
    append = b.append_draft
    ledger = tmp_path / "ledger.jsonl"

    def checked_append(*a, **kw):
        assert ledger.read_text().count("message_id") == 1
        return append(*a, **kw)

    monkeypatch.setattr(b, "append_draft", checked_append)
    assert script().run(s, "owner@example.com", ledger=ledger) == 0
    assert b.mailboxes["INBOX"] == original["INBOX"]
    assert b.mailboxes["TEST"] == [b""] and b.mailboxes["Archive"] == [b""]
    assert len(b.mailboxes["Trash"]) == 1
    out = capsys.readouterr().out
    assert "owner@example.com" not in out and "icmcp-test" not in out
    assert "complete=True" in out


def test_unknown_stops_without_cleanup_or_retry(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ICLOUD_TEST_WRITES", "yes")
    b, s, _ = setup()
    b.mailboxes["TEST"] = []
    b.fault = "missing_copyuid"
    assert script().run(s, "owner@example.com", ledger=tmp_path / "ledger") == 1
    assert len(b.mailboxes["Drafts"]) == len(b.mailboxes["TEST"]) == 1
    assert not b.mailboxes["Trash"] and not b.mailboxes["Archive"]
    out = capsys.readouterr().out
    assert "may_be_in_drafts=True" in out and "may_be_in_test=True" in out

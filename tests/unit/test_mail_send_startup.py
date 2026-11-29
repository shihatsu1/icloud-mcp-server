"""Send registration and startup coupling fail before loading credentials."""

import pytest
from fastmcp import Client

from icloud_mcp_server.__main__ import _parser, build
from icloud_mcp_server.backends.fake_mail import FakeMailBackend
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.mail_service import MailService
from icloud_mcp_server.mail_server import build_mail_server


@pytest.mark.parametrize(
    "extra,match",
    [
        ({"ALLOW_MAIL_SEND": "true"}, "requires ALLOW_MAIL_WRITES"),
        ({"ALLOW_MAIL_SEND": "true", "ALLOW_MAIL_WRITES": "true"}, "MAIL_SEND_STORE"),
        (
            {"ALLOW_MAIL_SEND": "true", "ALLOW_MAIL_WRITES": "true", "MAIL_SEND_STORE": "memory"},
            "MAIL_SEND_STORE",
        ),
        (
            {
                "ALLOW_MAIL_SEND": "true",
                "ALLOW_MAIL_WRITES": "true",
                "MAIL_SEND_STORE": "file:relative",
            },
            "MAIL_SEND_STORE",
        ),
        (
            {
                "ALLOW_MAIL_SEND": "true",
                "ALLOW_MAIL_WRITES": "true",
                "MAIL_SEND_STORE": "firestore",
            },
            "dev-no-auth",
        ),
    ],
)
def test_startup_refuses_send_before_credentials(extra, match, monkeypatch):
    monkeypatch.setattr(
        "icloud_mcp_server.__main__.load_mail_credentials",
        lambda *a: pytest.fail("credentials loaded"),
    )
    env = {"ENABLE_MAIL": "true", **extra}
    args = _parser(env).parse_args(["--service", "mail", "--dev-no-auth"])
    with pytest.raises(ValueError, match=match):
        build(args, env)


async def test_default_and_draft_and_send_tool_sets():
    from unittest.mock import Mock

    from icloud_mcp_server.core.send_ledger import MemorySendLedger

    read = {
        "list_mailboxes",
        "inbox_overview",
        "search_messages",
        "get_message",
        "get_thread",
        "get_attachment_text",
    }
    drafts = {
        "preview_create_draft",
        "preview_update_draft",
        "preview_reply",
        "preview_reply_all",
        "preview_forward",
        "confirm_change",
        "preview_move_message",
        "preview_set_read",
        "preview_set_flag",
        "preview_create_mailbox",
    }
    for writes, sends, expected in [
        (False, False, read),
        (True, False, read | drafts),
        (True, True, read | drafts | {"preview_send_draft", "confirm_send"}),
    ]:
        service = MailService(
            FakeMailBackend({}),
            MailSettings(allow_mail_writes=writes, allow_mail_send=sends),
            smtp=Mock() if sends else None,
            send_ledger=MemorySendLedger() if sends else None,
        )
        async with Client(build_mail_server(service)) as client:
            actual = {t.name: t for t in await client.list_tools()}
            assert set(actual) == expected
            if sends:
                assert actual["preview_send_draft"].annotations.read_only_hint
                assert actual["confirm_send"].annotations.destructive_hint
                assert {
                    "to",
                    "cc",
                    "bcc",
                    "subject",
                    "confirm_new_addresses",
                    "confirm_token",
                } <= set(actual["confirm_send"].input_schema["required"])


@pytest.mark.parametrize("namespace", ["", "   "])
@pytest.mark.parametrize("argv", [[], ["--dev-no-auth"]])
def test_mail_firestore_requires_namespace_before_credentials(namespace, argv, monkeypatch):
    monkeypatch.setattr(
        "icloud_mcp_server.__main__.load_mail_credentials",
        lambda *a: pytest.fail("credentials loaded"),
    )
    env = {"SERVICE": "mail", "ENABLE_MAIL": "true", "STATE_BACKEND": "firestore", "STATE_NAMESPACE": namespace}
    with pytest.raises(ValueError, match="STATE_NAMESPACE"):
        build(_parser(env).parse_args(argv), env)


async def test_read_only_mail_bootstrap_startup_with_firestore_namespace(monkeypatch):
    from key_value.aio.stores.memory import MemoryStore

    from icloud_mcp_server.state import build_client_storage
    from tests.auth.test_settings_and_cli import GOOD

    env = {
        **GOOD, "SERVICE": "mail", "ENABLE_MAIL": "true", "STATE_BACKEND": "firestore",
        "STATE_NAMESPACE": "mail", "ICLOUD_MAIL_ADDRESS": "me@example.com",
        "ICLOUD_MAIL_APP_PASSWORD": "synthetic", "ALLOW_MAIL_WRITES": "false",
        "ALLOW_MAIL_SEND": "false", "MAIL_SEND_STORE": "firestore", "MAIL_SENT_COPY": "none",
        "MAIL_FROM_NAME": "Jed M., Jr.",
    }
    monkeypatch.setattr(
        "icloud_mcp_server.__main__.build_client_storage",
        lambda env, key: build_client_storage(env, key, lambda _: MemoryStore()),
    )
    monkeypatch.setattr("icloud_mcp_server.backends.imap_backend.ImapBackend", lambda *a, **kw: FakeMailBackend({}))
    monkeypatch.setattr("icloud_mcp_server.core.send_ledger.ledger_from_env", lambda *a: pytest.fail("ledger opened"))
    monkeypatch.setattr("icloud_mcp_server.__main__.owner_check", lambda owner: lambda ctx: True)
    async with Client(build(_parser(env).parse_args([]), env)) as client:
        assert {t.name for t in await client.list_tools()} == {
            "list_mailboxes", "inbox_overview", "search_messages", "get_message", "get_thread", "get_attachment_text",
        }

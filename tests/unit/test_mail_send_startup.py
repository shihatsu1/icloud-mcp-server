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

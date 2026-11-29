"""Offline regressions for the owner's 2026-11-29 live findings."""

from datetime import datetime, timedelta

import pytest

from icloud_mcp_server.backends.imap_backend import resolve
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_models import Mailbox
from tests.unit.test_mail_send import confirm, draft, setup


def test_sent_default_and_none_preview(tmp_path):
    assert MailSettings().mail_sent_copy == "append"
    assert MailSettings.from_env({}).mail_sent_copy == "append"
    service, smtp = setup(tmp_path)
    preview = service.preview_send_draft(draft(service))
    assert "a copy is saved to Sent" in preview["preview"]["after_sending"]
    assert confirm(service, preview)["result"] == "applied"
    confirm(service, preview)
    assert len(service.backend.mailboxes["Sent"]) == len(smtp.calls) == 1
    (tmp_path / "none").mkdir()
    service, no_copy_smtp = setup(tmp_path / "none", mail_sent_copy="none")
    preview = service.preview_send_draft(draft(service))
    assert (
        "no copy is saved to Sent: iCloud does not save one itself"
        in preview["preview"]["after_sending"]
    )
    assert confirm(service, preview)["result"] == "applied"
    assert len(no_copy_smtp.calls) == 1
    assert service.backend.mailboxes["Sent"] == []


def test_resolve_priority_and_ambiguity():
    boxes = [
        Mailbox("INBOX", role="inbox"),
        Mailbox("Sent Messages", role="sent"),
        Mailbox("TEST"),
        Mailbox("test"),
        Mailbox("sent"),
    ]
    assert resolve(boxes, "Inbox") == boxes[0]
    assert resolve(boxes, "SENT") == boxes[1]
    assert resolve(boxes, boxes[2].mailbox_id) == boxes[2]
    assert resolve(boxes, "TEST") == boxes[2]
    assert resolve(boxes, "Sent Messages") == boxes[1]
    assert resolve(boxes, "sent messages") == boxes[1]
    for name in ("TeSt", "missing"):
        with pytest.raises(CalendarError, match="missing or ambiguous"):
            resolve(boxes, name)
    with pytest.raises(CalendarError):
        resolve(boxes + [Mailbox("Other Inbox", role="inbox")], "INBOX")


def test_folder_arguments_and_resolved_trash_safety(tmp_path):
    service, _ = setup(tmp_path)
    ref = draft(service)
    service.backend.mailboxes["TEST"] = []
    for name in ("Drafts", "DRAFTS", "drafts"):
        assert service.search_messages(name)["messages"]
        service.inbox_overview(name)
    preview = service.preview_move_message(ref, "test")
    moved = service.confirm_change(preview["confirm_token"])
    preview = service.preview_move_message(moved["message_ref"], "Trash")
    trashed = service.confirm_change(preview["confirm_token"])
    with pytest.raises(CalendarError) as exc:
        service.preview_move_message(trashed["message_ref"], "Inbox")
    assert exc.value.code == "SOURCE_IS_TRASH"


def test_preview_expiry_and_write_logging(tmp_path, caplog):
    service, _ = setup(tmp_path)
    with caplog.at_level("INFO", logger="icloud_mcp_server.mail"):
        p = service.preview_create_draft(to=["owner@example.com"], body_text="private body")
        saved = service.confirm_change(p["confirm_token"])
        send = service.preview_send_draft(saved["message_ref"])
        result = confirm(service, send)
        replay = confirm(service, send)
        organize = service.preview_create_mailbox("private-folder")
        with pytest.raises(CalendarError):
            service.confirm_change("private-invalid-token")
    for preview in (p, send, organize):
        assert datetime.fromisoformat(preview["expires_at"]).utcoffset() == timedelta(hours=9)
        assert preview["expires_in_seconds"] == 300
        assert "5 minutes" in preview["notice"]
    logs = [r.getMessage() for r in caplog.records if r.name == "icloud_mcp_server.mail"]
    assert len(logs) == 7
    for tool in (
        "preview_create_draft",
        "confirm_change",
        "preview_send_draft",
        "confirm_send",
        "preview_create_mailbox",
    ):
        assert any(f"tool={tool} " in line for line in logs)
    assert any("code=TOKEN_INVALID" in line for line in logs)
    assert any("outcome=applied" in line for line in logs)
    assert all("duration_ms=" in line and "status=" in line for line in logs)
    for secret in (
        "owner@example.com",
        "private body",
        "private-folder",
        "private-invalid-token",
        p["confirm_token"],
        saved["message_ref"],
        result["operation_id"],
    ):
        assert all(secret not in line for line in logs)
    assert replay["replayed"]


def test_write_logging_off(tmp_path, caplog):
    service, _ = setup(tmp_path, mail_log=False)
    with caplog.at_level("INFO", logger="icloud_mcp_server.mail"):
        confirm(service, service.preview_send_draft(draft(service)))
        with pytest.raises(CalendarError):
            service.confirm_change("bad")
    assert not [r for r in caplog.records if r.name == "icloud_mcp_server.mail"]


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("preview_create_draft", {"to": ["owner@example.com"], "body_text": "private body"}),
        ("preview_update_draft", {"subject": "private subject"}),
        ("preview_reply", {"body_text": "private body"}),
        ("preview_reply_all", {"body_text": "private body"}),
        ("preview_forward", {"to": ["owner@example.com"]}),
        ("preview_move_message", {"destination": "TEST"}),
        ("preview_set_read", {"read": True}),
        ("preview_set_flag", {"flagged": True}),
        ("preview_create_mailbox", {"name": "private-folder"}),
        ("preview_send_draft", {}),
    ],
)
@pytest.mark.parametrize("enabled", [True, False])
def test_each_preview_logs_metadata_and_local_expiry(tmp_path, caplog, tool, arguments, enabled):
    service, _ = setup(tmp_path, mail_log=enabled)
    ref = draft(service)
    service.backend.mailboxes["TEST"] = []
    kwargs = dict(arguments)
    if tool in {"preview_reply", "preview_reply_all"}:
        from icloud_mcp_server.core.mail_models import mailbox_id, message_ref

        service.backend.mailboxes["INBOX"] = [
            (
                b"From: sender@example.net\r\nTo: owner@example.com\r\n"
                b"Message-ID: <original@example.net>\r\nSubject: private subject\r\n\r\nprivate body"
            )
        ]
        ref = message_ref(mailbox_id("INBOX"), 17, 1)
    if tool not in {"preview_create_draft", "preview_create_mailbox"}:
        kwargs["message_ref"] = ref
    with caplog.at_level("INFO", logger="icloud_mcp_server.mail"):
        preview = getattr(service, tool)(**kwargs)
    assert preview["preview"] is not None
    assert datetime.fromisoformat(preview["expires_at"]).utcoffset() == timedelta(hours=9)
    assert preview["expires_in_seconds"] == 300
    logs = [r.getMessage() for r in caplog.records if r.name == "icloud_mcp_server.mail"]
    assert len(logs) == int(enabled)
    if enabled:
        assert f"tool={tool} status=ok code= outcome=not_applied" in logs[0]
        for value in (
            "owner@example.com",
            "private body",
            "private subject",
            "private-folder",
            "TEST",
            ref,
            preview["confirm_token"],
        ):
            assert value not in logs[0]


@pytest.mark.parametrize("outcome", ["applied", "not_applied", "unknown"])
def test_send_outcomes_and_error_audited_without_content(tmp_path, caplog, outcome):
    service, smtp = setup(tmp_path)
    smtp.result = outcome
    preview = service.preview_send_draft(draft(service))
    with caplog.at_level("INFO", logger="icloud_mcp_server.mail"):
        with pytest.raises(CalendarError):
            confirm(service, preview, subject="private mismatch")
        result = confirm(service, preview)
    logs = [r.getMessage() for r in caplog.records if r.name == "icloud_mcp_server.mail"]
    assert len(logs) == 2
    assert "status=error code=CONFIRM_MISMATCH outcome=not_applied" in logs[0]
    assert f"outcome={outcome} recipients=2" in logs[1]
    assert all("private mismatch" not in line and "@" not in line for line in logs)
    assert result["result"] == outcome


def test_folder_name_lookup_in_search_overview_and_move_ambiguity(tmp_path):
    service, _ = setup(tmp_path)
    ref = draft(service)
    service.backend.mailboxes.update({"TEST": [], "test": [], "Sent Messages": []})
    for name in ("Inbox", "Drafts", "Sent Messages", "TEST"):
        service.search_messages(name)
        service.inbox_overview(name)
    for action in (
        lambda: service.search_messages("TeSt"),
        lambda: service.inbox_overview("TeSt"),
        lambda: service.preview_move_message(ref, "TeSt"),
    ):
        with pytest.raises(CalendarError) as exc:
            action()
        assert exc.value.code == "MAILBOX_NOT_FOUND"
    assert not service.backend.mailboxes["TEST"]
    assert not service.backend.mailboxes["test"]


def test_a_broken_logger_never_hides_a_result_or_an_error():
    """A send that succeeded must not be reported as failed because logging raised."""
    import logging

    from icloud_mcp_server.core.errors import CalendarError
    from icloud_mcp_server.core.mail_audit import audited

    class Broken(logging.Filter):
        def filter(self, record):
            raise OSError("log sink unavailable")

    class Service:
        class settings:
            mail_log = True

        @audited
        def confirm_send(self, fail=False):
            if fail:
                raise CalendarError("SEND_REJECTED", "no")
            return {"result": "applied"}

    logger = logging.getLogger("icloud_mcp_server.mail")
    broken = Broken()
    logger.addFilter(broken)
    try:
        assert Service().confirm_send() == {"result": "applied"}
        with pytest.raises(CalendarError):
            Service().confirm_send(fail=True)
    finally:
        logger.removeFilter(broken)

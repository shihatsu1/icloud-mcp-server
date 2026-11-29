"""Offline safety checks for the first mailbox writes."""

import socket
from email import policy
from email.parser import BytesParser

import pytest

from icloud_mcp_server.backends.fake_mail import FakeMailBackend
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_service import MailService


def make_service(**kwargs):
    backend = FakeMailBackend({"Drafts": [], "Trash": [], "Sent": []}, allow_writes=True)
    return MailService(
        backend,
        MailSettings(mail_from_addresses=("owner@example.com",), allow_mail_writes=True),
        **kwargs,
    )


def preview(service, **fields):
    return service.preview_create_draft(
        to=["owner@example.com"], body_text="hello", principal="owner", **fields
    )


def test_preview_no_write_exact_bytes_and_no_hostname(monkeypatch):
    fqdn = "forbidden-host.local"
    monkeypatch.setattr(socket, "getfqdn", lambda: pytest.fail("make_msgid queried local FQDN"))
    monkeypatch.setattr(socket, "gethostname", lambda: fqdn)
    service = make_service()
    p = preview(service, subject="hi\u202e")
    assert service.backend.mailboxes["Drafts"] == []
    result = service.confirm_change(p["confirm_token"], "owner")
    assert result["result"] == "applied"
    raw, flags = service.backend.read_raw(result["message_ref"])
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert str(msg["Subject"]) == p["preview"]["subject"] == "hi"
    assert msg.get_content() == "hello"
    assert {"\\Draft", "\\Seen"} == set(flags)
    assert fqdn.encode() not in raw
    assert service.confirm_change(p["confirm_token"], "owner")["replayed"]
    assert len(service.backend.mailboxes["Drafts"]) == 1


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("to", ["Alice <a@example.com>"], "INVALID_ADDRESS"),
        ("to", ["a@example.com\r\nBcc:x@example.com"], "INVALID_ADDRESS"),
        ("to", ["a@example.com"] * 11, "TOO_MANY_RECIPIENTS"),
        ("to", ["a@example.com", "A@example.com"], "INVALID_ADDRESS"),
        ("subject", "bad\nInjected: x", "INVALID_INPUT"),
        ("subject", "x" * 501, "TOO_LARGE"),
        ("body_text", "x" * 20001, "TOO_LARGE"),
        ("from_address", "other@example.com", "FROM_NOT_ALLOWED"),
    ],
)
def test_compose_rejections(field, value, code):
    service = make_service()
    fields = {"to": ["owner@example.com"], "body_text": "body"}
    fields[field] = value
    with pytest.raises(CalendarError) as exc:
        service.preview_create_draft(**fields)
    assert exc.value.code == code


def test_changed_draft_and_fresh_message_id_update():
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    before, _ = service.backend.read_raw(first["message_ref"])
    p = service.preview_update_draft(first["message_ref"], subject="new", principal="owner")
    assert p["preview"]["old_version"] == "moves to Trash"
    result = service.confirm_change(p["confirm_token"], "owner")
    after, _ = service.backend.read_raw(result["message_ref"])
    assert result["result"] == "applied"
    assert (
        BytesParser().parsebytes(before)["Message-ID"]
        != BytesParser().parsebytes(after)["Message-ID"]
    )
    with pytest.raises(CalendarError):
        service.backend.read_raw(first["message_ref"])
    assert before in service.backend.mailboxes["Trash"]


def test_lost_append_no_retry_and_read_only_replay():
    service = make_service()
    p = preview(service)
    service.backend.fault = "lost_append"
    result = service.confirm_change(p["confirm_token"], "owner")
    assert result["result"] == "unknown"
    with pytest.raises(CalendarError) as exc:
        preview(service)
    assert exc.value.code == "DRAFT_UNKNOWN_PENDING"
    service.backend.fault = None
    replay = service.confirm_change(p["confirm_token"], "owner")
    assert replay["result"] == "applied" and replay["replayed"]
    assert len(service.backend.mailboxes["Drafts"]) == 1


def test_backend_disabled():
    backend = FakeMailBackend({"Drafts": []})
    with pytest.raises(CalendarError) as exc:
        backend.append_draft(b"body")
    assert exc.value.code == "WRITES_DISABLED"


def test_changed_between_preview_and_confirm_writes_nothing():
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    p = service.preview_update_draft(first["message_ref"], subject="new", principal="owner")
    service.backend.flags[("Drafts", 1)] = ("\\Draft",)
    with pytest.raises(CalendarError) as exc:
        service.confirm_change(p["confirm_token"], "owner")
    assert exc.value.code == "MESSAGE_CHANGED"
    assert len(service.backend.mailboxes["Drafts"]) == 1
    assert service.confirm_change(p["confirm_token"], "owner")["result"] == "not_applied"


@pytest.mark.parametrize(
    "fault", ["copy", "missing_copyuid", "verify_copy", "store", "expunge", "verify_gone"]
)
def test_cleanup_fault_never_undoes_saved_draft(fault):
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    p = service.preview_update_draft(first["message_ref"], subject="new", principal="owner")
    service.backend.fault = fault
    result = service.confirm_change(p["confirm_token"], "owner")
    assert result["result"] == "applied" and result["message_ref"] and result["detail"]
    sizes = {k: len(v) for k, v in service.backend.mailboxes.items()}
    assert service.confirm_change(p["confirm_token"], "owner")["replayed"]
    assert sizes == {k: len(v) for k, v in service.backend.mailboxes.items()}
    if fault in {"copy", "missing_copyuid", "verify_copy", "store"}:
        assert "\\Deleted" not in service.backend.flags[("Drafts", 1)]


def test_update_without_appenduid_and_preserves_reply_headers():
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    raw = service.backend.mailboxes["Drafts"][0]
    raw = b"In-Reply-To: <parent@example.com>\r\nReferences: <root@example.com>\r\n" + raw
    service.backend.mailboxes["Drafts"][0] = raw
    p = service.preview_update_draft(first["message_ref"], subject="new", principal="owner")
    service.backend.fault = "missing_appenduid"
    result = service.confirm_change(p["confirm_token"], "owner")
    assert result["result"] == "applied"
    msg = BytesParser().parsebytes(service.backend.read_raw(result["message_ref"])[0])
    assert (
        msg["References"] == "<root@example.com>" and msg["In-Reply-To"] == "<parent@example.com>"
    )


@pytest.mark.parametrize(
    "header",
    [
        b"Reply-To: x@example.com\r\n",
        b"Sender: x@example.com\r\n",
        b"Resent-From: x@example.com\r\n",
        b"Content-Disposition: attachment\r\n",
    ],
)
def test_unsupported_draft_headers(header):
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    service.backend.mailboxes["Drafts"][0] = header + service.backend.mailboxes["Drafts"][0]
    with pytest.raises(CalendarError) as exc:
        service.preview_update_draft(first["message_ref"], subject="new")
    assert exc.value.code == "UNSUPPORTED_DRAFT"


def test_principal_expiry_and_mail_rate_limit():
    from icloud_mcp_server.core.writes import PendingStore

    now = [1000.0]
    service = make_service(store=PendingStore(lambda: now[0], max_confirms=20))
    p = preview(service)
    with pytest.raises(CalendarError) as exc:
        service.confirm_change(p["confirm_token"], "other")
    assert exc.value.code == "TOKEN_INVALID"
    now[0] += 301
    with pytest.raises(CalendarError) as exc:
        service.confirm_change(p["confirm_token"], "owner")
    assert exc.value.code == "TOKEN_EXPIRED"
    for _ in range(20):
        assert (
            service.confirm_change(preview(service)["confirm_token"], "owner")["result"]
            == "applied"
        )
    with pytest.raises(CalendarError) as exc:
        service.confirm_change(preview(service)["confirm_token"], "owner")
    assert exc.value.code == "RATE_LIMITED"


def test_recipient_warnings_fixed_and_sent_exact():
    service = make_service()
    service.backend.mailboxes["Sent"] = [b"To: notnew@example.com\r\n\r\nbody"]
    p = service.preview_create_draft(
        to=["new@example.com", "id@xn--example-9d0b.com"], body_text="body"
    )
    assert sum(w["code"] == "NEVER_MAILED" for w in p["preview"]["warnings"]) == 2
    assert any(w["code"] == "UNUSUAL_DOMAIN" for w in p["preview"]["warnings"])
    assert all("@" not in w["text"] for w in p["preview"]["warnings"])
    service.backend.fault = "sent_check"
    p = service.preview_create_draft(to=["new@example.com"], body_text="body")
    assert {w["code"] for w in p["preview"]["warnings"]} == {
        "NEVER_MAILED",
        "SENT_CHECK_INCOMPLETE",
    }


async def test_enabled_tool_set():
    from fastmcp import Client

    from icloud_mcp_server.mail_server import build_mail_server

    async with Client(build_mail_server(make_service())) as client:
        tools = await client.list_tools()
        assert len(tools) == 16
        assert {t.name for t in tools} >= {
            "preview_create_draft",
            "preview_update_draft",
            "confirm_change",
        }
        p = (
            await client.call_tool(
                "preview_create_draft", {"to": ["owner@example.com"], "body_text": "body"}
            )
        ).data
        r = (await client.call_tool("confirm_change", {"confirm_token": p["confirm_token"]})).data
        assert r["result"] == "applied"


@pytest.mark.parametrize("field", ["to", "cc", "bcc", "from_address"])
@pytest.mark.parametrize(
    "value",
    [
        "a@example.com\n",
        "a@example.com\rBcc:b@example.com",
        "a@ex\u202eample.com",
        "a@example.com,b@example.com",
        '"a"@example.com',
        "a @example.com",
        "a@例.jp",
        "a@example.com\x00",
    ],
)
def test_injection_all_address_fields(field, value):
    service = make_service()
    fields = {"to": ["owner@example.com"], "body_text": "body"}
    fields[field] = value if field == "from_address" else [value]
    with pytest.raises(CalendarError) as exc:
        service.preview_create_draft(**fields)
    assert exc.value.code == "INVALID_ADDRESS"


def test_body_controls_removed_but_header_looking_text_stays_body():
    service = make_service()
    p = service.preview_create_draft(
        to=["owner@example.com"], body_text="a\r\nBcc: x@example.com\u202e\x00\tend"
    )
    result = service.confirm_change(p["confirm_token"])
    raw, _ = service.backend.read_raw(result["message_ref"])
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert msg.get_content() == p["preview"]["body_text"] == "a\nBcc: x@example.com\tend"
    assert msg["Bcc"] is None


@pytest.mark.parametrize("kind", ["html", "multipart", "attachment"])
def test_unsupported_draft_content(kind):
    from email.message import EmailMessage

    service = make_service()
    msg = EmailMessage()
    msg["From"], msg["To"] = "owner@example.com", "owner@example.com"
    msg.set_content("body", subtype="html" if kind == "html" else "plain")
    if kind == "multipart":
        msg.add_alternative("<p>body</p>", subtype="html")
    if kind == "attachment":
        msg["Content-Disposition"] = 'attachment; filename="x.txt"'
    service.backend.mailboxes["Drafts"].append(msg.as_bytes())
    from icloud_mcp_server.core.mail_models import mailbox_id, message_ref

    with pytest.raises(CalendarError) as exc:
        service.preview_update_draft(message_ref(mailbox_id("Drafts"), 17, 1), subject="new")
    assert exc.value.code == "UNSUPPORTED_DRAFT"


def test_ignored_headers_are_disclosed_and_removed():
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    service.backend.mailboxes["Drafts"][0] = (
        b"X-Tracking: untrusted\r\nReceived: transport\r\n" + service.backend.mailboxes["Drafts"][0]
    )
    p = service.preview_update_draft(first["message_ref"], subject="new")
    assert p["preview"]["ignored_headers"] == ["Received", "X-Tracking"]
    result = service.confirm_change(p["confirm_token"])
    raw, _ = service.backend.read_raw(result["message_ref"])
    assert b"X-Tracking:" not in raw and b"Received:" not in raw


def test_missing_roles_and_moves_unsupported():
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    service.backend.moves_supported = False
    p = service.preview_update_draft(first["message_ref"], subject="new")
    assert p["preview"]["old_version"] == "stays in Drafts"
    assert any(w["code"] == "OLD_DRAFT_STAYS" for w in p["preview"]["warnings"])
    assert service.confirm_change(p["confirm_token"])["result"] == "applied"
    service.backend.mailboxes.pop("Trash")
    with pytest.raises(CalendarError) as exc:
        service.preview_update_draft(first["message_ref"], subject="new")
    assert exc.value.code == "MAILBOX_NOT_FOUND"


def test_bad_transfer_encoding_is_not_a_faithful_draft():
    from icloud_mcp_server.core.mail_compose import parse_draft

    raw = b"From: owner@example.com\r\nTo: owner@example.com\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: base64\r\n\r\nnot!base64!"
    with pytest.raises(CalendarError) as exc:
        parse_draft(raw)
    assert exc.value.code == "UNSUPPORTED_DRAFT"


def test_address_quotes_are_refused():
    service = make_service()
    with pytest.raises(CalendarError) as exc:
        service.preview_create_draft(to=["o'neil@example.com"], body_text="body")
    assert exc.value.code == "INVALID_ADDRESS"


@pytest.mark.parametrize("preview_moves", [False, True])
def test_cleanup_decision_is_sealed_at_preview(preview_moves):
    service = make_service()
    first = service.confirm_change(preview(service)["confirm_token"], "owner")
    service.backend.moves_supported = preview_moves
    p = service.preview_update_draft(first["message_ref"], subject="new")
    service.backend.moves_supported = not preview_moves
    result = service.confirm_change(p["confirm_token"])
    assert result["result"] == "applied" and result["detail"] == ["OLD_DRAFT_STAYS"]
    assert len(service.backend.mailboxes["Drafts"]) == 2
    assert service.backend.mailboxes["Trash"] == []


def test_confirm_blocks_preissued_identical_unknown_create():
    service = make_service()
    first, second = preview(service), preview(service)
    service.backend.fault = "lost_append"
    assert service.confirm_change(first["confirm_token"], "owner")["result"] == "unknown"
    service.backend.fault = None
    result = service.confirm_change(second["confirm_token"], "owner")
    assert result["result"] == "not_applied"
    assert "identical draft" in " ".join(result["detail"]).lower()
    assert len(service.backend.mailboxes["Drafts"]) == 1
    assert service.confirm_change(second["confirm_token"], "owner")["replayed"]

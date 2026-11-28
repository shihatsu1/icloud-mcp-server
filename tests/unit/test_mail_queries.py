"""Offline step-2 contracts, including hostile search values and bounded reads."""

import re
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

import pytest
from fastmcp import Client

from icloud_mcp_server.backends.fake_mail import FakeMailBackend
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_service import MailService
from icloud_mcp_server.mail_server import build_mail_server


def raw(
    subject="日本語 meeting",
    sender="Alice <ALICE@example.com>",
    mid="<one@example.com>",
    refs=None,
    attachment=False,
):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = (
        sender,
        "owner@example.com",
        subject,
        mid,
    )
    if refs:
        msg["References"] = refs
        msg["In-Reply-To"] = refs.split()[-1]
    msg.set_content("unique bodyword")
    if attachment:
        msg.add_attachment(b"file", maintype="text", subtype="plain", filename="a.txt")
    return msg.as_bytes()


def make(boxes=None):
    backend = FakeMailBackend(boxes or {"INBOX": [raw(), raw("other", attachment=True)]})
    return MailService(backend, MailSettings())


@pytest.mark.parametrize(
    "filters,expected",
    [
        ({"from": "alice@"}, 2),
        ({"to": "owner@"}, 2),
        ({"subject": "日本"}, 1),
        ({"subject": "meeting", "from": "alice"}, 1),
        ({"text": "bodyword"}, 2),
        ({"has_attachments": True}, 1),
        ({"has_attachments": False}, 1),
        ({"flagged_only": True}, 0),
        ({"unread_only": True}, 2),
        ({"since": "2099-01-01"}, 0),
        ({"before": "2000-01-01"}, 0),
    ],
)
def test_filters(filters, expected):
    assert len(make().search_messages(**filters)["messages"]) == expected


@pytest.mark.parametrize(
    "filters",
    [
        {"subject": ""},
        {"from": "x" * 201},
        {"text": "x\r\nUID STORE 1 +FLAGS (\\Seen)"},
        {"to": "a\x00b"},
        {"subject": "a\x7fb"},
        {"since": "2026-02-30"},
        {"since": "2026-1-01"},
        {"since": "2026-01-01", "before": "2026-01-01"},
        {"text": "word", "since": "2020-01-01"},
        {"text": "word", "since": "2024-01-01", "before": "2025-01-02"},
    ],
)
def test_invalid_filters(filters):
    with pytest.raises(CalendarError) as exc:
        make().search_messages(**filters)
    assert exc.value.code == "INVALID_INPUT"


def test_text_window():
    service = make()
    today = datetime.now(UTC).date()
    assert (
        service.search_messages(text="word")["searched_from"]
        == (today - timedelta(days=90)).isoformat()
    )
    assert service.search_messages()["searched_from"] is None
    service.search_messages(text="word", since="2024-01-01", before="2025-01-01")


def test_scan_cursor_empty_page_and_continuation():
    service = make({"INBOX": [raw(attachment=True)] + [raw()] * 501})
    first = service.search_messages(has_attachments=True, limit=1)
    assert first["messages"] == [] and first["truncated"] and first["next_cursor"]
    second = service.search_messages(has_attachments=True, limit=1, cursor=first["next_cursor"])
    assert len(second["messages"]) == 1 and not second["truncated"]


def test_thread_cross_folder_and_substring_exclusion():
    service = make(
        {
            "INBOX": [raw()],
            "Sent Messages": [raw(mid="<two@example.com>", refs="<one@example.com>")],
            "Archive": [
                raw(mid="<three@example.com>", refs="<two@example.com>"),
                raw().replace(b"<one@example.com>", b"<one@example.com>.evil"),
            ],
        }
    )
    ref = service.search_messages()["messages"][0]["message_ref"]
    result = service.get_thread(ref)
    assert len(result["messages"]) == 3
    assert {r["mailbox"] for r in result["messages"]} == {"inbox", "sent", "archive"}
    assert result["may_be_incomplete"] and result["notice"]
    assert service.get_thread(ref, limit=1)["truncated"]


def test_overview_groups_and_optional_subjects():
    service = make(
        {"INBOX": [raw(), raw(sender="alice@example.com"), raw(sender="Bob <bob@example.com>")]}
    )
    result = service.inbox_overview(max_senders=1)
    assert result["unread_total"] == result["scanned"] == 3
    assert len(result["senders"]) == 1 and result["senders"][0]["unread"] == 2
    assert "subjects" not in result["senders"][0]["untrusted"]
    assert (
        len(service.inbox_overview(include_subjects=True)["senders"][0]["untrusted"]["subjects"])
        == 2
    )


async def test_registered_aliases_and_six_tools():
    async with Client(build_mail_server(make())) as client:
        tools = await client.list_tools()
        assert len(tools) == 6 and all(t.annotations.read_only_hint for t in tools)
        schema = next(t.input_schema for t in tools if t.name == "search_messages")
        assert {
            "from",
            "to",
            "subject",
            "text",
            "since",
            "before",
            "unread_only",
            "flagged_only",
            "has_attachments",
        } <= schema["properties"].keys()
        assert "from_" not in schema["properties"]
        assert (
            len((await client.call_tool("search_messages", {"from": "alice@"})).data["messages"])
            == 2
        )


@pytest.mark.parametrize(
    "token",
    [
        "<a b>",
        '<a"b>',
        "<a(b)>",
        "<a\\b>",
        "<a\x00b>",
        "<日本>",
        "<" + "x" * 254 + ">",
        "<a>.evil",
        "(ALL)",
        "<a\r\nUID SEARCH ALL>",
    ],
)
def test_hostile_thread_ids_ignored(token):
    from icloud_mcp_server.core.mail_search import thread_ids

    assert thread_ids(("References: " + token + "\r\n\r\n").encode()) == []


def test_thread_id_limit_and_local_transitive_closure():
    from icloud_mcp_server.core.mail_search import thread_ids

    assert (
        len(
            thread_ids(
                (
                    "References: "
                    + " ".join(f"<id{i}@example.com>" for i in range(30))
                    + "\r\n\r\n"
                ).encode()
            )
        )
        == 20
    )
    service = make(
        {"INBOX": [raw(mid=f"<id{i}>", refs=f"<id{i - 1}>" if i else None) for i in range(5)]}
    )
    # Start at the oldest message; local closure reaches every descendant.
    ref = service.search_messages()["messages"][-1]["message_ref"]
    result = service.get_thread(ref)
    assert len(result["messages"]) == 5 and not result["truncated"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"since_days": 0},
        {"since_days": 91},
        {"since_days": True},
        {"max_senders": 0},
        {"max_senders": 26},
        {"include_subjects": 1},
    ],
)
def test_overview_input_limits(kwargs):
    with pytest.raises(CalendarError) as exc:
        make().inbox_overview(**kwargs)
    assert exc.value.code == "INVALID_INPUT"


def test_fake_dates_flags_overview_order_and_limits():
    service = make(
        {
            "INBOX": [
                raw(subject=str(i), sender="A <a@example.com>" if i < 4 else "b@example.com")
                for i in range(7)
            ]
        }
    )
    backend = service.backend
    now = datetime.now(UTC)
    for uid in range(1, 8):
        backend.received[("INBOX", uid)] = now - timedelta(days=8 - uid)
    backend.flags[("INBOX", 1)] = ("\\Seen",)
    backend.flags[("INBOX", 7)] = ("\\Flagged",)
    before_flags = dict(backend.flags)
    result = service.inbox_overview(include_subjects=True, since_days=5)
    assert result["unread_total"] == 6 and result["scanned"] == 5
    assert [g["unread"] for g in result["senders"]] == [3, 2]
    assert result["senders"][0]["untrusted"]["subjects"] == ["6", "5", "4"]
    assert len(service.search_messages(flagged_only=True, unread_only=True)["messages"]) == 1
    assert (
        len(
            service.search_messages(
                since=(now.date() - timedelta(days=2)).isoformat(), before=now.date().isoformat()
            )["messages"]
        )
        == 2
    )
    assert backend.flags == before_flags


def test_overview_caps_and_logging_no_terms(caplog):
    import logging

    service = make({"INBOX": [raw()] * 502})
    with caplog.at_level(logging.INFO, logger="icloud_mcp_server.mail"):
        assert service.inbox_overview()["scanned"] == 500
        assert service.inbox_overview()["truncated"]
        service.search_messages(subject="private-search-term", **{"from": "secret@example.com"})
    assert "private-search-term" not in caplog.text and "secret@example.com" not in caplog.text


async def test_tool_logs_never_contain_search_terms(caplog):
    import logging

    service = make()
    with caplog.at_level(logging.DEBUG):
        async with Client(build_mail_server(service)) as client:
            await client.call_tool(
                "search_messages",
                {"subject": "sensitive-search-日本", "from": "hidden@example.com"},
            )
            await client.call_tool("inbox_overview", {"include_subjects": True})
    assert "sensitive-search" not in caplog.text and "hidden@example.com" not in caplog.text
    assert "ALICE@example.com" not in caplog.text and "日本語 meeting" not in caplog.text


def test_smoke_extensions_offline_counts_only(capsys):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "smoke_mail", Path(__file__).parents[2] / "scripts" / "smoke_mail.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    service = make(
        {
            "INBOX": [raw(), raw(mid="<reply>", refs="<one@example.com>", attachment=True)],
            "Sent Messages": [raw()],
        }
    )
    assert module.run(service) == 0
    output = capsys.readouterr().out
    for label in (
        "from_search",
        "japanese_subject",
        "ascii_subject",
        "text_search",
        "thread",
        "overview",
        "attachment_filter",
    ):
        assert label + ":" in output
    assert "all_have_attachments=True" in output and "read status changed by this check=0" in output
    assert all(
        term not in output
        for term in ("ALICE", "example.com", "meeting", "bodyword", "日本", "a.txt")
    )


def test_wrong_mailbox_cursor_and_exclusive_date():
    service = make({"INBOX": [raw(), raw()], "Archive": [raw()]})
    first = service.search_messages(limit=1)
    with pytest.raises(CalendarError) as exc:
        service.search_messages(mailbox="archive", cursor=first["next_cursor"])
    assert exc.value.code == "INVALID_INPUT"
    backend = service.backend
    today = backend.now.date().isoformat()
    assert service.search_messages(before=today)["messages"] == []
    assert len(service.search_messages(since=today)["messages"]) == 2


@pytest.mark.parametrize("limit", [True, 0, 51, "1", 1.5])
def test_thread_and_search_limits(limit):
    service = make()
    ref = service.search_messages()["messages"][0]["message_ref"]
    for call in (
        lambda: service.get_thread(ref, limit=limit),
        lambda: service.search_messages(limit=limit),
    ):
        with pytest.raises(CalendarError) as exc:
            call()
        assert exc.value.code == "INVALID_INPUT"


def test_thread_skips_ambiguous_roles_and_orders_by_internal_date():
    service = make(
        {
            "INBOX": [raw()],
            "Sent": [raw(mid="<sent-a>", refs="<one@example.com>")],
            "Sent Messages": [raw(mid="<sent-b>", refs="<one@example.com>")],
            "Archive": [raw(mid="<archive>", refs="<one@example.com>")],
        }
    )
    service.backend.received[("Archive", 1)] = datetime(2020, 1, 1, tzinfo=UTC)
    ref = service.search_messages()["messages"][0]["message_ref"]
    result = service.get_thread(ref)
    assert [m["mailbox"] for m in result["messages"]] == ["archive", "inbox"]
    assert not result["truncated"]


def test_thread_initial_id_overflow_is_reported():
    refs = " ".join(f"<id{i}>" for i in range(30))
    service = make({"INBOX": [raw(refs=refs)]})
    ref = service.search_messages()["messages"][0]["message_ref"]
    assert service.get_thread(ref)["truncated"]


@pytest.mark.parametrize("value", ["\r", "\n", "\x00", "\x85", "\u202e"])
def test_controls_rejected_before_any_transport(value):
    service = make()

    def fail(*args):
        pytest.fail("Invalid input reached transport")

    service.backend.search_page = fail
    with pytest.raises(CalendarError) as exc:
        service.search_messages(subject="value" + value)
    assert exc.value.code == "INVALID_INPUT"


@pytest.mark.parametrize(
    "failed", ["from", "ascii_subject", "japanese_subject", "text", "has_attachments"]
)
def test_smoke_semantic_failure_returns_error_offline(failed, capsys):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "smoke_mail_semantics", Path(__file__).parents[2] / "scripts" / "smoke_mail.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    service = make({"INBOX": [raw()], "Sent Messages": [raw()]})
    search = service.search_messages

    def broken_search(*args, **kwargs):
        page = search(*args, **kwargs)
        is_failure = failed in kwargs
        if failed in {"ascii_subject", "japanese_subject"}:
            term = kwargs.get("subject", "")
            is_failure = bool(term) and term.isascii() == (failed == "ascii_subject")
        if is_failure:
            if failed == "has_attachments":
                return search()
            return {**page, "messages": [], "next_cursor": None}
        return page

    service.search_messages = broken_search
    assert module.run(service) == 1
    output = capsys.readouterr().out
    assert "errors: none" not in output
    assert all(term not in output for term in ("example.com", "meeting", "bodyword", "日本"))


def smoke_module():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "smoke_mail_regressions", Path(__file__).parents[2] / "scripts" / "smoke_mail.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("successful", [False, True])
def test_smoke_text_samples_longest_word_and_aggregates(successful, capsys):
    from collections import Counter

    module = smoke_module()
    service = make()
    opened = [
        {"message_ref": f"ref{i}", "untrusted": {"body": f"tiny short {word} " + "z" * 21}}
        for i, word in enumerate(
            ("longestone", "longesttwo", "longestthree", "longestfour", "longestfive", "longestsix")
        )
    ]
    terms = []
    search = service.search_messages

    def text_search(*args, **kwargs):
        if "text" not in kwargs:
            return search(*args, **kwargs)
        terms.append(kwargs["text"])
        # One nonempty unrelated result; a later sample may actually find its message.
        refs = ["unrelated"] if len(terms) == 1 else []
        if successful and len(terms) == 2:
            refs = ["ref1"]
        return {"messages": [{"message_ref": r} for r in refs], "next_cursor": None}

    service.search_messages = text_search
    errors = Counter()
    module.step2(service, [], opened, errors)
    assert terms == ["longestone", "longesttwo", "longestthree", "longestfour", "longestfive"]
    output = capsys.readouterr().out
    assert (
        f"text_search: tried=5 found={int(successful)} any_results={1 + int(successful)}" in output
    )
    assert bool(errors) == (not successful)
    assert all(word not in output for word in terms)


def test_smoke_attachment_timings_limit_and_no_unread(capsys, monkeypatch):
    from collections import Counter
    from unittest.mock import Mock

    module = smoke_module()
    now = 0.0
    monkeypatch.setattr(module.time, "monotonic", lambda: now)
    service = Mock()
    service.inbox_overview.return_value = {
        "unread_total": 0,
        "scanned": 0,
        "senders": [],
        "truncated": False,
    }

    def search(**kwargs):
        nonlocal now
        assert kwargs == {"has_attachments": True}
        now += 2
        return {"messages": [{"message_ref": f"ref{i}"} for i in range(8)]}

    def get_message(ref):
        nonlocal now
        now += 3
        return {"attachments": [True]}

    service.search_messages.side_effect = search
    service.get_message.side_effect = get_message
    errors = Counter()
    module.step2(service, [], [], errors)
    output = capsys.readouterr().out
    assert not errors
    assert "no unread mail" in output
    assert "text_search: tried=0 found=0 any_results=0" in output
    assert "attachment_filter: returned=8 duration_ms=2000" in output
    assert (
        "attachment_verification: checked=5 all_have_attachments=True duration_ms=15000" in output
    )
    assert service.get_message.call_count == 5


def test_smoke_up_to_three_thread_candidates(capsys):
    from collections import Counter

    module = smoke_module()
    service = make({"INBOX": [raw(mid=f"<reply{i}>", refs="<root>") for i in range(4)]})
    rows = service.search_messages()["messages"]
    opened = [service.get_message(r["message_ref"]) for r in rows]
    module.step2(service, rows, opened, Counter())
    output = capsys.readouterr().out
    assert len(re.findall(r"thread: candidate=[123] members=\d+ duration_ms=\d+", output)) == 3


def test_smoke_counts_each_reason_once_per_message_in_each_folder(capsys):
    module = smoke_module()
    msg = EmailMessage()
    msg.set_content("ordinary bodyword")
    html = '<style>p{display:none}</style><p style="opacity:var(--x)">ordinary bodyword</p>'
    msg.add_alternative(html, subtype="html")
    msg.add_alternative(html, subtype="html")
    service = make({"INBOX": [msg.as_bytes()] * 2, "Sent Messages": [msg.as_bytes()]})
    assert module.run(service) == 0
    output = capsys.readouterr().out
    for role, count in (("inbox", 2), ("sent", 1)):
        for reason in ("unsupported_selector", "css_function"):
            assert f"{role} incomplete_reason {reason}={count}" in output
        for reason in (
            "oversize_sheet",
            "escaped_css",
            "unknown_background",
            "oversize_or_escaped_inline",
        ):
            assert f"{role} incomplete_reason {reason}=0" in output
    assert "bodyword" not in output


def test_thread_subject_candidates_exclude_strangers_and_changed_subject():
    service = make({"INBOX": [
        raw(subject="Topic", mid="<root>"),
        raw(subject="Re: Topic", mid="<reply>", refs="<root>"),
        raw(subject="Topic", mid="<stranger>"),
        raw(subject="Different", mid="<changed>", refs="<root>"),
    ]})
    ref = service.search_messages()["messages"][-1]["message_ref"]
    result = service.get_thread(ref)
    assert [m["message_ref"].split(".")[-1] for m in result["messages"]] == ["1", "2"]
    assert result["may_be_incomplete"]


@pytest.mark.parametrize("subject", ["", "Re: x", "Ｆｗｄ： Ｒｅ： ［タグ］ Re: Fw: [list] 日本語 会議"])
def test_thread_subject_normalization_and_short_fallback(subject):
    service = make({"INBOX": [
        raw(subject=subject, mid="<root>"),
        raw(subject="Re: 日本語 会議", mid="<reply>", refs="<root>"),
        raw(subject="日本語 会議", mid="<stranger>"),
    ]})
    ref = service.search_messages()["messages"][-1]["message_ref"]
    result = service.get_thread(ref)
    assert len(result["messages"]) == 2


@pytest.mark.parametrize("subject, expected", [
    ("Re: Fwd: Fw: [list] Ｒｅ： Ｆｗ： ［タグ］ 日本語", "日本語"),
    ("Re:\u200b [tag] Topic\x00", "Topic"),
    ("Re: " + "a" * 250, "a" * 200),
])
def test_thread_base_subject(subject, expected):
    from icloud_mcp_server.core.mail_search import base_subject

    assert base_subject(subject) == expected


def test_changed_subject_only_other_member_fallback():
    from email.message import EmailMessage

    from icloud_mcp_server.backends.fake_mail import FakeMailBackend
    from icloud_mcp_server.core.mail_models import mailbox_id, message_ref
    root = EmailMessage()
    root["Message-ID"] = "<root@example.com>"
    root["Subject"] = "Original subject"
    root.set_content("body")
    reply = EmailMessage()
    reply["Message-ID"] = "<reply@example.com>"
    reply["In-Reply-To"] = "<root@example.com>"
    reply["Subject"] = "Entirely changed"
    reply.set_content("body")
    backend = FakeMailBackend({"INBOX": [root.as_bytes(), reply.as_bytes()]})
    backend.flags[("INBOX", 1)] = ("\\Answered",)
    messages, _ = backend.get_thread(message_ref(mailbox_id("INBOX"), 17, 1), 50)
    assert {m.uid for m in messages} == {1, 2}

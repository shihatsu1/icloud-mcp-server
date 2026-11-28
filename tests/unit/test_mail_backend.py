"""A recording IMAP transport; no sockets, credentials or mailbox writes."""

import logging
import re
import ssl
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from imapclient.exceptions import LoginError

from icloud_mcp_server.backends.imap_backend import ImapBackend
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_models import message_ref
from icloud_mcp_server.secrets import MailCredentials, MissingCredentials, load_mail_credentials

PASSWORD = "synthetic-password"
RAW_HEADER = b"From: Alice <alice@example.com>\r\nSubject: private-subject\r\n\r\n"
STRUCTURE = (
    [
        (b"TEXT", b"PLAIN", (b"CHARSET", b"UTF-8"), None, None, b"7BIT", 12, 1, None, None),
        (
            b"TEXT",
            b"PLAIN",
            (b"NAME", b"private-name.txt"),
            None,
            None,
            b"BASE64",
            8,
            1,
            None,
            (b"ATTACHMENT", (b"FILENAME", b"private-name.txt")),
        ),
    ],
    b"MIXED",
)


class RecordingClient:
    def __init__(self):
        self.selects = []
        self.fetches = []
        self.logins = 0
        self.validity = 17
        self.flags = (b"\\Seen",)
        self.fail_login = False
        self.drop = False
        self.error = None

    def login(self, user, password):
        self.logins += 1
        if self.fail_login:
            raise LoginError("private-subject alice@example.com " + PASSWORD)

    def capabilities(self):
        return (b"IMAP4REV1", b"UIDPLUS")

    def list_folders(self):
        if self.drop:
            self.drop = False
            raise OSError("private-body")
        if self.error:
            raise self.error
        return [((b"\\Inbox",), b"/", "INBOX")]

    def folder_status(self, name, items):
        return {b"MESSAGES": 3, b"UNSEEN": 0}

    def select_folder(self, folder, readonly=False):
        assert readonly is True
        self.selects.append((folder, readonly))
        return {b"UIDVALIDITY": self.validity, b"EXISTS": 3}

    def search(self, criteria):
        return [1, 2, 3]

    def fetch(self, uids, items):
        self.fetches.append((list(uids), items))
        assert all(
            i in {"RFC822.SIZE", "BODYSTRUCTURE", "FLAGS", "INTERNALDATE", "ENVELOPE"}
            or re.fullmatch(r"BODY\.PEEK\[(?:HEADER|HEADER.FIELDS \(MESSAGE-ID REFERENCES IN-REPLY-TO\)|[1-9][0-9.]*)\]<0\.[0-9]+>", i)
            for i in items
        )
        result = {}
        for uid in uids:
            values = {
                b"RFC822.SIZE": 10000,
                b"BODYSTRUCTURE": STRUCTURE,
                b"FLAGS": self.flags,
                b"INTERNALDATE": datetime(2026, 1, 1, tzinfo=UTC),
                b"ENVELOPE": None,
            }
            for item in items:
                if item.startswith("BODY.PEEK"):
                    section = item.split("[")[1].split("]")[0]
                    values[f"BODY[{section}]<0>".encode()] = (
                        RAW_HEADER
                        if section.startswith("HEADER")
                        else b"private-body"
                        if section == "1"
                        else b"aGVsbG8="
                    )
            result[uid] = values
        return result

    def shutdown(self):
        pass


@pytest.fixture
def setup_backend():
    client = RecordingClient()
    factory = Mock(return_value=client)
    backend = ImapBackend(
        MailCredentials("owner@example.com", "owner", PASSWORD),
        client_factory=factory,
        clock=lambda: 100,
    )
    return backend, client, factory


def test_tls_fetch_and_identity(setup_backend):
    backend, client, factory = setup_backend
    boxes = backend.list_mailboxes()
    page, more = backend.search("inbox", 2, None)
    assert [m.uid for m in page] == [3, 2] and more
    ref = message_ref(boxes[0].mailbox_id, 17, 3)
    msg = backend.get_message(ref)
    assert msg.parts[0].content == b"private-body" and msg.parts[1].content is None
    assert not any("BODY.PEEK[2]" in item for _, items in client.fetches for item in items)
    assert backend.get_attachment(ref, "2").content == b"aGVsbG8="
    assert client.flags == (b"\\Seen",)
    context = factory.call_args.kwargs["ssl_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert backend.moves_supported
    client.validity = 18
    for invalid in (ref, "garbage", ref.replace("msg-", "msg-ff")):
        with pytest.raises(CalendarError) as exc:
            backend.get_message(invalid)
        assert exc.value.code == "NOT_FOUND"


def test_rejected_login_cooldown(setup_backend):
    backend, client, factory = setup_backend
    client.fail_login = True
    for _ in range(2):
        with pytest.raises(CalendarError) as exc:
            backend.list_mailboxes()
        assert exc.value.code == "CREDENTIALS_REJECTED"
        assert PASSWORD not in exc.value.render()
    assert client.logins == 1 and factory.call_count == 1
    backend.clock = lambda: 401
    with pytest.raises(CalendarError):
        backend.list_mailboxes()
    assert client.logins == 2


def test_reconnect_and_sanitized_errors(setup_backend, caplog):
    backend, client, factory = setup_backend
    client.drop = True
    assert backend.list_mailboxes()
    assert factory.call_count == 2
    client.error = RuntimeError("private-subject alice@example.com private-body " + PASSWORD)
    with caplog.at_level(logging.DEBUG), pytest.raises(CalendarError) as exc:
        backend.list_mailboxes()
    assert exc.value.code == "MAIL_UNREACHABLE"
    assert "private-" not in exc.value.render() + caplog.text
    assert PASSWORD not in caplog.text


def test_credentials_do_not_fall_back(monkeypatch):
    keychain = Mock(return_value=None)
    monkeypatch.setattr("icloud_mcp_server.secrets._mail_from_keychain", keychain)
    with pytest.raises(MissingCredentials):
        load_mail_credentials(
            {"ICLOUD_MAIL_ADDRESS": "owner@example.com", "ICLOUD_APP_PASSWORD": PASSWORD}
        )
    keychain.assert_called_once_with("owner@example.com")
    creds = load_mail_credentials(
        {"ICLOUD_MAIL_ADDRESS": "owner@example.com", "ICLOUD_MAIL_APP_PASSWORD": PASSWORD}
    )
    assert creds.imap_user == "owner" and PASSWORD not in repr(creds)


def test_ambiguous_roles_and_special_use_precedence():
    from icloud_mcp_server.backends.imap_backend import assign_roles, resolve
    from icloud_mcp_server.core.mail_models import Mailbox

    boxes = [Mailbox("Sent"), Mailbox("Sent Messages")]
    assign_roles(boxes)
    with pytest.raises(CalendarError) as exc:
        resolve(boxes, "sent")
    assert exc.value.code == "MAILBOX_NOT_FOUND"
    boxes.append(Mailbox("Custom", attributes=("\\Sent",)))
    assign_roles(boxes)
    assert resolve(boxes, "sent").name == "Custom"
    boxes.append(Mailbox("Other", attributes=("\\Sent",)))
    assign_roles(boxes)
    with pytest.raises(CalendarError):
        resolve(boxes, "sent")


def test_rfc2231_structure_name_and_large_body_prefix(setup_backend):
    from icloud_mcp_server.backends.imap_backend import structure_parts
    from icloud_mcp_server.core.mail_models import BODY_CAP

    node = (
        b"TEXT",
        b"PLAIN",
        (b"NAME*", b"utf-8''%E6%97%A5%E6%9C%AC.txt"),
        None,
        None,
        b"7BIT",
        5,
        1,
        None,
        None,
    )
    assert structure_parts(node)[0].name == "日本.txt"
    backend, client, _ = setup_backend
    global STRUCTURE
    original = STRUCTURE
    try:
        STRUCTURE = (b"TEXT", b"PLAIN", None, None, None, b"7BIT", BODY_CAP * 2, 1)
        ref = message_ref(backend.list_mailboxes()[0].mailbox_id, 17, 1)
        msg = backend.get_message(ref)
        assert msg.parts[0].truncated
        assert any(f"<0.{BODY_CAP}>" in item for _, items in client.fetches for item in items)
    finally:
        STRUCTURE = original


def test_library_wire_logs_are_disabled(setup_backend, caplog):
    from types import SimpleNamespace

    backend, client, _ = setup_backend
    client._imap = SimpleNamespace(debug=5)
    backend.list_mailboxes()
    assert client._imap.debug == 0 and client.normalise_times is False
    with caplog.at_level(logging.DEBUG):
        for name in (
            "imapclient",
            "imapclient.imaplib",
            "imapclient.imapclient",
            "imapclient.util",
            "imaplib",
        ):
            logging.getLogger(name).error("private-body " + PASSWORD)
    assert "private-body" not in caplog.text and PASSWORD not in caplog.text


def test_concurrent_reads_share_one_serial_connection(setup_backend):
    import time
    from concurrent.futures import ThreadPoolExecutor

    backend, client, factory = setup_backend
    active = 0
    maximum = 0
    original = client.list_folders

    def folders():
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        time.sleep(0.005)
        result = original()
        active -= 1
        return result

    client.list_folders = folders
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda _: backend.list_mailboxes(), range(8)))
    assert maximum == 1 and factory.call_count == 1


def test_search_fetches_only_page_metadata(setup_backend):
    backend, client, _ = setup_backend
    first, more = backend.search("inbox", 1, None)
    assert more
    assert client.fetches == [
        ([3], ["RFC822.SIZE", "BODYSTRUCTURE", "FLAGS", "INTERNALDATE", "ENVELOPE"])
    ]
    cursor = message_ref(first[0].mailbox.mailbox_id, 17, 3)
    second, _ = backend.search("inbox", 1, cursor)
    assert second[0].uid == 2
    client.validity = 99
    with pytest.raises(CalendarError) as exc:
        backend.search("inbox", 1, cursor)
    assert exc.value.code == "INVALID_INPUT"


def test_garbage_refs_are_rejected_before_login(setup_backend):
    backend, _client, factory = setup_backend
    with pytest.raises(CalendarError) as exc:
        backend.get_message("garbage")
    assert exc.value.code == "NOT_FOUND"
    assert factory.call_count == 0


def test_embedded_raw_multipart_structure_and_plain_priority(setup_backend):
    from icloud_mcp_server.backends.imap_backend import structure_parts
    from icloud_mcp_server.core.mail_models import BODY_CAP

    child = (b"TEXT", b"PLAIN", None, None, None, b"7BIT", 100, 1)
    embedded = (b"MESSAGE", b"RFC822", None, None, None, b"7BIT", 1000, (), (child, b"MIXED"), 2)
    assert [p.content_type for p in structure_parts(embedded)] == ["message/rfc822"]
    backend, client, _ = setup_backend
    original_fetch = client.fetch

    def fetch(uids, items):
        result = original_fetch(uids, items)
        for row in result.values():
            row[b"BODYSTRUCTURE"] = (
                [(b"TEXT", b"HTML", None, None, None, b"7BIT", BODY_CAP, 1), child],
                b"ALTERNATIVE",
            )
        return result

    client.fetch = fetch
    ref = message_ref(backend.list_mailboxes()[0].mailbox_id, 17, 1)
    backend.get_message(ref)
    body_items = [
        item
        for _, items in client.fetches
        for item in items
        if item.startswith("BODY.PEEK") and "HEADER" not in item
    ]
    assert body_items[0].startswith("BODY.PEEK[2]")


def test_multipart_attachment_structure_is_opaque(setup_backend, monkeypatch):
    from icloud_mcp_server.backends.imap_backend import structure_parts

    structure = (
        [STRUCTURE[0][0]],
        b"ALTERNATIVE",
        None,
        (b"ATTACHMENT", (b"FILENAME", b"attached.mime")),
    )
    parts = structure_parts(structure)
    assert len(parts) == 1 and parts[0].attachment
    backend, client, _ = setup_backend
    monkeypatch.setattr(__import__(__name__, fromlist=["STRUCTURE"]), "STRUCTURE", structure)
    ref = message_ref(backend.list_mailboxes()[0].mailbox_id, 17, 1)
    backend.get_message(ref)
    assert all(
        "HEADER" in item
        for _, items in client.fetches
        for item in items
        if item.startswith("BODY.PEEK")
    )


def test_structure_full_filename_risk():
    from icloud_mcp_server.backends.imap_backend import structure_parts
    from icloud_mcp_server.core.mail_parse import attachment_info

    node = list(STRUCTURE[0][1])
    node[9] = (b"ATTACHMENT", (b"FILENAME", ("a" * 196 + ".txt.exe").encode()))
    info = attachment_info(structure_parts(tuple(node))[0])
    assert {"executable", "double_extension"} <= set(info["risk"])
    assert not info["text_available"]


def test_oversized_structure_does_not_block_imap_paging(setup_backend, monkeypatch):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    original = client.fetch

    def fetch(uids, items):
        rows = original(uids, items)
        if 3 in rows:
            rows[3][b"BODYSTRUCTURE"] = ([STRUCTURE[0][0]] * 101, b"MIXED")
        return rows

    monkeypatch.setattr(client, "fetch", fetch)
    service = MailService(backend, MailSettings())
    page = service.search_messages(limit=1)
    assert page["messages"][0]["structure_too_large"]
    with pytest.raises(CalendarError) as exc:
        service.get_message(page["messages"][0]["message_ref"])
    assert exc.value.code == "TOO_LARGE"
    assert service.search_messages(limit=1, cursor=page["next_cursor"])["messages"]


@pytest.mark.parametrize(
    "raw", [b"From: sender@example.com\r\nX-Pad: " + b"a" * 65500, b"From: sender@example.com\r\n"]
)
def test_partial_headers_keep_envelope(setup_backend, monkeypatch, raw):
    from types import SimpleNamespace

    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    monkeypatch.setitem(globals(), "RAW_HEADER", raw)
    original = client.fetch

    def fetch(uids, items):
        rows = original(uids, items)
        for row in rows.values():
            row[b"ENVELOPE"] = SimpleNamespace(
                subject=b"envelope subject",
                reply_to=[SimpleNamespace(name=b"", mailbox=b"reply", host=b"example.com")],
            )
        return rows

    monkeypatch.setattr(client, "fetch", fetch)
    service = MailService(backend, MailSettings())
    ref = service.search_messages()["messages"][0]["message_ref"]
    detail = service.get_message(ref)
    assert detail["headers_truncated"]
    assert detail["untrusted"]["subject"] == "envelope subject"
    assert detail["untrusted"]["from"]["address"] == "sender@example.com"
    assert detail["untrusted"]["reply_to"][0]["address"] == "reply@example.com"
    assert detail["untrusted"]["reply_to_truncated"]


@pytest.mark.parametrize(
    "value", ["日本語", 'a"b\\c(d)', ")", "(UNSEEN)", "x) OR ALL (", 'x" SINCE 01-Jan-2000', "a\\b"]
)
@pytest.mark.parametrize("literal_plus", [False, True])
def test_search_values_are_length_framed_on_real_imapclient_wire(value, literal_plus):
    """Exercise installed IMAPClient 4.3 serialization, with no socket or login."""
    from imapclient import IMAPClient

    from icloud_mcp_server.backends.mail_queries import criteria_for
    from icloud_mcp_server.core.mail_search import validate_filters

    sent = []
    raw = Mock()
    raw._new_tag.return_value = b"TAG1"
    raw.send.side_effect = sent.append
    raw._get_response.return_value = None
    raw._command_complete.return_value = ("OK", [b"1"])
    raw._untagged_response.return_value = ("OK", [b"1"])
    client = object.__new__(IMAPClient)
    client._imap, client.use_uid = raw, True
    client.has_capability = lambda _: literal_plus
    filters = validate_filters({"subject": value, "unread_only": True})
    assert client.search(criteria_for(filters), charset="UTF-8") == [1]
    encoded = value.encode("utf-8")
    expected = (
        b"TAG1 UID SEARCH CHARSET UTF-8 SUBJECT {"
        + str(len(encoded)).encode()
        + (b"+" if literal_plus else b"")
        + b"}\r\n"
        + encoded
        + b" UNSEEN\r\n"
    )
    assert b"".join(sent) == expected
    assert raw._new_tag.call_count == 1


def test_search_criteria_utf8_and_metadata_only(setup_backend):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    calls = []

    def search(criteria, charset=None):
        calls.append((criteria, charset))
        return [1, 2, 3]

    client.search = search
    service = MailService(backend, MailSettings())
    service.search_messages(
        limit=1,
        **{
            "from": 'a"b\\(x)',
            "subject": "日本",
            "to": "owner",
            "unread_only": True,
            "flagged_only": True,
            "since": "2026-01-01",
            "before": "2026-12-01",
        },
    )
    criteria, charset = calls[0]
    assert charset == "UTF-8"
    assert criteria[:6] == ["FROM", b'a"b\\(x)', "TO", b"owner", "SUBJECT", "日本".encode()]
    assert "UNSEEN" in criteria and "FLAGGED" in criteria
    assert all(not item.startswith("BODY.PEEK") for _, items in client.fetches for item in items)
    assert sum(len(uids) for uids, _ in client.fetches) == 1


def test_attachment_scan_bound_last_scanned_cursor_and_unknown(setup_backend):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    client.search = lambda criteria: list(range(1, 1002))
    original = client.fetch

    def fetch(uids, items):
        rows = original(uids, items)
        for row in rows.values():
            row[b"BODYSTRUCTURE"] = ([STRUCTURE[0][0]] * 101, b"MIXED")
        return rows

    client.fetch = fetch
    service = MailService(backend, MailSettings())
    page = service.search_messages(limit=50, has_attachments=False)
    assert page["messages"] == [] and page["truncated"]
    assert page["next_cursor"].endswith(".502")
    assert len(client.fetches) == 10 and sum(len(u) for u, _ in client.fetches) == 500
    assert all(len(u) <= 50 for u, _ in client.fetches)
    assert service.search_messages(limit=1)["messages"][0]["has_attachments"] is None
    assert service.search_messages(has_attachments=True)["messages"] == []


def test_overview_fetches_envelope_only_and_keeps_seen(setup_backend):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    calls = []

    def search(criteria):
        calls.append(criteria)
        return list(range(1, 1002)) if criteria == ["UNSEEN"] else list(range(1, 602))

    client.search = search
    result = MailService(backend, MailSettings()).inbox_overview()
    assert result["unread_total"] == 1001 and result["scanned"] == 500 and result["truncated"]
    assert all(set(items) == {"FLAGS", "INTERNALDATE", "ENVELOPE"} for _, items in client.fetches)
    assert client.flags == (b"\\Seen",)
    assert calls[1][:2] == ["UNSEEN", "SINCE"]


def test_thread_command_bound_and_candidate_caps(setup_backend):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    commands = []
    client.list_folders = lambda: (
        commands.append("LIST")
        or [((), b"/", folder) for folder in ("INBOX", "Sent Messages", "Archive", "Custom")]
    )
    original_select, original_fetch = client.select_folder, client.fetch

    def select(folder, readonly=False):
        commands.append("EXAMINE")
        return original_select(folder, readonly)

    def search(criteria, charset=None):
        commands.append("SEARCH")
        assert all(not isinstance(item, (list, tuple)) for item in criteria)

        assert criteria == ["SUBJECT", b"private-subject"]
        return list(range(1, 152))

    def fetch(uids, items):
        commands.append("FETCH")
        result = original_fetch(uids, items)
        for row in result.values():
            # More than 20 header IDs still reports truncation.
            header = (
                b"Message-ID: <root@example.com>\r\nReferences: "
                + b" ".join(f"<id{i}@example.com>".encode() for i in range(30))
                + b"\r\n\r\n"
            )
            if len(commands) <= 3:
                header = b"Message-ID: <root@example.com>\r\n\r\n"
            row[b"ENVELOPE"] = SimpleNamespace(subject=b"private-subject")
            for key in [k for k in row if k.upper().startswith(b"BODY[HEADER")]:
                del row[key]
            # A server may echo the field list quoted and in another case.
            row[b'Body[Header.Fields ("Message-ID" "References" "In-Reply-To")]<0>'] = header
        return result

    client.select_folder, client.search, client.fetch = select, search, fetch
    ref = message_ref(
        __import__("icloud_mcp_server.core.mail_models", fromlist=["mailbox_id"]).mailbox_id(
            "Custom"
        ),
        17,
        1,
    )
    result = MailService(backend, MailSettings()).get_thread(ref)
    assert len(result["messages"]) == 50 and result["truncated"]
    assert (
        len(commands) + 3 == 22
    )  # plus connection CAPABILITY, LOGIN, authenticated CAPABILITY = 22
    assert commands.count("LIST") == 1
    assert commands.count("SEARCH") == 4 and commands.count("FETCH") == 9
    assert all(len(uids) <= 50 for uids, _ in client.fetches)
    assert all(
        not item.startswith("BODY.PEEK")
        or item == "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES IN-REPLY-TO)]<0.65536>"
        for _, items in client.fetches
        for item in items
    )
    assert client.flags == (b"\\Seen",)
    assert [uids for uids, _ in client.fetches[1:]] == [
        list(range(151, 101, -1)), list(range(101, 51, -1))
    ] * 4
    assert all(
        set(items) == {
            "FLAGS", "INTERNALDATE", "ENVELOPE", "RFC822.SIZE", "BODYSTRUCTURE",
            "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES IN-REPLY-TO)]<0.65536>",
        }
        for _, items in client.fetches
    )


def test_attachment_filter_prefetch_keeps_full_page_cursor(setup_backend):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    client.search = lambda criteria: list(range(1, 1002))
    result = MailService(backend, MailSettings()).search_messages(limit=1, has_attachments=True)
    assert len(result["messages"]) == 1 and result["next_cursor"].endswith(".1001")
    assert [uids for uids, _ in client.fetches] == [list(range(1001, 951, -1))]


def test_sparse_attachment_search_batches_and_scan_limit(setup_backend):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    client.search = lambda criteria: list(range(1, 3002))
    fetch = client.fetch

    def no_attachments(uids, items):
        rows = fetch(uids, items)
        for row in rows.values():
            row[b"BODYSTRUCTURE"] = STRUCTURE[0][0]
        return rows

    client.fetch = no_attachments
    service = MailService(backend, MailSettings())
    first = service.search_messages(limit=1, has_attachments=True)
    assert first["messages"] == [] and first["next_cursor"].endswith(".2502")
    assert len(client.fetches) == 10 and all(len(uids) == 50 for uids, _ in client.fetches)
    second = service.search_messages(limit=1, has_attachments=True, cursor=first["next_cursor"])
    assert second["messages"] == [] and second["next_cursor"].endswith(".2002")
    assert client.fetches[10][0][0] == 2501


def test_attachment_batch_cursor_consumes_only_returned_page(setup_backend):
    from icloud_mcp_server.config import MailSettings
    from icloud_mcp_server.core.mail_service import MailService

    backend, client, _ = setup_backend
    client.search = lambda criteria: list(range(1, 102))
    service = MailService(backend, MailSettings())
    first = service.search_messages(limit=1, has_attachments=True)
    second = service.search_messages(limit=1, has_attachments=True, cursor=first["next_cursor"])
    assert first["messages"][0]["message_ref"].endswith(".101")
    assert second["messages"][0]["message_ref"].endswith(".100")
    assert first["next_cursor"].endswith(".101") and second["next_cursor"].endswith(".100")
    assert [len(uids) for uids, _ in client.fetches] == [50, 50]


@pytest.mark.parametrize("literal_plus", [False, True])
def test_thread_flat_criteria_on_real_imapclient_wire(setup_backend, literal_plus, monkeypatch):
    from imapclient import IMAPClient

    backend, stub, _ = setup_backend
    monkeypatch.setitem(globals(), "RAW_HEADER", b"Message-ID: <one@example.com>\r\n\r\n")
    sent = []
    raw = Mock()
    raw._new_tag.return_value = b"TAG1"
    raw.send.side_effect = sent.append
    raw._get_response.return_value = None
    raw._command_complete.return_value = ("OK", [b"1"])
    raw._untagged_response.return_value = ("OK", [b"1"])
    client = object.__new__(IMAPClient)
    client._imap, client.use_uid = raw, True
    client.has_capability = lambda _: literal_plus
    criteria_seen = []

    def search(criteria):
        criteria_seen.append(criteria)
        return client.search(criteria)

    stub.search = search
    ref = message_ref(backend.list_mailboxes()[0].mailbox_id, 17, 1)
    backend.get_thread(ref, 50)
    assert criteria_seen
    assert all(not isinstance(item, (list, tuple)) for c in criteria_seen for item in c)
    # Validate every token and literal boundary, including the final literal's CRLF.
    expected = b""
    for criteria in criteria_seen:
        expected += b"TAG1 UID SEARCH "
        for i, item in enumerate(criteria):
            if i:
                expected += b" "
            if isinstance(item, bytes):
                expected += (
                    b"{"
                    + str(len(item)).encode()
                    + (b"+" if literal_plus else b"")
                    + b"}\r\n"
                    + item
                )
            else:
                expected += item.encode("ascii")
        expected += b"\r\n"
    wire = b"".join(sent)
    assert wire == expected
    assert b"(" not in wire and b")" not in wire and b" )" not in wire
    assert criteria_seen[0] == ["HEADER", "References", b"<one@example.com>"]


def test_unexpected_exception_warns_class_only_once(setup_backend, caplog):
    backend, client, _ = setup_backend
    client.error = RuntimeError("sensitive message", "sensitive argument")
    with (
        caplog.at_level(logging.WARNING, logger="icloud_mcp_server.mail"),
        pytest.raises(CalendarError) as exc,
    ):
        backend.list_mailboxes()
    assert exc.value.code == "MAIL_UNREACHABLE"
    records = [r for r in caplog.records if r.name == "icloud_mcp_server.mail"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage() == "RuntimeError"
    assert records[0].exc_info is None and records[0].stack_info is None
    assert "sensitive" not in caplog.text


def test_thread_empty_folder_skips_search(setup_backend, monkeypatch):
    backend, client, _ = setup_backend
    monkeypatch.setitem(globals(), "RAW_HEADER", b"Message-ID: <root>\r\n\r\n")
    client.list_folders = lambda: [((), b"/", n) for n in ("INBOX", "Archive")]
    def select(folder, readonly=False):
        assert readonly
        return {b"UIDVALIDITY": 17, b"EXISTS": 1 if folder == "INBOX" else 0}
    client.select_folder = select
    client.search = Mock(return_value=[1])
    from icloud_mcp_server.core.mail_models import mailbox_id
    backend.get_thread(message_ref(mailbox_id("INBOX"), 17, 1), 50)
    client.search.assert_called_once_with(["HEADER", "References", b"<root>"])
    assert client.flags == (b"\\Seen",)


def test_thread_japanese_subject_utf8_literal(setup_backend):
    from icloud_mcp_server.core.mail_models import mailbox_id
    backend, client, _ = setup_backend
    original = client.fetch
    def fetch(uids, items):
        rows = original(uids, items)
        for row in rows.values():
            row[b"ENVELOPE"] = SimpleNamespace(subject=b"=?utf-8?b?UmU6IOaXpeacrOiqng==?=")
        return rows
    client.fetch = fetch
    client.search = Mock(return_value=[1])
    backend.get_thread(message_ref(mailbox_id("INBOX"), 17, 1), 50)
    client.search.assert_called_once_with(["SUBJECT", "日本語".encode()], charset="UTF-8")
    assert client.flags == (b"\\Seen",)


def test_thread_fallback_command_bound_flat_ids(setup_backend):
    from icloud_mcp_server.core.mail_models import mailbox_id
    backend, client, _ = setup_backend
    commands = []
    client.list_folders = lambda: (commands.append("LIST") or [((), b"/", name) for name in ("INBOX", "Sent Messages", "Archive", "Custom")])
    original_select, original_fetch = client.select_folder, client.fetch
    def select(folder, readonly=False):
        commands.append("EXAMINE")
        return original_select(folder, readonly)
    def search(criteria, charset=None):
        commands.append("SEARCH")
        assert all(not isinstance(i, (list, tuple)) for i in criteria)
        if criteria[0] != "SUBJECT":
            assert criteria == ["OR", "OR", "HEADER", "Message-ID", b"<root@example.com>", "HEADER", "References", b"<root@example.com>", "HEADER", "In-Reply-To", b"<root@example.com>"]
        return list(range(1, 152))
    def fetch(uids, items):
        commands.append("FETCH")
        rows = original_fetch(uids, items)
        for uid, row in rows.items():
            row[b"ENVELOPE"] = SimpleNamespace(subject=b"private-subject")
            row[b"FLAGS"] = (b"\\Answered",)
            header = b"Message-ID: <root@example.com>\r\n\r\n" if uid == 1 else f"Message-ID: <stranger{uid}@example.com>\r\n\r\n".encode()
            for key in [k for k in row if k.upper().startswith(b"BODY[HEADER")]:
                row[key] = header
        return rows
    client.select_folder, client.search, client.fetch = select, search, fetch
    messages, truncated = backend.get_thread(message_ref(mailbox_id("Custom"), 17, 1), 50)
    assert len(messages) == 1 and truncated
    assert len(commands) + 3 == 38
    assert commands.count("SEARCH") == 8 and commands.count("FETCH") == 17

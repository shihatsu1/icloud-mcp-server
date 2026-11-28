"""A recording IMAP transport; no sockets, credentials or mailbox writes."""

import logging
import re
import ssl
from datetime import UTC, datetime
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
        return {b"UIDVALIDITY": self.validity}

    def search(self, criteria):
        return [1, 2, 3]

    def fetch(self, uids, items):
        self.fetches.append((list(uids), items))
        assert all(
            i in {"RFC822.SIZE", "BODYSTRUCTURE", "FLAGS", "INTERNALDATE", "ENVELOPE"}
            or re.fullmatch(r"BODY\.PEEK\[(?:HEADER|[1-9][0-9.]*)\]<0\.[0-9]+>", i)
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
                        if section == "HEADER"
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

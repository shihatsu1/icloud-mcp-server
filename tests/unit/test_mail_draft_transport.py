"""Recording IMAP transport exercises real append/move implementation without sockets."""

import imaplib
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from icloud_mcp_server.backends.imap_backend import ImapBackend
from icloud_mcp_server.backends.mail_mutations import response_code, uid_mapping
from icloud_mcp_server.config import MailSettings
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_compose import compose, validate
from icloud_mcp_server.core.mail_models import mailbox_id, message_ref
from icloud_mcp_server.core.mail_service import MailService
from icloud_mcp_server.secrets import MailCredentials


class Transport:
    def __init__(self, fault=None, move=False):
        self.fault, self.move_cap = fault, move
        self.boxes = {"Drafts": {}, "Trash": {}, "Sent": {}}
        self.commands = []
        self.selected = "Drafts"
        self.flags = {}

    def login(self, *_):
        self.commands.append(("login",))

    def capabilities(self):
        return (b"UIDPLUS", b"MOVE", b"UNSELECT") if self.move_cap else (b"UIDPLUS", b"UNSELECT")

    def list_folders(self):
        return [((), b"/", name) for name in self.boxes]

    def folder_status(self, folder, _):
        return {b"MESSAGES": len(self.boxes[folder]), b"UNSEEN": 0}

    def select_folder(self, folder, readonly=False):
        self.commands.append(("select", folder, readonly))
        self.selected = folder
        return {b"UIDVALIDITY": 17, b"EXISTS": len(self.boxes[folder])}

    def fetch(self, uids, items):
        self.commands.append(("fetch", self.selected, tuple(uids), tuple(items)))
        if self.fault == "verify_copy" and self.selected == "Trash":
            return {}
        rows = {}
        for uid in uids:
            raw = self.boxes[self.selected].get(uid)
            if raw is None:
                continue
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            env = SimpleNamespace(
                **{
                    key: [
                        SimpleNamespace(
                            mailbox=a.split("@")[0].encode(), host=a.split("@")[1].encode()
                        )
                        for _, a in getaddresses([str(msg.get(key, ""))])
                        if "@" in a
                    ]
                    for key in ("to", "cc", "bcc")
                }
            )
            row = {
                b"RFC822.SIZE": len(raw),
                b"BODYSTRUCTURE": (
                    b"TEXT",
                    b"PLAIN",
                    (b"CHARSET", b"utf-8"),
                    None,
                    None,
                    b"BASE64",
                    len(raw),
                    1,
                ),
                b"FLAGS": self.flags.get((self.selected, uid), ()),
                b"ENVELOPE": env,
            }
            for item in items:
                if item.startswith("BODY.PEEK"):
                    if "[HEADER]" in item:
                        row[b'BODY[HEADER]<0>'] = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                    else:
                        row[b'Body[""]<0>'] = raw
            rows[uid] = row
        return rows

    def search(self, criteria, charset=None):
        self.commands.append(("search", self.selected, criteria))
        assert all(not isinstance(i, (list, tuple)) for i in criteria)
        if criteria[0] == "HEADER":
            if self.fault == "ambiguous_append":
                return [1, 2]
            return [uid for uid, raw in self.boxes[self.selected].items() if criteria[2] in raw]
        return list(self.boxes[self.selected])

    def _normalise_folder(self, folder):
        return folder.encode("ascii")

    def _raw_command(self, command, args, uid=True):
        assert command == b"APPEND" and uid is False
        assert args[1] == b"(\\Draft \\Seen)"
        if self.fault == "reject_append":
            self.commands.append(("append", args[0].decode()))
            return "NO", [b"refused secret text"]
        if self.fault == "bad_append":
            self.commands.append(("append", args[0].decode()))
            return "BAD", [b"refused secret text"]
        return "OK", [self.append(args[0].decode(), args[2], ("\\Draft", "\\Seen"))]

    def append(self, folder, raw, flags):
        self.commands.append(("append", folder))
        if self.fault == "reject_append":
            raise imaplib.IMAP4.error("NO secret content")
        uid = max(self.boxes[folder], default=0) + 1
        # Like iCloud (seen 2026-11-28): the stored message gains one trailing CRLF.
        self.boxes[folder][uid] = raw + getattr(self, "suffix", b"\r\n")
        self.flags[(folder, uid)] = tuple(f.encode() for f in flags)
        if self.fault == "lost_append":
            raise OSError("secret body")
        if self.fault in {"missing_appenduid", "ambiguous_append"}:
            return b"APPEND done"
        return f"[APPENDUID 17 {uid}] APPEND done".encode()

    def copy(self, uids, destination):
        self.commands.append(("copy", self.selected, tuple(uids)))
        assert len(uids) == 1
        if self.fault == "copy":
            raise OSError("secret body")
        uid = uids[0]
        new_uid = max(self.boxes[destination], default=0) + 1
        self.boxes[destination][new_uid] = self.boxes[self.selected][uid]
        if self.fault == "missing_copyuid":
            return b"COPY done"
        if self.fault == "wrong_copyuid":
            return f"[COPYUID 17 {uid + 1} {new_uid}] done".encode()
        if self.fault == "wrong_validity":
            return f"[COPYUID 18 {uid} {new_uid}] done".encode()
        return f"[COPYUID 17 {uid} {new_uid}] done".encode()

    def move(self, uids, destination):
        self.commands.append(("move", self.selected, tuple(uids)))
        answer = self.copy(uids, destination)
        del self.boxes[self.selected][uids[0]]
        return answer

    def add_flags(self, uids, flags, silent=False):
        self.commands.append(("store", tuple(uids), tuple(flags), silent))
        assert silent
        if self.fault == "store":
            raise OSError("private content")
        self.flags[(self.selected, uids[0])] = (b"\\Draft", b"\\Seen", b"\\Deleted")

    def uid_expunge(self, uids):
        self.commands.append(("uid_expunge", tuple(uids)))
        assert len(uids) == 1
        if self.fault == "expunge":
            raise OSError("private content")
        if self.fault != "verify_gone":
            del self.boxes[self.selected][uids[0]]

    def unselect_folder(self):
        self.commands.append(("unselect",))

    def close_folder(self):
        pytest.fail("CLOSE is forbidden")

    def expunge(self, *args):
        pytest.fail("Only uid_expunge is allowed")

    def shutdown(self):
        self.commands.append(("shutdown",))


def setup(fault=None, *, enabled=True, move=False):
    client = Transport(fault, move)
    backend = ImapBackend(
        MailCredentials("owner@example.com", "owner", "synthetic"),
        allow_writes=enabled,
        client_factory=lambda *a, **k: client,
    )
    service = MailService(
        backend, MailSettings(mail_from_addresses=("owner@example.com",), allow_mail_writes=enabled)
    )
    return client, backend, service


def draft_bytes():
    return compose(
        validate(
            {"to": ["owner@example.com"], "body_text": "secret body", "subject": "secret subject"},
            ("owner@example.com",),
        )
    )[0]


def test_preview_transport_no_mutations():
    client, _, service = setup()
    service.preview_create_draft(to=["owner@example.com"], body_text="private")
    assert not any(
        c[0] in {"append", "copy", "store", "uid_expunge"} or c[:1] == ("select",) and c[2] is False
        for c in client.commands
    )


@pytest.mark.parametrize(
    "fault,expected",
    [
        (None, "applied"),
        ("missing_appenduid", "applied"),
        ("lost_append", "unknown"),
        ("ambiguous_append", "unknown"),
        ("reject_append", "not_applied"),
        ("bad_append", "not_applied"),
    ],
)
def test_append_outcomes_no_retry(fault, expected, caplog):
    client, _, service = setup(fault)
    p = service.preview_create_draft(
        to=["owner@example.com"], body_text="secret body", subject="secret subject"
    )
    result = service.confirm_change(p["confirm_token"])
    assert result["result"] == expected
    service.confirm_change(p["confirm_token"])
    assert sum(c[0] == "append" for c in client.commands) == 1
    assert all(c[2] for c in client.commands if c[0] == "select")
    assert all(s not in caplog.text for s in ("secret body", "secret subject", "owner@example.com"))


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "copy",
        "missing_copyuid",
        "wrong_copyuid",
        "wrong_validity",
        "verify_copy",
        "store",
        "expunge",
        "verify_gone",
    ],
)
def test_safe_move_transport(fault):
    client, backend, _ = setup(fault)
    client.boxes["Drafts"][1] = draft_bytes()
    client.flags[("Drafts", 1)] = (b"\\Draft", b"\\Seen")
    ref = message_ref(mailbox_id("Drafts"), 17, 1)
    if fault:
        with pytest.raises(CalendarError):
            backend.safe_move(ref, "trash")
    else:
        assert backend.safe_move(ref, "trash") == message_ref(mailbox_id("Trash"), 17, 1)
    expunges = [c for c in client.commands if c[0] == "uid_expunge"]
    assert all(c == ("uid_expunge", (1,)) for c in expunges)
    if fault in {"copy", "missing_copyuid", "wrong_copyuid", "wrong_validity", "verify_copy"}:
        assert not any(c[0] == "store" for c in client.commands)
        assert client.flags[("Drafts", 1)] == (b"\\Draft", b"\\Seen")
    if fault is None:
        assert 1 not in client.boxes["Drafts"] and client.boxes["Trash"][1]
    if fault in {"copy", "missing_copyuid", "wrong_copyuid", "store", "expunge"}:
        assert ("unselect",) in client.commands or ("shutdown",) in client.commands


def test_move_capability_and_trash_guard():
    client, backend, _ = setup(move=True)
    client.boxes["Drafts"][1] = draft_bytes()
    moved = backend.safe_move(message_ref(mailbox_id("Drafts"), 17, 1), "trash")
    assert any(c[0] == "move" for c in client.commands)
    assert not any(c[0] in {"store", "uid_expunge"} for c in client.commands)
    previous = len(client.commands)
    with pytest.raises(CalendarError) as exc:
        backend.safe_move(moved, "drafts")
    assert exc.value.code == "SOURCE_IS_TRASH"
    assert not any(
        c[0] in {"move", "copy", "store", "uid_expunge"} for c in client.commands[previous:]
    )


def test_backend_guard_prevents_connection():
    client, backend, _ = setup(enabled=False)
    for action in (
        lambda: backend.append_draft(b"content"),
        lambda: backend.safe_move("invalid", "trash"),
    ):
        with pytest.raises(CalendarError) as exc:
            action()
        assert exc.value.code == "WRITES_DISABLED"
    assert client.commands == []


@pytest.mark.parametrize(
    "value", [b"17 1:2", b"17 1,2", b"17 1 2 extra", b"0 1", b"4294967296 1", b"17 0"]
)
def test_uid_code_strict(value):
    assert uid_mapping([value]) is None


def test_imaplib_response_code_storage():
    client = SimpleNamespace(_imap=Mock())
    client._imap.response.return_value = ("APPENDUID", [b"17 42"])
    assert uid_mapping(response_code(client, "APPENDUID", b"OK")) == (17, 42)
    client._imap.response.assert_called_once_with("APPENDUID")


def test_sent_search_each_recipient_flat_and_exact():
    client, _backend, service = setup()
    client.boxes["Sent"][1] = b"To: notnew@example.com\r\nCc: old@example.com\r\n\r\nbody"
    p = service.preview_create_draft(to=["new@example.com", "old@example.com"], body_text="body")
    searches = [c for c in client.commands if c[0] == "search"]
    assert len(searches) == 2
    assert searches[0][2] == [
        "OR",
        "TO",
        b"new@example.com",
        "OR",
        "CC",
        b"new@example.com",
        "BCC",
        b"new@example.com",
    ]
    assert {tuple(item.values()) for item in p["preview"]["recipient_labels"]} == {
        ("new@example.com", "new"),
        ("old@example.com", "sent_before"),
    }


def test_update_preview_transport_no_mutations():
    client, _, service = setup()
    client.boxes["Drafts"][1] = draft_bytes()
    service.preview_update_draft(message_ref(mailbox_id("Drafts"), 17, 1), subject="new")
    assert not any(
        c[0] in {"append", "copy", "store", "uid_expunge"} or c[0] == "select" and c[2] is False
        for c in client.commands
    )


def test_update_without_appenduid_transport():
    client, _, service = setup("missing_appenduid")
    client.boxes["Drafts"][1] = draft_bytes()
    p = service.preview_update_draft(message_ref(mailbox_id("Drafts"), 17, 1), subject="new")
    result = service.confirm_change(p["confirm_token"])
    assert result["result"] == "applied"
    assert len(client.boxes["Drafts"]) == 1 and len(client.boxes["Trash"]) == 1


def test_sent_candidate_cap_newest_and_incomplete():
    client, _, service = setup()
    for uid in range(1, 52):
        client.boxes["Sent"][uid] = b"To: notnew@example.com\r\n\r\nbody"
    client.boxes["Sent"][1] = b"To: new@example.com\r\n\r\nbody"
    p = service.preview_create_draft(to=["new@example.com"], body_text="body")
    assert {w["code"] for w in p["preview"]["warnings"]} == {
        "NEVER_MAILED",
        "SENT_CHECK_INCOMPLETE",
    }
    fetches = [c for c in client.commands if c[0] == "fetch"]
    assert len(fetches) == 1 and fetches[0][2] == tuple(range(51, 1, -1))


def test_safe_move_capability_missing_refuses_before_copy():
    client, backend, _ = setup()
    client.capabilities = lambda: ()
    client.boxes["Drafts"][1] = draft_bytes()
    with pytest.raises(CalendarError) as exc:
        backend.safe_move(message_ref(mailbox_id("Drafts"), 17, 1), "trash")
    assert exc.value.code == "MOVE_UNSUPPORTED"
    assert not any(c[0] in {"copy", "store", "uid_expunge"} for c in client.commands)


def test_unclassified_append_protocol_error_is_unknown():
    client, _, service = setup()
    append = client.append

    def protocol_error(folder, raw, flags):
        append(folder, raw, flags)
        raise imaplib.IMAP4.error("unexpected response after submission")

    client.append = protocol_error
    p = service.preview_create_draft(to=["owner@example.com"], body_text="body")
    result = service.confirm_change(p["confirm_token"])
    assert result["result"] == "unknown"
    assert len(client.boxes["Drafts"]) == 1


def test_installed_imapclient_append_wire_exact_bytes():
    from imapclient import IMAPClient

    from icloud_mcp_server.backends.mail_mutations import append_once

    raw = Mock()
    sent = []
    raw._new_tag.return_value = b"T1"
    raw.send.side_effect = sent.append
    raw._command_complete.return_value = ("OK", [b"[APPENDUID 17 1] done"])
    client = object.__new__(IMAPClient)
    client._imap, client.use_uid, client.folder_encode = raw, True, True
    client.has_capability = lambda _: True
    data = draft_bytes()
    assert append_once(client, "Drafts", data) == b"[APPENDUID 17 1] done"
    wire = b"".join(sent)
    assert (
        wire
        == b'T1 APPEND "Drafts" (\\Draft \\Seen) {'
        + str(len(data)).encode()
        + b"+}\r\n"
        + data
        + b"\r\n"
    )


@pytest.mark.parametrize("code", ["MAILBOX_NOT_FOUND", "WRITES_DISABLED", "APPEND_REJECTED"])
def test_calendar_error_during_append_verification_is_unknown(monkeypatch, code):
    from icloud_mcp_server.core.mail_models import mail_error

    client, backend, service = setup("missing_appenduid")
    p = service.preview_create_draft(to=["owner@example.com"], body_text="body")

    def failed_verification(*args):
        raise mail_error(code)

    monkeypatch.setattr(backend, "_find_appended", failed_verification)
    result = service.confirm_change(p["confirm_token"])
    assert result["result"] == "unknown"
    service.confirm_change(p["confirm_token"])
    assert sum(c[0] == "append" for c in client.commands) == 1
    assert len(client.boxes["Drafts"]) == 1


@pytest.mark.parametrize("failure", ["credentials", "connection"])
def test_append_failure_before_submission_is_not_applied(monkeypatch, failure):
    from icloud_mcp_server.core.mail_models import mail_error

    client, backend, service = setup()
    p = service.preview_create_draft(to=["owner@example.com"], body_text="body")
    connect = backend._connect
    calls = 0

    def fail_append_connection():
        nonlocal calls
        calls += 1
        if calls == 2:  # first connect is confirm's read-only role check
            if failure == "credentials":
                raise mail_error("CREDENTIALS_REJECTED")
            raise OSError("connection unavailable")
        return connect()

    monkeypatch.setattr(backend, "_connect", fail_append_connection)
    assert service.confirm_change(p["confirm_token"])["result"] == "not_applied"
    assert not any(c[0] == "append" for c in client.commands)


@pytest.mark.parametrize(
    "suffix,expected",
    [
        (b"", "applied"),
        (b"\r\n", "applied"),
        (b"\r\n\r\n", "unknown"),
        (b"x", "unknown"),
        (b"\n", "unknown"),
    ],
)
@pytest.mark.parametrize("fault", [None, "missing_appenduid"])
def test_only_one_added_crlf_is_accepted_as_the_saved_draft(suffix, expected, fault):
    client, _, service = setup(fault)
    client.suffix = suffix
    preview = service.preview_create_draft(to=["owner@example.com"], body_text="hello")
    assert service.confirm_change(preview["confirm_token"])["result"] == expected
    assert sum(c[0] == "append" for c in client.commands) == 1


def test_update_works_when_the_server_adds_a_crlf():
    client, _, service = setup()
    first = service.confirm_change(
        service.preview_create_draft(to=["owner@example.com"], body_text="one")["confirm_token"]
    )
    second = service.confirm_change(
        service.preview_update_draft(first["message_ref"], body_text="two")["confirm_token"]
    )
    assert second["result"] == "applied"
    assert second["detail"] == ["Old draft moved to Trash."]
    assert len(client.boxes["Drafts"]) == 1 and len(client.boxes["Trash"]) == 1


def test_sent_copy_seen_once_and_icloud_crlf_verified():
    client, backend, _ = setup()

    def sent_command(command, args, uid=True):
        assert command == b"APPEND" and uid is False
        assert args[1] == b"(\\Seen)"
        return "OK", [client.append(args[0].decode(), args[2], ("\\Seen",))]

    client._raw_command = sent_command
    assert backend.append_sent(draft_bytes(), mailbox_id("Sent"))
    assert client.flags[("Sent", 1)] == (b"\\Seen",)
    assert sum(c[0] == "append" for c in client.commands) == 1
    assert all(c[2] for c in client.commands if c[0] == "select")


def test_sent_append_lost_reply_is_never_retried():
    client, backend, _ = setup("lost_append")

    def sent_command(command, args, uid=True):
        assert args[1] == b"(\\Seen)"
        return "OK", [client.append(args[0].decode(), args[2], ("\\Seen",))]

    client._raw_command = sent_command
    with pytest.raises(CalendarError) as exc:
        backend.append_sent(draft_bytes(), mailbox_id("Sent"))
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert sum(c[0] == "append" for c in client.commands) == 1


def test_raw_metadata_caps_and_structure_checked_before_peek():
    client, backend, _ = setup()
    client.boxes["Drafts"][1] = draft_bytes()
    ref = message_ref(mailbox_id("Drafts"), 17, 1)
    original = client.fetch

    def metadata(uids, items):
        rows = original(uids, items)
        if "BODYSTRUCTURE" in items:
            rows[1][b"BODYSTRUCTURE"] = ()  # malformed resource must not be downloaded
        return rows

    client.fetch = metadata
    with pytest.raises(CalendarError) as exc:
        backend.read_raw(ref, cap=15 * 1024 * 1024)
    assert exc.value.code == "TOO_LARGE"
    assert not any(any("BODY.PEEK" in i for i in c[3]) for c in client.commands if c[0] == "fetch")


@pytest.mark.parametrize('field', ['To', 'Cc', 'Bcc'])
@pytest.mark.parametrize('recipient,mailed', [
    ('Alice@EXAMPLE.NET', True), ('alice@example.net', False),
])
def test_sent_before_preserves_local_case(field, recipient, mailed):
    client, backend, _ = setup()
    client.boxes['Sent'][1] = f'{field}: Alice@example.net\r\n\r\nbody'.encode()
    assert backend.sent_before(recipient) == (mailed, True)

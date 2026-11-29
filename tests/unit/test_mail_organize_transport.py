"""Recording IMAP safety matrix: no sockets and no automatic retries."""

import re
from unittest.mock import Mock

import pytest
from imapclient import IMAPClient
from imapclient.imap_utf7 import encode

from icloud_mcp_server.backends.imap_backend import ImapBackend
from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_models import mailbox_id, message_ref
from icloud_mcp_server.core.mail_organize import snapshot
from icloud_mcp_server.secrets import MailCredentials
from tests.unit.test_mail_draft_transport import Transport


class OrganizeTransport(Transport):
    def __init__(self, fault=None, move=False):
        super().__init__(fault, move)
        self.boxes.update(INBOX={}, Archive={}, Junk={})
        self.source_selects = 0

    def select_folder(self, folder, readonly=False):
        result = super().select_folder(folder, readonly)
        if folder == "INBOX" and not readonly:
            self.source_selects += 1
            if (
                self.fault == "race_select"
                or self.fault == "race_after_copy"
                and self.source_selects == 2
            ):
                self.flags[("INBOX", 1)] = (b"\\Flagged",)
            if self.fault == "validity_select":
                result[b"UIDVALIDITY"] = 18
        return result

    def fetch(self, uids, items):
        # Unlike the draft fixture, honour every partial fetch and never return bodies for headers.
        self.commands.append(("fetch", self.selected, tuple(uids), tuple(items)))
        if self.fault == "verify_copy" and self.selected == "Trash":
            return {}
        rows = {
            uid: {
                b"RFC822.SIZE": len(self.boxes[self.selected][uid]),
                b"FLAGS": self.flags.get((self.selected, uid), ()),
            }
            for uid in uids
            if uid in self.boxes[self.selected]
        }
        for uid, row in rows.items():
            for key in list(row):
                if isinstance(key, bytes) and key.upper().startswith(b"BODY["):
                    del row[key]
            raw = self.boxes[self.selected][uid]
            for item in items:
                if item.startswith("BODY.PEEK"):
                    section = re.search(r"\[([^]]*)\]", item)[1]
                    cap = int(re.search(r"<0\.(\d+)>", item)[1])
                    data = (
                        raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n" if section == "HEADER" else raw
                    )
                    row[f"BODY[{section}]<0>".encode()] = data[:cap]
            if self.fault == "dest_header" and self.selected == "Trash":
                row[b"BODY[HEADER]<0>"] = b"Subject: changed\r\n\r\n"
            if self.fault == "dest_size" and self.selected == "Trash":
                row[b"RFC822.SIZE"] += 1
            if self.fault == "dest_body" and self.selected == "Trash" and b"BODY[]<0>" in row:
                row[b"BODY[]<0>"] = row[b"BODY[]<0>"][:-1] + b"!"
        return rows

    def add_flags(self, uids, flags, silent=False):
        self.commands.append(("store", tuple(uids), tuple(flags), silent))
        assert silent and len(uids) == 1
        if self.fault == "store":
            raise OSError("private subject")
        if self.fault != "verify_flag":
            key = self.selected, uids[0]
            self.flags[key] = tuple(
                sorted(set(self.flags.get(key, ())) | {f.encode() for f in flags})
            )

    def remove_flags(self, uids, flags, silent=False):
        self.commands.append(("remove_flags", tuple(uids), tuple(flags), silent))
        assert silent and len(uids) == 1
        key = self.selected, uids[0]
        self.flags[key] = tuple(f for f in self.flags.get(key, ()) if f.decode() not in flags)

    def create_folder(self, name):
        self.commands.append(("create", name))
        self.boxes[name] = {}
        if self.fault == "lost_create":
            raise OSError("private folder")


def setup(fault=None, *, large=False, mid=True, move=False, enabled=True):
    c = OrganizeTransport(fault, move)
    raw = (
        b"From: x@example.com\r\nSubject: private subject\r\n"
        + (b"Message-ID: <x@example.com>\r\n" if mid else b"")
        + b"\r\n"
        + b"x" * (30 * 1024 * 1024 if large else 16)
    )
    c.boxes["INBOX"][1] = raw
    b = ImapBackend(
        MailCredentials("owner@example.com", "owner", "synthetic"),
        allow_writes=enabled,
        client_factory=lambda *a, **k: c,
    )
    ref = message_ref(mailbox_id("INBOX"), 17, 1)
    return c, b, ref


def mutations(c):
    return [
        x
        for x in c.commands
        if x[0] in {"copy", "move", "store", "uid_expunge", "remove_flags", "create"}
    ]


@pytest.mark.parametrize("large,mid", [(False, False), (True, True), (True, False)])
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "copy",
        "missing_copyuid",
        "wrong_copyuid",
        "wrong_validity",
        "verify_copy",
        "dest_header",
        "dest_size",
        "store",
        "expunge",
        "verify_gone",
        "race_select",
        "race_after_copy",
        "validity_select",
    ],
)
def test_ordinary_move_fault_matrix(large, mid, fault):
    c, b, ref = setup(fault, large=large, mid=mid)
    old = snapshot(b.inspect_message(ref))
    if fault:
        with pytest.raises(CalendarError):
            b.safe_move(ref, "trash", expected_snapshot=old)
    else:
        dest = b.safe_move(ref, "trash", expected_snapshot=old)
        assert dest == message_ref(mailbox_id("Trash"), 17, 1)
        assert c.boxes["Trash"][1] and not c.boxes["INBOX"]
    commands = mutations(c)
    assert sum(x[0] == "copy" for x in commands) <= 1
    assert [x for x in commands if x[0] == "uid_expunge"] in [[], [("uid_expunge", (1,))]]
    if fault in {
        "copy",
        "missing_copyuid",
        "wrong_copyuid",
        "wrong_validity",
        "verify_copy",
        "dest_header",
        "dest_size",
        "race_select",
        "race_after_copy",
        "validity_select",
    }:
        assert not any(x[0] in {"store", "uid_expunge"} for x in commands)
    if large:
        assert not any(
            "BODY.PEEK[]" in item for cmd in c.commands if cmd[0] == "fetch" for item in cmd[3]
        )


def test_small_message_full_bytes_checked():
    c, b, ref = setup("dest_body", mid=False)
    with pytest.raises(CalendarError):
        b.safe_move(ref, "trash")
    assert not any(x[0] in {"store", "uid_expunge"} for x in mutations(c))


@pytest.mark.parametrize("move", [False, True])
def test_deleted_source_refused(move):
    c, b, ref = setup(move=move)
    c.flags[("INBOX", 1)] = (b"\\Deleted",)
    with pytest.raises(CalendarError) as exc:
        b.safe_move(ref, "trash")
    assert exc.value.code == "MESSAGE_CHANGED"
    assert not mutations(c)


def test_uid_move_path_and_no_uidplus():
    c, b, ref = setup(move=True, mid=False)
    assert b.safe_move(ref, "trash")
    assert any(x[0] == "move" for x in mutations(c))
    assert not any(x[0] in {"store", "uid_expunge"} for x in mutations(c))
    c, b, ref = setup()
    c.capabilities = lambda: ()
    with pytest.raises(CalendarError) as exc:
        b.safe_move(ref, "trash")
    assert exc.value.code == "MOVE_UNSUPPORTED"
    assert not mutations(c)


@pytest.mark.parametrize("flag", ["\\Seen", "\\Flagged"])
@pytest.mark.parametrize("unselect", [False, True])
def test_only_approved_flags_and_release(flag, unselect):
    c, b, ref = setup()
    if not unselect:
        c.capabilities = lambda: (b"UIDPLUS",)
    before = snapshot(b.inspect_message(ref))
    b.set_message_flag(ref, flag, True, expected_snapshot=before)
    assert b.inspect_message(ref).flags == (flag,)
    before = snapshot(b.inspect_message(ref))
    count = len(mutations(c))
    b.set_message_flag(ref, flag, True, expected_snapshot=before)
    assert len(mutations(c)) == count  # no-op does not STORE
    b.set_message_flag(ref, flag, False, expected_snapshot=before)
    assert not b.inspect_message(ref).flags
    if unselect:
        assert ("unselect",) in c.commands
    else:
        assert c.commands[-3][0] == "select" or any(
            x == ("select", "INBOX", True) for x in c.commands
        )


@pytest.mark.parametrize(
    "flag", ["\\Deleted", "\\Answered", "\\Draft", "$MailFlagBit0", "x\r\nEXPUNGE"]
)
def test_flag_injection_denied(flag):
    c, b, ref = setup()
    with pytest.raises(CalendarError) as exc:
        b.set_message_flag(ref, flag, True, expected_snapshot={})
    assert exc.value.code == "INVALID_INPUT"
    assert not mutations(c)


@pytest.mark.parametrize("fault", ["store", "verify_flag", "race_select", "validity_select"])
def test_flag_failures_no_retry_and_release(fault):
    c, b, ref = setup(fault)
    with pytest.raises(CalendarError):
        b.set_message_flag(ref, "\\Seen", True, expected_snapshot=snapshot(b.inspect_message(ref)))
    assert len(mutations(c)) <= 1
    assert ("unselect",) in c.commands


def test_modified_utf7_normalisation_and_create():
    # Exercise the actual installed IMAPClient folder encoder, without constructing a socket.
    client = IMAPClient.__new__(IMAPClient)
    client.folder_encode = True
    name = "日本語 & test"
    assert client._normalise_folder(name) == b'"' + encode(name) + b'"'
    c, b, _ = setup()
    assert b.create_mailbox(name) == mailbox_id(name)
    assert len([x for x in mutations(c) if x[0] == "create"]) == 1


def test_backend_guards_before_connection():
    _, b, ref = setup(enabled=False)
    b.client_factory = Mock(side_effect=AssertionError("must not connect"))
    for action in [
        lambda: b.safe_move(ref, "trash"),
        lambda: b.set_message_flag(ref, "\\Seen", True, expected_snapshot={}),
        lambda: b.create_mailbox("TEST"),
    ]:
        with pytest.raises(CalendarError) as exc:
            action()
        assert exc.value.code == "WRITES_DISABLED"


def test_single_uid_expunge_leaves_unrelated_deleted_message():
    c, b, ref = setup()
    c.boxes["INBOX"][2] = b"Subject: unrelated\r\n\r\nbody"
    c.flags[("INBOX", 2)] = (b"\\Deleted",)
    assert b.safe_move(ref, "trash")
    assert set(c.boxes["INBOX"]) == {2}
    assert c.flags[("INBOX", 2)] == (b"\\Deleted",)
    assert ("uid_expunge", (1,)) in c.commands


def test_oversized_headers_fail_before_mutation():
    c, b, ref = setup(large=True)
    c.boxes["INBOX"][1] = b"X-Long: " + b"x" * 65536 + b"\r\n\r\nbody"
    with pytest.raises(CalendarError) as exc:
        b.safe_move(ref, "trash")
    assert exc.value.code == "TOO_LARGE"
    assert not mutations(c)


def test_draft_cleanup_hash_still_required():
    c, b, ref = setup()
    with pytest.raises(CalendarError) as exc:
        b.safe_move(ref, "trash", expected_hash="wrong")
    assert exc.value.code == "MESSAGE_CHANGED"
    assert not mutations(c)


def test_private_folder_and_wire_errors_never_logged(caplog):
    import logging

    c, b, _ = setup("lost_create")
    with caplog.at_level(logging.DEBUG), pytest.raises(CalendarError) as exc:
        b.create_mailbox("private custom folder")
    assert exc.value.code == "OUTCOME_UNKNOWN"
    assert "private custom folder" not in caplog.text and "private folder" not in caplog.text
    assert [x for x in mutations(c) if x[0] == "create"] == [("create", "private custom folder")]

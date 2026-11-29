"""Offline regressions for IMAP flag identity and session-only Recent state."""

import pytest

from icloud_mcp_server.core.errors import CalendarError
from icloud_mcp_server.core.mail_organize import snapshot
from tests.unit.test_mail_drafts import make_service, preview
from tests.unit.test_mail_organize import setup as organize_service
from tests.unit.test_mail_organize_transport import mutations, setup
from tests.unit.test_mail_send import confirm, draft
from tests.unit.test_mail_send import setup as send_service


@pytest.mark.parametrize("move", [False, True])
@pytest.mark.parametrize("deleted", [b"\\deleted", b"\\DELETED", b"\\dElEtEd"])
def test_case_insensitive_deleted_refuses_flag_preserving_move(monkeypatch, move, deleted):
    c, b, ref = setup(move=move)
    c.flags[("INBOX", 1)] = (deleted,)
    original = c.copy

    def preserving_copy(uids, destination):
        flags = c.flags[(c.selected, uids[0])]
        result = original(uids, destination)
        c.flags[(destination, 1)] = flags
        return result

    monkeypatch.setattr(c, "copy", preserving_copy)
    with pytest.raises(CalendarError) as exc:
        b.safe_move(ref, "trash")
    assert exc.value.code == "MESSAGE_CHANGED"
    assert not mutations(c)
    assert c.boxes["INBOX"] and not c.boxes["Trash"]


def test_move_allows_recent_disappearing_after_copy(monkeypatch):
    c, b, ref = setup()
    c.flags[("INBOX", 1)] = (b"\\Recent", b"$Custom")
    before = snapshot(b.inspect_message(ref))
    original = c.select_folder

    def select(folder, readonly=False):
        result = original(folder, readonly)
        if folder == "INBOX" and not readonly and c.source_selects == 2:
            c.flags[("INBOX", 1)] = (b"$CUSTOM",)
        return result

    monkeypatch.setattr(c, "select_folder", select)
    assert b.safe_move(ref, "trash", expected_snapshot=before)
    assert not c.boxes["INBOX"] and c.boxes["Trash"]


@pytest.mark.parametrize("flag", ["\\Seen", "\\Flagged"])
@pytest.mark.parametrize("value", [False, True])
@pytest.mark.parametrize("extra", [b"$ServerKeyword", b"\\recent", b"\\answered"])
def test_flag_verification_checks_target_and_other_system_flags(monkeypatch, flag, value, extra):
    c, b, ref = setup()
    c.flags[("INBOX", 1)] = () if value else (flag.encode(),)
    original = c.add_flags if value else c.remove_flags

    def store(uids, flags, silent=False):
        original(uids, flags, silent=silent)
        key = ("INBOX", 1)
        c.flags[key] = tuple(f.lower() for f in c.flags[key]) + (extra,)

    monkeypatch.setattr(c, "add_flags" if value else "remove_flags", store)
    before = snapshot(b.inspect_message(ref))
    if extra == b"\\answered":
        with pytest.raises(CalendarError) as exc:
            b.set_message_flag(ref, flag, value, expected_snapshot=before)
        assert exc.value.code == "OUTCOME_UNKNOWN"
    else:
        b.set_message_flag(ref, flag, value, expected_snapshot=before)
        assert (flag in b.inspect_message(ref).flags) == value


def test_summary_and_snapshot_use_canonical_persistent_flags():
    b, s, ref = organize_service()
    b.flags[("INBOX", 1)] = ("\\sEeN", "\\FLAGGED", "\\answered", "\\Recent", "$Tag", "$TAG")
    msg = b.inspect_message(ref)
    assert set(msg.flags) == {"\\Seen", "\\Flagged", "\\Answered", "$tag"}
    assert snapshot(msg)["flags"] == sorted(msg.flags)
    summary = s.get_message(ref)
    assert not summary["unread"] and summary["flagged"] and summary["answered"]
    assert b.list_mailboxes()[0].unread == 0


def test_draft_update_ignores_recent_and_flag_case():
    s = make_service()
    ref = s.confirm_change(preview(s)["confirm_token"], "owner")["message_ref"]
    s.backend.flags[("Drafts", 1)] = ("\\draft", "\\seen", "\\recent", "$Tag")
    p = s.preview_update_draft(ref, subject="new", principal="owner")
    s.backend.flags[("Drafts", 1)] = ("\\DRAFT", "\\SEEN", "$TAG")
    assert s.confirm_change(p["confirm_token"], "owner")["result"] == "applied"


def test_send_recheck_ignores_recent_and_flag_case(tmp_path):
    s, smtp = send_service(tmp_path)
    ref = draft(s)
    s.backend.flags[("Drafts", 1)] = ("\\draft", "\\seen", "\\recent", "$Tag")
    p = s.preview_send_draft(ref)
    s.backend.flags[("Drafts", 1)] = ("\\DRAFT", "\\SEEN", "$TAG")
    assert confirm(s, p)["result"] == "applied"
    assert len(smtp.calls) == 1


def test_thread_preflight_ignores_recent_and_keyword_case():
    b, s, ref = organize_service(3)
    for uid in range(1, 4):
        b.flags[("INBOX", uid)] = ("\\Recent", "$Tag")
    p = s.preview_set_read(ref, read=True, scope="thread")
    for uid in range(1, 4):
        b.flags[("INBOX", uid)] = ("$TAG",)
    assert s.confirm_change(p["confirm_token"])["result"] == "applied"


def test_raw_reads_and_draft_verification_share_flag_normalization(monkeypatch):
    from tests.unit.test_mail_draft_transport import draft_bytes
    from tests.unit.test_mail_draft_transport import setup as draft_transport

    c, b, _ = draft_transport()
    append = c.append

    def append_with_server_flags(folder, raw, flags):
        result = append(folder, raw, flags)
        uid = max(c.boxes[folder])
        c.flags[(folder, uid)] = (b"\\draft", b"\\sEeN", b"\\recent", b"$Tag")
        return result

    monkeypatch.setattr(c, "append", append_with_server_flags)
    raw = draft_bytes()
    ref = b.append_draft(raw)
    assert ref is not None  # APPEND verification must recognize lowercase Draft and Seen.
    content, flags = b.read_raw(ref)
    assert content in (raw, raw + b"\r\n")  # Recording transport models iCloud APPEND.
    assert flags == ("$tag", "\\Draft", "\\Seen")
    assert snapshot(b.inspect_message(ref))["flags"] == list(flags)


@pytest.mark.parametrize("change", ["keyword", "system"])
def test_move_recheck_still_refuses_real_persistent_flag_changes(monkeypatch, change):
    c, b, ref = setup()
    before = snapshot(b.inspect_message(ref))
    original = c.select_folder

    def select(folder, readonly=False):
        result = original(folder, readonly)
        if folder == "INBOX" and not readonly:
            c.flags[("INBOX", 1)] = (b"$New" if change == "keyword" else b"\\answered",)
        return result

    monkeypatch.setattr(c, "select_folder", select)
    with pytest.raises(CalendarError) as exc:
        b.safe_move(ref, "trash", expected_snapshot=before)
    assert exc.value.code == "MESSAGE_CHANGED"
    assert not mutations(c)

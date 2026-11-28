"""Send MIME encoding must preserve text without changing stored drafts."""
from email import policy
from email.parser import BytesParser

import pytest

from icloud_mcp_server.core.mail_outgoing import compose_outgoing


@pytest.mark.parametrize('body,encoding', [
    ('ordinary ASCII', '7bit'),
    ('.\n..dot\nFrom someone\ntrailing  \t', '7bit'),
    ('x' * 998, '7bit'),
    ('x' * 999, 'quoted-printable'),
    ('x' * 20000, 'quoted-printable'),
    ('Hello café\nFrom sender \n.dot ', 'quoted-printable'),
    ('日本語の本文です。' * 100, 'quoted-printable'),
    ('first\r\n.second\r\nFrom sender  \r\n\r\n', '7bit'),
    ('', '7bit'),
])
@pytest.mark.parametrize('attached', [False, True])
def test_outgoing_text_encoding_roundtrip(body, encoding, attached):
    fields = {'from_address': 'owner@example.com', 'to': ['to@example.com'], 'body_text': body}
    attachments = [{'name': 'safe.pdf', 'type': 'application/pdf', 'content': b'opaque\x00\xff'}] if attached else []
    raw, _ = compose_outgoing(fields, attachments, sending=True)
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    text = msg.get_body(preferencelist=('plain',))
    assert text['Content-Transfer-Encoding'] == encoding
    assert text.get_content_charset() == ('us-ascii' if encoding == '7bit' else 'utf-8')
    decoded = text.get_payload(decode=True).decode('utf-8').replace('\r\n', '\n')
    expected = body.replace('\r\n', '\n')
    assert decoded in (expected, expected + '\n')
    assert all(len(line) <= 998 for line in raw.split(b'\r\n'))
    assert raw.isascii()
    assert b'\n' not in raw.replace(b'\r\n', b'')
    if attached:
        part = next(msg.iter_attachments())
        assert part['Content-Transfer-Encoding'] == 'base64'
        assert part.get_payload(decode=True) == attachments[0]['content']
    stored, _ = compose_outgoing(fields, attachments)
    draft = BytesParser(policy=policy.default).parsebytes(stored)
    assert draft.get_body(preferencelist=('plain',))['Content-Transfer-Encoding'] == 'base64'
    assert draft.get_body(preferencelist=('plain',)).get_payload(decode=True) == body.encode()


@pytest.mark.parametrize('name', [None, 'A', 'x' * 100, 'Doe, Jane', '山田 太郎', 'A <B> "C"'])
def test_outgoing_identity_and_unchanged_draft(name, monkeypatch):
    import re
    import socket
    from uuid import UUID

    monkeypatch.setattr(socket, 'getfqdn', lambda: pytest.fail('hostname lookup'))
    fields = {'from_address': 'owner@example.com', 'to': ['to@example.com'], 'body_text': 'ASCII'}
    raw, mid = compose_outgoing(fields, [], sending=True, from_name=name)
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert re.fullmatch(r'<[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}@example.com>', mid)
    assert UUID(mid[1:37]).version == 4
    assert str(msg['Message-ID']) == mid
    assert msg['From'].addresses[0].display_name == (name or '')
    assert msg['From'].addresses[0].addr_spec == 'owner@example.com'
    assert raw.isascii()
    if name and not name.isascii():
        assert b'=?utf-8?' in raw.lower()
    assert not any(h.lower().startswith('x-') for h in msg)
    stored, _ = compose_outgoing(fields, [], from_name=name)
    draft = BytesParser(policy=policy.default).parsebytes(stored)
    assert str(draft['From']) == 'owner@example.com'
    assert draft.get_content_charset() == 'utf-8'
    assert draft['Content-Transfer-Encoding'] == 'base64'


@pytest.mark.parametrize('name', ['', 'x' * 101, 'a\r\nBcc: victim@example.com', 'a\t', 'a\x00', 'a\x7f', 'a\u200b', 'a\u202e'])
def test_from_name_rejected_without_echo(name):
    from icloud_mcp_server.config import MailSettings
    with pytest.raises(ValueError, match='MAIL_FROM_NAME') as error:
        MailSettings.from_env({'MAIL_FROM_NAME': name})
    if name:
        assert name not in str(error.value)


def test_from_name_setting_is_optional_and_preserved():
    from icloud_mcp_server.config import MailSettings
    assert MailSettings.from_env({}).mail_from_name is None
    assert MailSettings.from_env({'MAIL_FROM_NAME': '山田 太郎'}).mail_from_name == '山田 太郎'

"""Only read operations cross the mail transport boundary."""

from __future__ import annotations

from typing import Protocol

from ..core.mail_models import Mailbox, MailMessage, MailPart


class MailBackend(Protocol):
    moves_supported: bool

    def list_mailboxes(self) -> list[Mailbox]: ...
    def search(
        self, mailbox: str, limit: int, cursor: str | None
    ) -> tuple[list[MailMessage], bool]: ...
    def get_message(self, message_ref: str) -> MailMessage: ...
    def get_attachment(self, message_ref: str, attachment_id: str) -> MailPart: ...

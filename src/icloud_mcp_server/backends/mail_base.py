"""Only read operations cross the mail transport boundary."""

from __future__ import annotations

from datetime import date
from typing import Protocol

from ..core.mail_models import Mailbox, MailMessage, MailPart
from ..core.mail_search import SearchFilters


class MailBackend(Protocol):
    moves_supported: bool

    def list_mailboxes(self) -> list[Mailbox]: ...
    def search_page(
        self, mailbox: str, limit: int, cursor: str | None, filters: SearchFilters
    ) -> tuple[list[MailMessage], bool, str | None]: ...
    def get_thread(self, ref: str, limit: int) -> tuple[list[MailMessage], bool]: ...
    def overview(self, mailbox: str, since: date) -> tuple[int, list[MailMessage], bool]: ...
    def get_message(self, message_ref: str) -> MailMessage: ...
    def get_attachment(self, message_ref: str, attachment_id: str) -> MailPart: ...

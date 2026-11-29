"""One-shot, stage-aware SMTP submission; no automatic retry or wire logging.

The caller owns durable reservation and outcome recording. Entering ``data`` is
conservatively the submission boundary: smtplib combines the DATA command, body
transfer and final reply in this method, so an ambiguous exception there must
never make a send retryable.
"""

from __future__ import annotations

import smtplib
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import certifi

from ..core.errors import CalendarError
from ..core.mail_compose import address


@dataclass
class SMTPResult:
    """Public codes only; server reply strings never leave the adapter."""

    result: Literal["applied", "not_applied", "unknown"]
    accepted: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    code: str | None = None


def default_smtp_factory(*args: Any, **kwargs: Any) -> smtplib.SMTP:
    """Kept separate so offline tests can forbid this boundary explicitly."""
    return smtplib.SMTP(*args, **kwargs)


class SMTPBackend:
    def __init__(
        self,
        address: str,
        password: str,
        *,
        smtp_factory: Callable[..., Any] | None = None,
        timeout: float = 30,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.address = address
        self._password = password
        self.smtp_factory = smtp_factory if smtp_factory is not None else default_smtp_factory
        self.timeout = timeout
        self.clock = clock
        self._rejected_until = 0.0
        self._lock = threading.Lock()

    def submit(self, sender: str, recipients: list[str], raw: bytes) -> SMTPResult:
        """Submit sealed bytes exactly once, after TLS, using explicit envelope commands."""
        try:
            address(sender)
            if not 1 <= len(recipients) <= 10 or not isinstance(raw, bytes):
                return SMTPResult("not_applied", code="INVALID_INPUT")
            for recipient in recipients:
                address(recipient)
        except (CalendarError, TypeError, ValueError):
            return SMTPResult("not_applied", code="INVALID_INPUT")
        with self._lock:
            return self._submit(sender, recipients, raw)

    def _submit(self, sender: str, recipients: list[str], raw: bytes) -> SMTPResult:
        if self.clock() < self._rejected_until:
            return SMTPResult("not_applied", code="CREDENTIALS_REJECTED")
        client: Any = None
        submitted = False
        accepted: list[str] = []
        refused: list[str] = []
        try:
            # Password and LOGIN must never cross the connection before STARTTLS.
            context = ssl.create_default_context(cafile=certifi.where())
            context.verify_mode = ssl.CERT_REQUIRED
            context.check_hostname = True
            client = self.smtp_factory(
                "smtp.mail.me.com", 587, timeout=self.timeout, local_hostname="[127.0.0.1]"
            )
            client.debuglevel = 0
            code, _ = client.ehlo()
            if not 200 <= code < 300:
                return SMTPResult("not_applied", code="MAIL_UNREACHABLE")
            code, _ = client.starttls(context=context)
            if code != 220:
                return SMTPResult("not_applied", code="MAIL_UNREACHABLE")
            code, _ = client.ehlo()
            if not 200 <= code < 300:
                return SMTPResult("not_applied", code="MAIL_UNREACHABLE")
            client.login(self.address, self._password)
            code, _ = client.mail(sender)
            if not 200 <= code < 300:
                return SMTPResult("not_applied", code="SEND_REJECTED")
            for recipient in recipients:
                code, _ = client.rcpt(recipient)
                if 200 <= code < 300:
                    accepted.append(recipient)
                elif 400 <= code < 600:
                    refused.append(recipient)
                else:
                    return SMTPResult("not_applied", refused=refused, code="MAIL_UNREACHABLE")
            if not accepted:
                return SMTPResult("not_applied", refused=refused, code="SEND_REJECTED")
            submitted = True
            code, _ = client.data(raw)
            if 200 <= code < 300:
                return SMTPResult("applied", accepted, refused)
            if 400 <= code < 600:
                return SMTPResult("not_applied", refused=refused, code="SEND_REJECTED")
            return SMTPResult("unknown", accepted, refused)
        except smtplib.SMTPResponseException as exc:
            if not submitted and isinstance(exc, smtplib.SMTPAuthenticationError):
                self._rejected_until = self.clock() + 300
                return SMTPResult("not_applied", code="CREDENTIALS_REJECTED")
            if submitted and 400 <= exc.smtp_code < 600:
                return SMTPResult("not_applied", refused=refused, code="SEND_REJECTED")
            return SMTPResult(
                "unknown" if submitted else "not_applied",
                accepted if submitted else [],
                refused,
                None if submitted else "MAIL_UNREACHABLE",
            )
        except Exception:  # noqa: BLE001 - transport exceptions can contain secrets
            # Even unexpected exceptions may embed protocol text, recipients or passwords.
            return SMTPResult(
                "unknown" if submitted else "not_applied",
                accepted if submitted else [],
                refused,
                None if submitted else "MAIL_UNREACHABLE",
            )
        finally:
            if client is not None:
                try:
                    # close(), rather than QUIT, cannot turn an accepted send into failure.
                    client.close()
                except Exception:  # noqa: BLE001, S110 - never log protocol exceptions
                    pass

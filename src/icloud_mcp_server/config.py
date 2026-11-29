"""Settings come from environment variables. Secrets are never read here and never logged."""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

from .core.timezones import get_zone

DEFAULT_TZ = "Asia/Tokyo"
DEFAULT_DISPLAY = ("Asia/Tokyo", "Asia/Manila")


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in (value or "").split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    default_timezone: str = DEFAULT_TZ
    display_timezones: tuple[str, ...] = DEFAULT_DISPLAY
    allow_writes: bool = False
    writable_calendars: frozenset[str] = frozenset()  # by name (kept for compatibility)
    writable_calendar_ids: frozenset[str] = (
        frozenset()
    )  # by stable calendar_id; when set, this wins

    def __post_init__(self) -> None:
        get_zone(self.default_timezone)
        for name in self.display_timezones:
            get_zone(name)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        return cls(
            default_timezone=env.get("DEFAULT_TIMEZONE", DEFAULT_TZ),
            display_timezones=_csv(env.get("DISPLAY_TIMEZONES")) or DEFAULT_DISPLAY,
            allow_writes=env.get("ALLOW_WRITES", "").lower() in {"1", "true", "yes"},
            writable_calendars=frozenset(_csv(env.get("WRITABLE_CALENDARS"))),
            writable_calendar_ids=frozenset(_csv(env.get("WRITABLE_CALENDAR_IDS"))),
        )


@dataclass(frozen=True)
class MailSettings:
    mail_from_addresses: tuple[str, ...] = ()
    display_timezones: tuple[str, ...] = DEFAULT_DISPLAY
    mail_log: bool = True
    allow_mail_writes: bool = False
    allow_mail_send: bool = False
    mail_sent_copy: str = "append"
    mail_send_store: str = ""
    mail_from_name: str | None = None

    def __post_init__(self) -> None:
        if self.mail_from_name is not None and (
            not 1 <= len(self.mail_from_name) <= 100
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in self.mail_from_name)
        ):
            raise ValueError("MAIL_FROM_NAME must be 1..100 characters without controls or format characters.")
        if self.allow_mail_send and not self.allow_mail_writes:
            raise ValueError("ALLOW_MAIL_SEND requires ALLOW_MAIL_WRITES.")
        if self.mail_sent_copy not in {"none", "append"}:
            raise ValueError("MAIL_SENT_COPY must be none or append.")
        for name in self.display_timezones:
            get_zone(name)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MailSettings:
        env = os.environ if env is None else env
        return cls(
            mail_from_addresses=_csv(env.get("MAIL_FROM_ADDRESSES"))
            or _csv(env.get("ICLOUD_MAIL_ADDRESS")),
            display_timezones=_csv(env.get("DISPLAY_TIMEZONES")) or DEFAULT_DISPLAY,
            mail_log=env.get("MAIL_LOG", "").lower() != "off",
            allow_mail_send=env.get("ALLOW_MAIL_SEND", "").lower() in {"1", "true", "yes", "on"},
            mail_sent_copy=env.get("MAIL_SENT_COPY", "append"),
            mail_send_store=env.get("MAIL_SEND_STORE", ""),
            mail_from_name=env.get("MAIL_FROM_NAME"),
            allow_mail_writes=env.get("ALLOW_MAIL_WRITES", "").lower()
            in {"1", "true", "yes", "on"},
        )

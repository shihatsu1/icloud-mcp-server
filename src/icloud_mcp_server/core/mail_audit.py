"""Metadata-only audit records for mail previews and confirmations."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from functools import wraps
from typing import Any, Concatenate, ParamSpec

from .errors import CalendarError

P = ParamSpec("P")
log = logging.getLogger("icloud_mcp_server.mail")


def emit(message: str, *args: object) -> None:
    """Best effort. A logging failure must never replace a result: an accepted send that raised
    here would be reported as unreachable and invite a second send."""
    try:
        log.info(message, *args)
    except Exception:  # noqa: BLE001, S110 - nowhere safe to report a broken logger
        pass


def audited(
    action: Callable[Concatenate[Any, P], dict[str, Any]],
) -> Callable[Concatenate[Any, P], dict[str, Any]]:
    @wraps(action)
    def call(self: Any, *args: P.args, **kwargs: P.kwargs) -> dict[str, Any]:
        started = time.monotonic()
        status, code, outcome = "ok", "", "not_applied"
        recipients = 0
        for key in ("to", "cc", "bcc"):
            value = kwargs.get(key)
            if isinstance(value, list):
                recipients += len(value)
        count = 0
        try:
            result = action(self, *args, **kwargs)
            outcome = result.get("result", "not_applied")
            preview = result.get("preview") or {}
            fields = preview.get("after", preview)
            if any(k in fields for k in ("to", "cc", "bcc")):
                recipients = sum(len(fields.get(k, [])) for k in ("to", "cc", "bcc"))
            count = len(preview.get("messages", result.get("items", [])))
            code = result.get("code", "")
            if result.get("needs_input"):
                status = "needs_input"
            return result
        except CalendarError as exc:
            status, code = "error", exc.code
            outcome = "unknown" if code == "OUTCOME_UNKNOWN" else "not_applied"
            raise
        except Exception:
            status, code, outcome = "error", "MAIL_UNREACHABLE", "unknown"
            raise
        finally:
            if self.settings.mail_log:
                emit(
                    "tool=%s status=%s code=%s outcome=%s recipients=%d count=%d duration_ms=%d",
                    action.__name__,
                    status,
                    code,
                    outcome,
                    recipients,
                    count,
                    (time.monotonic() - started) * 1000,
                )

    return call

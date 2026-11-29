"""Mail-only token inspection and a shared memory budget; calendar tokens are unchanged."""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from typing import Any

from .errors import CalendarError
from .mail_models import mail_error
from .writes import PendingChange, PendingStore, _token_key

PENDING_BYTES = 30 * 1024 * 1024


def _size(value: Any) -> int:
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, dict):
        return sum(_size(k) + _size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sum(_size(v) for v in value)
    return 16


class MailPendingStore(PendingStore):
    def __init__(self, clock: Callable[[], float] = time.time, *, max_confirms: int = 20):
        super().__init__(clock, max_confirms=max_confirms)
        self._issue_lock = threading.Lock()

    def issue(self, change: PendingChange) -> tuple[str, float]:
        with self._issue_lock:
            return self._issue_bounded(change)

    def _issue_bounded(self, change: PendingChange) -> tuple[str, float]:
        with self._lock:
            self._purge(self._clock())
            changes = {c.operation_id: c for c, _ in self._pending.values()}
            changes.update({k: r.change for k, r in self._records.items() if r.change})
            if (
                sum(_size(c.payload) for c in changes.values()) + _size(change.payload)
                > PENDING_BYTES
            ):
                raise mail_error("PREVIEW_MEMORY_LIMIT")
        return super().issue(change)


def inspect_token(
    store: PendingStore, token: str, principal: str | None, *, sending: bool
) -> PendingChange:
    """Validate tool and principal before consuming; used tokens are inspected too."""
    with store._lock:
        entry = store._pending.get(token)
        record = store._records.get(store._used.get(_token_key(token), ""))
        change = entry[0] if entry else record.change if record else None
        if change is None or change.principal != principal or (change.action == "send") != sending:
            raise CalendarError(
                "TOKEN_INVALID", "This token is invalid for this confirmation tool."
            )
        if not change.intact():
            raise CalendarError("TOKEN_INVALID", "The sealed preview is invalid.")
        return copy.deepcopy(change)

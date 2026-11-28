"""Fail-closed, atomic send quotas and duplicate claims.

A reservation without a settled outcome is unknown. No mail content or identifiers are
stored: only hashes, timestamps and outcomes. This store is separate from OAuth state.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast

from .errors import CalendarError

_HASH = re.compile(r'[0-9a-f]{64}\Z')
T = TypeVar('T')
State = dict[str, Any]


def _unavailable() -> CalendarError:
    return CalendarError('SEND_STORE_UNAVAILABLE', 'The durable send store is unavailable.')


def message_id_key(message_id: str) -> str:
    return hashlib.sha256(message_id.encode('utf-8')).hexdigest()


def content_key(
    from_address: str, to: Sequence[str], cc: Sequence[str], bcc: Sequence[str],
    subject: str, body_text: str, attachment_hashes: Sequence[str] = (),
) -> str:
    """Hash canonical allowed fields, independent of MIME, Date and Message-ID."""
    body = body_text.replace('\r\n', '\n').replace('\r', '\n').rstrip('\n')
    # Conservatively merge local-part case too: a false duplicate is safer than a resend.
    fields = [from_address.casefold(), sorted(a.casefold() for a in to),
              sorted(a.casefold() for a in cc), sorted(a.casefold() for a in bcc), subject, body,
              list(attachment_hashes)]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


class SendLedger(Protocol):
    def check(self, content_key: str, message_id_hash: str) -> dict[str, int]: ...
    def reserve(self, content_key: str, message_id_hash: str, recipients: int) -> str: ...
    def settle(self, claim_id: str, outcome: str) -> None: ...


def _empty() -> State:
    return {'version': 1, 'claims': {}}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _unavailable()
        result[key] = value
    return result


def _validate(state: Any) -> State:
    if not isinstance(state, dict) or set(state) != {'version', 'claims'}:
        raise _unavailable()
    if type(state['version']) is not int or state['version'] != 1 or not isinstance(state['claims'], dict):
        raise _unavailable()
    for claim, record in state['claims'].items():
        if not isinstance(claim, str) or not _HASH.fullmatch(claim) or not isinstance(record, dict):
            raise _unavailable()
        if set(record) != {'content_key', 'message_id_hash', 'time', 'outcome'}:
            raise _unavailable()
        if any(not isinstance(record[k], str) or not _HASH.fullmatch(record[k])
               for k in ('content_key', 'message_id_hash')):
            raise _unavailable()
        stamp = record['time']
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < 0:
            raise _unavailable()
        if record['outcome'] not in (None, 'applied', 'unknown'):
            raise _unavailable()
    return cast(State, state)


class _Ledger:
    def __init__(self, *, now: Callable[[], float] = time.time) -> None:
        self._now = now

    def _atomic(self, update: Callable[[State], T]) -> T:
        raise NotImplementedError

    def _clock(self) -> float:
        stamp = self._now()
        if not math.isfinite(stamp) or stamp < 0:
            raise _unavailable()
        return stamp

    @staticmethod
    def _hashes(content: str, message: str) -> None:
        if not _HASH.fullmatch(content) or not _HASH.fullmatch(message):
            raise _unavailable()

    def _check(self, state: State, content: str, message: str, now: float) -> dict[str, int]:
        self._hashes(content, message)
        hour = day = 0
        expired = []
        for claim, record in state['claims'].items():
            age = now - record['time']
            # Future timestamps are retained and count: clock rollback must not open quotas.
            retention = 30 * 86400 if record['outcome'] == 'applied' else 86400
            if age >= retention:
                expired.append(claim)
                continue
            # Content expires after a day; retain applied claims for the draft's 30-day block.
            if ((record['content_key'] == content and age < 86400)
                    or record['message_id_hash'] == message):
                code = 'ALREADY_SENT' if record['outcome'] == 'applied' else 'SEND_UNKNOWN_PENDING'
                raise CalendarError(code, 'This message already has a durable send claim.')
            hour += age < 3600
            day += age < 86400
        for claim in expired:
            del state['claims'][claim]
        return {'this_hour': max(0, 5 - hour), 'today': max(0, 20 - day)}

    def check(self, content_key: str, message_id_hash: str) -> dict[str, int]:
        return self._atomic(lambda state: self._check(state, content_key, message_id_hash, self._clock()))

    def reserve(self, content_key: str, message_id_hash: str, recipients: int) -> str:
        if type(recipients) is not int or recipients < 1 or recipients > 10:
            raise CalendarError('TOO_MANY_RECIPIENTS', 'A send needs between one and ten recipients.')
        def update(state: State) -> str:
            now = self._clock()
            remaining = self._check(state, content_key, message_id_hash, now)
            if not remaining['this_hour'] or not remaining['today']:
                raise CalendarError('RATE_LIMITED', 'The rolling send limit has been reached.')
            claim = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
            state['claims'][claim] = {'content_key': content_key, 'message_id_hash': message_id_hash,
                                     'time': now, 'outcome': None}
            return claim
        return self._atomic(update)

    def settle(self, claim_id: str, outcome: str) -> None:
        if outcome not in ('applied', 'not_applied', 'unknown'):
            raise _unavailable()
        def update(state: State) -> None:
            record = state['claims'].get(claim_id)
            if record is None:
                raise _unavailable()
            previous = record['outcome']
            # Settlement cannot erase a known send, nor release a previously uncertain send.
            if previous is not None and previous != outcome:
                raise _unavailable()
            if outcome == 'not_applied':
                del state['claims'][claim_id]
            else:
                record['outcome'] = outcome
        self._atomic(update)


class MemorySendLedger(_Ledger):
    """Test-only implementation; deliberately absent from the environment selector."""
    def __init__(self, *, now: Callable[[], float] = time.time) -> None:
        super().__init__(now=now)
        self._state = _empty()
        self._lock = threading.Lock()

    def _atomic(self, update: Callable[[State], T]) -> T:
        with self._lock:
            return update(self._state)


class FileSendLedger(_Ledger):
    """Local durable ledger. Lock a stable sidecar; replace and fsync the data file."""
    def __init__(self, path: str, *, now: Callable[[], float] = time.time) -> None:
        super().__init__(now=now)
        self.path = Path(path)
        if not self.path.is_absolute():
            raise ValueError('The send ledger path must be absolute.')

    @contextmanager
    def _locked(self) -> Iterator[None]:
        descriptor = os.open(str(self.path) + '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _read(self) -> State:
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return _empty()
        with os.fdopen(descriptor, 'r', encoding='utf-8') as stream:
            # Bound decoding as well as stored claims; a corrupt huge file fails closed.
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000:
            raise _unavailable()
        return _validate(json.loads(raw, object_pairs_hook=_unique_object))

    def _write(self, state: State) -> None:
        temporary: str | None = None
        try:
            descriptor, temporary = tempfile.mkstemp(prefix='.send-ledger-', dir=self.path.parent)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(state, stream, separators=(',', ':'), allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                os.unlink(temporary)

    def _atomic(self, update: Callable[[State], T]) -> T:
        try:
            with self._locked():
                state = self._read()
                result = update(state)
                self._write(state)
                return result
        except CalendarError:
            raise
        except Exception:  # noqa: BLE001 -- storage and SDK errors must fail closed without details.
            raise _unavailable() from None


class FirestoreSendLedger(_Ledger):
    """One-document transactions serialize claims across all service instances."""
    def __init__(self, env: Mapping[str, str], *, now: Callable[[], float] = time.time) -> None:
        super().__init__(now=now)
        self._project = env.get('GOOGLE_CLOUD_PROJECT') or None
        self._database = env.get('FIRESTORE_DATABASE') or None
        self._client: Any = None
        self._client_lock = threading.Lock()

    def _atomic(self, update: Callable[[State], T]) -> T:
        try:
            # Lazy by design: constructing a mail service must not load Google libraries or credentials.
            from google.cloud import firestore
            with self._client_lock:
                if self._client is None:
                    self._client = firestore.Client(project=self._project, database=self._database)
            document = self._client.collection('icloud-mcp-mail-send').document('ledger')
            transaction = self._client.transaction()
            def apply(transaction: Any) -> T:
                snapshot = document.get(transaction=transaction)
                state = _validate(snapshot.to_dict()) if snapshot.exists else _empty()
                result = update(state)
                transaction.set(document, state)
                return result
            runner: Callable[[Any], T] = firestore.transactional(apply)
            return runner(transaction)
        except CalendarError:
            raise
        except Exception:  # noqa: BLE001 -- storage and SDK errors must fail closed without details.
            raise _unavailable() from None


def ledger_from_env(env: Mapping[str, str]) -> SendLedger:
    backend = env.get('MAIL_SEND_STORE', '').strip()
    if backend == 'firestore':
        return FirestoreSendLedger(env)
    if backend.startswith('file:') and Path(backend[5:]).is_absolute():
        return FileSendLedger(backend[5:])
    raise ValueError('MAIL_SEND_STORE must be firestore or file:<absolute path>.')

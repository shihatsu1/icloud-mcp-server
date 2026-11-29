"""Send orchestration: checks, durable claim, one submission, durable settlement."""

from __future__ import annotations

import hashlib
import json
import secrets
from email import policy
from email.parser import BytesParser
from typing import Any, Protocol

from .errors import CalendarError
from .mail_audit import audited
from .mail_drafts import DRAFT_NOTICE, MailDrafts
from .mail_models import mail_error, parse_ref
from .mail_outgoing import SEND_RAW_CAP, attachment_descriptors, compose_outgoing, parse_send_draft
from .mail_pending import inspect_token
from .send_ledger import SendLedger, content_key, message_id_key
from .writes import OperationRecord, Outcome, PendingChange


class SendTransport(Protocol):
    def submit(self, sender: str, recipients: list[str], raw: bytes) -> Any: ...


class MailSend(MailDrafts):
    smtp: SendTransport | None
    send_ledger: SendLedger | None

    def _send_enabled(self) -> tuple[SendTransport, SendLedger]:
        if not self.settings.allow_mail_send:
            raise mail_error("SEND_DISABLED")
        if self.smtp is None or self.send_ledger is None:
            raise mail_error("SEND_STORE_UNAVAILABLE")
        return self.smtp, self.send_ledger

    @audited
    def preview_send_draft(
        self, message_ref: str, *, principal: str | None = None
    ) -> dict[str, Any]:
        with self._draft_lock:
            _, ledger = self._send_enabled()
            box = self._role("drafts")
            if parse_ref(message_ref)[0] != box:
                raise mail_error("NOT_FOUND")
            raw, flags = self.backend.read_raw(message_ref, cap=SEND_RAW_CAP)
            fields, attachments, ignored, draft_mid = parse_send_draft(
                raw, self.settings.mail_from_addresses
            )
            descriptors = attachment_descriptors(attachments)
            key = content_key(
                fields["from_address"],
                fields["to"],
                fields["cc"],
                fields["bcc"],
                fields["subject"],
                fields["body_text"],
                [a["sha256"] for a in descriptors],
            )
            mid_key = message_id_key(draft_mid)
            sends_left = ledger.check(key, mid_key)
            warnings, labels = self._warnings(fields)
            if fields.get("in_reply_to"):
                from .mail_replies import origin_warnings

                try:
                    original = self.backend.find_original(fields["in_reply_to"])
                except Exception:  # noqa: BLE001 - fail closed on recipient origin knowledge
                    original = None
                if original is None:
                    warnings.append(
                        {
                            "code": "ORIGINS_UNKNOWN",
                            "text": "The original message could not be found; recipient origins are unknown.",
                        }
                    )
                else:
                    warnings.extend(origin_warnings(fields, original))
            origin_addresses = {
                w.get("address") for w in warnings if w["code"] == "FROM_MESSAGE_HEADER"
            }
            for label in labels:
                if label["label"] == "new" and label["address"] in origin_addresses:
                    label["label"] = "from_message"
            if (
                fields["subject"].lower().startswith("fwd:")
                or "---------- Forwarded message ----------" in fields["body_text"]
            ):
                warnings.append(
                    {
                        "code": "FORWARDING",
                        "text": "The message content goes to the listed recipients.",
                    }
                )
            needed = [r["address"] for r in labels if r["label"] not in {"own", "sent_before"}]
            outgoing, mid = compose_outgoing(
                fields, attachments, sending=True, from_name=self.settings.mail_from_name
            )
            outgoing_from = str(BytesParser(policy=policy.default).parsebytes(
                outgoing, headersonly=True
            )["From"])
            move = self.backend.moves_supported
            trash = self._role("trash") if move else None
            sent = self._role("sent") if self.settings.mail_sent_copy == "append" else None
            after = [
                "the draft moves to Trash" if move else "the draft stays in Drafts",
                "a copy is saved to Sent"
                if sent
                else "no copy is saved to Sent: iCloud does not save one itself",
            ]
            if not move:
                warnings.append(
                    {
                        "code": "OLD_DRAFT_STAYS",
                        "text": "Safe moving is unsupported; the sent draft stays in Drafts.",
                    }
                )
            preview = {
                **fields,
                "from": outgoing_from,
                "action": "send",
                "attachments": descriptors,
                "warnings": warnings,
                "recipient_labels": labels,
                "needs_confirmation": needed,
                "sends_left": sends_left,
                "after_sending": after,
                "ignored_headers": ignored,
                "untrusted_fields": [*fields, "from", "attachments", "ignored_headers"],
            }
            change = PendingChange(
                "send",
                box,
                event_id=message_ref,
                principal=principal,
                operation_id=secrets.token_hex(8),
                payload={
                    "raw": outgoing,
                    "raw_hash": hashlib.sha256(outgoing).hexdigest(),
                    "draft_hash": hashlib.sha256(raw).hexdigest(),
                    "draft_flags": sorted(flags),
                    "fields": fields,
                    "needs_confirmation": needed,
                    "content_key": key,
                    "message_id_key": mid_key,
                    "message_id": mid,
                    "trash": trash,
                    "sent": sent,
                },
            )
            token, expires = self.store.issue(change)
            return {
                "needs_input": None,
                "question": None,
                "preview": preview,
                "confirm_token": token,
                "operation_id": change.operation_id,
                **self._preview_expiry(expires),
                "notice": DRAFT_NOTICE
                + " Only confirm_send sends; accepted does not mean delivered. Never retry an uncertain send.",
            }

    def _send_record(
        self,
        change: PendingChange,
        outcome: Outcome,
        accepted: list[str],
        refused: list[str],
        detail: list[str],
        *,
        replayed: bool = False,
    ) -> dict[str, Any]:
        result = {
            "result": outcome,
            "operation_id": change.operation_id,
            "replayed": replayed,
            "accepted": accepted,
            "refused": refused,
            "detail": detail,
            "message": "Accepted by iCloud for processing; delivery is not guaranteed. It can still be rejected later with a bounce message in the Inbox."
            if outcome == "applied"
            else "It may have been sent. Do not retry; check Mail and the recipient."
            if outcome == "unknown"
            else "Nothing was sent.",
        }
        self.store.settle(
            OperationRecord(
                change.operation_id,
                "send",
                outcome,
                json.dumps(result),
                change=change,
                principal=change.principal,
                at=self.store._clock(),
            )
        )
        return result

    @audited
    def confirm_send(
        self,
        confirm_token: str,
        *,
        to: list[str],
        cc: list[str],
        bcc: list[str],
        subject: str,
        confirm_new_addresses: list[str],
        principal: str | None = None,
    ) -> dict[str, Any]:
        with self._draft_lock:
            smtp, ledger = self._send_enabled()
            sealed = inspect_token(self.store, confirm_token, principal, sending=True)
            p = sealed.payload
            if (
                any(
                    p["fields"][k] != v
                    for k, v in (("to", to), ("cc", cc), ("bcc", bcc), ("subject", subject))
                )
                or p["needs_confirmation"] != confirm_new_addresses
            ):
                raise mail_error("CONFIRM_MISMATCH")
            redeemed = self.store.redeem(confirm_token, principal)
            if redeemed.record:
                if redeemed.record.outcome == "in_progress":
                    return {
                        "result": "unknown",
                        "operation_id": sealed.operation_id,
                        "replayed": True,
                        "accepted": [],
                        "refused": [],
                        "detail": ["Do not retry."],
                        "message": "A submission is in progress or uncertain. Check Mail; do not retry.",
                    }
                result: dict[str, Any] = json.loads(redeemed.record.message)
                result["replayed"] = True
                return result
            change = redeemed.change
            assert change is not None
            try:
                raw, flags = self.backend.read_raw(change.event_id or "", cap=SEND_RAW_CAP)
                if (
                    self._role("drafts") != change.calendar_id
                    or hashlib.sha256(raw).hexdigest() != p["draft_hash"]
                    or sorted(flags) != p["draft_flags"]
                ):
                    raise mail_error("MESSAGE_CHANGED")
                if hashlib.sha256(p["raw"]).hexdigest() != p["raw_hash"]:
                    raise mail_error("TOKEN_INVALID")
                recipients = [*to, *cc, *bcc]
                claim = ledger.reserve(p["content_key"], p["message_id_key"], len(recipients))
            except CalendarError as exc:
                self._send_record(change, "not_applied", [], [], [])
                if exc.code == "NOT_FOUND":
                    raise mail_error("MESSAGE_CHANGED") from None
                raise
            except Exception:  # noqa: BLE001 - no SMTP call without a verified durable claim
                self._send_record(change, "not_applied", [], [], [])
                raise mail_error("SEND_STORE_UNAVAILABLE") from None
            try:
                sent = smtp.submit(p["fields"]["from_address"], recipients, p["raw"])
                outcome: Outcome = sent.result
                accepted, refused, code = sent.accepted, sent.refused, sent.code
            except Exception:  # noqa: BLE001 - unknown transport failure never authorizes retry
                outcome, accepted, refused, code = "unknown", [], [], None
            detail = []
            try:
                ledger.settle(claim, outcome)
            except Exception:  # noqa: BLE001 - submission may have succeeded and the original claim persists
                outcome = "unknown"
                detail.append("Send outcome could not be durably recorded. Do not retry.")
            if outcome == "applied":
                if p["sent"]:
                    try:
                        if not self.backend.append_sent(p["raw"], p["sent"]):
                            detail.append("Sent copy uncertain; check Mail. Nothing was retried.")
                        else:
                            detail.append("Sent copy saved.")
                    except Exception:  # noqa: BLE001 - accepted send remains applied
                        detail.append("Sent copy uncertain; check Mail. Nothing was retried.")
                if p["trash"] and self.backend.moves_supported:
                    try:
                        self.backend.safe_move(
                            change.event_id or "",
                            p["trash"],
                            expected_hash=p["draft_hash"],
                            expected_flags=p["draft_flags"],
                        )
                        detail.append("Draft moved to Trash.")
                    except Exception:  # noqa: BLE001 - cleanup never triggers SMTP
                        detail.append(
                            "Draft cleanup uncertain; check Drafts and Trash. Nothing was retried."
                        )
                else:
                    detail.append("OLD_DRAFT_STAYS")
            result = self._send_record(change, outcome, accepted, refused, detail)
            if outcome == "not_applied" and code:
                result["code"] = code
                # Keep the fixed error code on replay too.
                self.store.settle(
                    OperationRecord(
                        change.operation_id,
                        "send",
                        outcome,
                        json.dumps(result),
                        change=change,
                        principal=change.principal,
                        at=self.store._clock(),
                    )
                )
            return result

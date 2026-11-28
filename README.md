# icloud-mcp-server

A hosted MCP server that lets **Claude** read, and with your confirmation change, the owner's **iCloud** Calendar from anywhere: browser, phone, desktop. Say "add dentist Friday 3pm" in a Claude chat and it lands in your calendar after you approve an exact preview. **Read-only by default.**

> **Status (2026-11-03): live on Google Cloud Run for one owner, connected to claude.ai.** Reads and previewed writes work on the calendars the owner listed. Hardened on the `hardening-2026-11` branch (not yet deployed): see [docs/reviews/](docs/reviews/) and [docs/FEATURES.md](docs/FEATURES.md) for exactly what is and is not supported.

**ChatGPT:** the owner uses ChatGPT's native iCloud Calendar and Mail plugins separately. This server no longer ships any ChatGPT-specific setup, callback URLs or roadmap; it serves Claude (generic MCP/OAuth behavior is unchanged).

## What it is

- **Single owner.** Sign-in goes through a GitHub OAuth App and only the owner's numeric GitHub ID is accepted ([SECURITY.md](SECURITY.md)).
- **CalDAV to iCloud** with an app-specific password kept in Secret Manager. That password cannot be limited to calendar only; read the blast-radius section of [docs/DESIGN.md](docs/DESIGN.md).
- **Preview, then confirm.** `preview_create_event`, `preview_update_event` and `preview_delete_event` write nothing and return an exact preview with a one-time token and an `operation_id`. `confirm_change` is the only tool that writes; it answers `applied`, `not_applied` or `unknown` and never silently retries.
- **Untrusted text is labelled** (`untrusted` fields, a notice on every result). This reduces prompt-injection risk; it does not remove it.

## Not built

A local EventKit mode is **not built**: `helper/` is a placeholder and `spike/` only tests macOS Calendar permission. There are no invitations or RSVP, and this is not full Google Calendar parity.

## iCloud Mail (in progress, not deployed)

A separate "iCloud Mail" server mode (`--service mail`, `ENABLE_MAIL=true`) built from the same code. Six read tools are enabled by default. **Step 5 adds opt-in organising alongside replies, forwards and sending:** `ALLOW_MAIL_WRITES=true` registers draft create/update, reply/reply-all/forward previews, and `confirm_change`. Replies and forwards save drafts only; nothing is marked answered. Confirmation saves a plain-text draft to iCloud Drafts; updating moves the old version to Trash using verified UID moves. If safe moves are unsupported, the preview warns that the old draft stays. Unauthenticated writes and sends are refused. `ALLOW_MAIL_SEND=true` separately enables `preview_send_draft` and `confirm_send`, requires writes and `MAIL_SEND_STORE=firestore` or `file:/absolute/path`. Sending is irreversible. The same write switch adds move/trash/archive, Seen, Flagged and top-level folder previews through `confirm_change`. One confirmation covers one message or a sealed same-folder thread of at most 50; every message is preflighted before changes begin. On the first failure, stop without rollback or retry and report each item. Nothing is removed from Trash. Mail is not deployed. Optional `MAIL_FROM_NAME` sets the outgoing From display name (1–100 characters, no control or format characters), shown in the sealed send preview; the envelope sender and stored drafts keep the bare address.

Offline fault tests cover the write path, and drafts were verified on real iCloud 2026-11-28 (owner-run `scripts/smoke_drafts.py`). Owner-run only: `ICLOUD_TEST_WRITES=yes ICLOUD_MAIL_ADDRESS=<primary> .venv/bin/python scripts/smoke_drafts.py`. This writes test drafts to the primary address and moves only this run's versions to Trash, recording Message-IDs before each append in the ignored `tests/integration/.mail_ledger.jsonl`. It prints counts, booleans, capability facts, durations and codes only. Do not run it without the owner's approval.

Organising is offline verified only; real iCloud remains **UNVERIFIED**. Owner-run only after approval: `ICLOUD_TEST_WRITES=yes ICLOUD_MAIL_ADDRESS=<primary> .venv/bin/python scripts/smoke_organize.py`. This keeps a top-level `TEST` folder, creates one primary-address test draft with a durable pre-append identity ledger, moves Drafts → TEST → Archive → Trash, and checks read/flag changes. It never sends, retries an uncertain change, deletes a folder, or removes anything from Trash. On failure it prints possible locations as booleans.

Sending uses verified STARTTLS to smtp.mail.me.com:587, with the full mail address as login. Every send requires a faithful Drafts message, a full preview, repeated recipients/subject and explicit confirmation of never-mailed addresses. The outgoing bytes are sealed at preview; Bcc appears only in the envelope. A durable hash-only claim prevents resends across restarts and enforces 5/hour, 20/day and 10 recipients. Identical content blocks a new send for 24 hours for accepted and unknown outcomes alike, even from a new draft. The same draft (Message-ID key) stays blocked for 30 days when accepted, 24 hours when unknown/unsettled; records are retained for those draft windows. Unknown outcomes count toward quotas; future timestamps remain blocked and count on clock rollback. Never retry an unknown send. File ledgers are for local durable disks, Firestore for Cloud Run (`GOOGLE_CLOUD_PROJECT`, `FIRESTORE_DATABASE` as OAuth state).

`MAIL_SENT_COPY=none` is the default: this server adds no Sent copy. `append` adds one verified `\Seen` copy after SMTP acceptance, then the draft moves to Trash if supported. Cleanup problems remain `applied` with detail and never resend. Whether iCloud itself saves SMTP mail to Sent is **UNVERIFIED**. Owner-run only, after approval: `ICLOUD_TEST_SEND=yes ICLOUD_MAIL_ADDRESS=<primary> .venv/bin/python scripts/smoke_send.py`. It sends at most one email to the primary address, uses ignored `tests/integration/.send_ledger.json`, polls read-only for up to 60 seconds, and verifies the duplicate claim. It must never be run automatically.

It needs its own app-specific password (`ICLOUD_MAIL_APP_PASSWORD`, or Keychain service `icloud-mcp-server-mail`), `ICLOUD_MAIL_ADDRESS`, and optionally `ICLOUD_IMAP_USER` and `MAIL_LOG=off`. `scripts/probe_mail.py` is a read-only capability check. Design: [docs/MAIL_DESIGN.md](docs/MAIL_DESIGN.md); tools: [docs/MAIL_TOOLS.md](docs/MAIL_TOOLS.md); risks: [SECURITY.md](SECURITY.md).

## Develop

```
uv sync
uv run pytest                                   # offline: fakes plus a local Radicale CalDAV server
uv run ruff check . --extend-ignore EXE002      # EXE002 is exFAT noise on the owner's SSD; CI runs plain `ruff check .`
uv run mypy
```

Real-iCloud tests are opt-in and touch only a calendar named exactly `TEST` ([docs/TESTING.md](docs/TESTING.md)).

## Docs
- [docs/FEATURES.md](docs/FEATURES.md): supported, deferred and out-of-scope features
- [docs/TOOLS.md](docs/TOOLS.md): tools, schemas, outcome states
- [docs/DESIGN.md](docs/DESIGN.md): architecture, trade-offs, blast radius
- [docs/RUNBOOK-CLOUDRUN.md](docs/RUNBOOK-CLOUDRUN.md): first deploy, routine release, rollback
- [docs/TESTING.md](docs/TESTING.md): what is tested and what is not
- [docs/MAIL_DESIGN.md](docs/MAIL_DESIGN.md), [docs/MAIL_TOOLS.md](docs/MAIL_TOOLS.md): iCloud Mail design and tool spec
- [docs/reviews/](docs/reviews/): the 2026-11-03 assessment and the improvement prompt

## License
MIT. Depends on `recurring-ical-events` (LGPL-3.0) as an unmodified library; see `docs/DESIGN.md`.

# icloud-mcp-server

Hosted MCP servers that let **Claude** work with the owner's **iCloud Calendar** and **iCloud Mail** from
anywhere: browser, phone, desktop. Reading is always preview-free; **anything that changes something shows an
exact preview first and happens only after you approve it.** One owner, one code base, two separate services.

| | iCloud Calendar | iCloud Mail |
|---|---|---|
| Protocol to iCloud | CalDAV | IMAP and SMTP |
| Runs as | `--service calendar` (default) | `--service mail` |
| Credential | its own app-specific password | a **separate** app-specific password |
| Default | read-only | read-only |

**Status (2026-11-29).** Both services run on Google Cloud Run and are connected to claude.ai.
- Calendar: reads and previewed writes on the calendars the owner listed.
- Mail: reading, creating a draft and moving a message have been checked through claude.ai. Drafts and
  organising are switched on; **sending is switched off** in the live service.

What is and is not verified: [docs/TESTING.md](docs/TESTING.md) and [docs/FEATURES.md](docs/FEATURES.md).

## What both share
- **Single owner.** Sign-in goes through a GitHub OAuth App and only the owner's numeric GitHub ID is accepted.
  Each service has its own OAuth App, secrets and sign-in state.
- **Preview, then confirm.** `preview_*` tools change nothing and return a one-time, five-minute token.
  Confirm tools answer `applied`, `not_applied` or `unknown`, and never silently retry.
- **Other people's text is labelled `untrusted`.** This reduces prompt-injection risk; it does not remove it.
- An app-specific password cannot be limited to one app: **either password can open Mail, Contacts and
  Calendar.** Read [SECURITY.md](SECURITY.md) before running this.

## iCloud Calendar
List calendars, search events, read an event, find free time; create, update and delete events through
`preview_create_event`, `preview_update_event`, `preview_delete_event` and `confirm_change`. Writes need
`ALLOW_WRITES=true` and an allow-list of calendars. Tools: [docs/TOOLS.md](docs/TOOLS.md).

## iCloud Mail
Tool details: [docs/MAIL_TOOLS.md](docs/MAIL_TOOLS.md). Design and risks:
[docs/MAIL_DESIGN.md](docs/MAIL_DESIGN.md).

| Switch | Adds |
|---|---|
| `ENABLE_MAIL=true` | `list_mailboxes`, `search_messages`, `get_message`, `get_thread`, `inbox_overview`, `get_attachment_text` (small text files only) |
| `ALLOW_MAIL_WRITES=true` | drafts, reply, reply-all, forward (all save a draft only); move, archive and Trash; read and flag status; new folder; `confirm_change` |
| `ALLOW_MAIL_SEND=true` | `preview_send_draft` and `confirm_send`; needs writes and `MAIL_SEND_STORE` |

**Safety rules**
- Reading never marks mail as read.
- "Delete" means move to Trash. Nothing is removed from Trash, and there are no bulk actions, rules,
  forwarding settings or auto-replies.
- One message or one thread (at most 50) per confirmation.
- Sending is a separate confirmation that repeats the recipients and subject. Addresses you have never mailed
  are warned about and must be named.
- Limits: 5 sends an hour, 20 a day, 10 recipients. Identical content is blocked for 24 hours; the same draft
  for 30 days. An `unknown` send is never retried.

**Settings**: `ICLOUD_MAIL_ADDRESS`, `ICLOUD_MAIL_APP_PASSWORD` (or the macOS Keychain service
`icloud-mcp-server-mail`), `ICLOUD_IMAP_USER`, `MAIL_FROM_NAME`, `MAIL_FROM_ADDRESSES`, `MAIL_SEND_STORE`
(`firestore` or `file:/absolute/path`), `MAIL_SENT_COPY` (`append`, the default, or `none`), `MAIL_LOG=off`.

**Things learned from real iCloud**
- "Applied" for a send means iCloud accepted the message, not that it was delivered. It can bounce afterwards
  (`550 5.7.1 [CS101]`). Set `MAIL_FROM_NAME`: delivery worked once the message carried a display name, a
  standard Message-ID and `us-ascii` text (which of the three mattered is not known).
- iCloud does not save SMTP-sent mail to Sent itself (verified 2026-11-29); keep `MAIL_SENT_COPY=append` to save one copy.
- iCloud has `UIDPLUS` but no `MOVE`; a move is copy, verify, then remove only that original.
- Organising and draft updates can take 10 to 25 seconds.

**Real-account checks** are run by the owner only. `scripts/probe_mail.py` and `scripts/smoke_mail.py` are
read-only. `smoke_drafts.py` and `smoke_organize.py` need `ICLOUD_TEST_WRITES=yes`; `smoke_send.py` needs
`ICLOUD_TEST_SEND=yes` and **sends one real email**. All need `ICLOUD_MAIL_ADDRESS`.

## Deploy
- Calendar: [docs/RUNBOOK-CLOUDRUN.md](docs/RUNBOOK-CLOUDRUN.md)
- Mail: [docs/RUNBOOK-MAIL.md](docs/RUNBOOK-MAIL.md) (starts read-only, then switch stages on one at a time)
- Routine release of either: `deploy/cloudrun/release.sh` (`SERVICE=icloud-mcp-mail` for mail)

A release pins traffic to a named revision. After that, changing an environment variable has **no effect until
you route traffic to the new revision**; the runbooks show how.

## Not built
Invitations or RSVP; a local EventKit mode (`helper/` is a placeholder and `spike/` only tests macOS
permission); PDF text from mail attachments; attachment uploads; HTML sending; full Google Calendar or Gmail
parity. ChatGPT is not served: the owner uses ChatGPT's own iCloud plugins.

## Develop

```
uv sync
uv run pytest                                   # offline: fakes plus a local Radicale CalDAV server
uv run ruff check . --extend-ignore EXE002      # EXE002 is exFAT noise on the owner's SSD; CI runs plain `ruff check .`
uv run mypy
```

Real-iCloud calendar tests are opt-in and touch only a calendar named exactly `TEST`
([docs/TESTING.md](docs/TESTING.md)).

## Docs
- [SECURITY.md](SECURITY.md): what is stored where, blast radius, how to revoke
- [docs/FEATURES.md](docs/FEATURES.md): supported, deferred and out-of-scope features
- [docs/TOOLS.md](docs/TOOLS.md), [docs/MAIL_TOOLS.md](docs/MAIL_TOOLS.md): tools, schemas, outcome states
- [docs/DESIGN.md](docs/DESIGN.md), [docs/MAIL_DESIGN.md](docs/MAIL_DESIGN.md): architecture and trade-offs
- [docs/RUNBOOK-CLOUDRUN.md](docs/RUNBOOK-CLOUDRUN.md), [docs/RUNBOOK-MAIL.md](docs/RUNBOOK-MAIL.md): deploy, release, rollback
- [docs/TESTING.md](docs/TESTING.md): what is tested and what is not
- [docs/reviews/](docs/reviews/): the 2026-11-03 assessment and the improvement prompt

## License
MIT. Depends on `recurring-ical-events` (LGPL-3.0) as an unmodified library; see `docs/DESIGN.md`.

# Testing

> **Superseded notes (2026-11-03):** statements below about ChatGPT being "untested" or a goal are historical; custom ChatGPT support was dropped (the owner uses ChatGPT's native iCloud plugins). The "Swift" and "integration against EventKit" rows describe the unbuilt LOCAL mode; the real integration tests are the CalDAV `TEST`-calendar tests described under "Real-account tests".

All fixtures are synthetic. No real calendar names, email addresses or events may be committed.

| Layer | Runs where | What it covers |
|---|---|---|
| unit | CI (Linux) | Time zones: Tokyo to Manila (minus 1 hour); all-day events never shifted; floating times labelled. Free-time interval arithmetic. Confirm tokens: single use, 5-minute TTL, bound to the exact change. Error mapping. Untrusted-text wrapping |
| fixtures | CI | Synthetic `.ics` files under `tests/fixtures/`: weekly series created in Asia/Manila; series with one edited occurrence (RECURRENCE-ID) and one deleted (EXDATE); multi-day all-day event; floating-time event |
| contract | CI | One suite run against the `fake` backend and the `caldav` backend. The CalDAV backend runs against a local Radicale server started in the CI job, so no iCloud account is needed (test tool only, not distributed). **Radicale passing does not prove iCloud compatibility** (python-caldav's docs don't mention iCloud); the opt-in integration run against your own iCloud `TEST` calendar is a launch requirement |
| auth (hosted) | CI | Unauthenticated request gets **401 with `WWW-Authenticate: Bearer resource_metadata=...`** (a header on a 200 is ignored by Claude); metadata `resource` equals the server URL exactly; token for a different GitHub user is rejected (FastMCP has no built-in allow-list, so this is our code); `/token` accepts form-encoded bodies and returns `invalid_grant` on a bad refresh token; PKCE S256 required. Checked with the MCP Inspector and then as a custom connector in Claude |
| Swift | CI (macOS) | `swift build` and `swift test` for helper JSON encoding and recurrence mapping. Runners have no Calendar access, so EventKit calls are not exercised |
| integration | **your Mac only**, opt-in | `pytest -m integration --calendar TEST` against EventKit |

## Integration test safety rules
1. Refuses to run unless the target calendar is named exactly `TEST`.
2. Creates events with UID prefix `icmcp-test-` and records every UID it creates.
3. Deletes only UIDs created in the same run, one at a time, through the same preview then confirm path.
4. Never calls delete without an ID. Never touches any other calendar.
5. Flow: create preview → confirm → verify by re-read → update (this occurrence, then whole series) → delete preview → confirm → verify gone.

## Status (2026-10-21)
- Built and passing in CI: unit tests (time zones, free time, service, MCP layer, converters, secrets and error mapping) and contract tests of the CalDAV backend against a local Radicale server (recurring series with an EXDATE and a moved occurrence, multi-day all-day, floating, Manila-to-Tokyo display, unreachable server, no URL or credential leakage).
- The contract suite runs against the CalDAV backend only; the fake backend is covered by the service and MCP-layer tests (a single parametrised suite across both is not done).
- Auth tests (M3), run with fake credentials: discovery documents, redirect allow-list, form-encoded `/token`, owner-only verifier, per-tool check, real-HTTP tests (owner sees and calls tools, another account sees none, bad token rejected), settings validation, CLI refusals (no auth config, `--dev-no-auth` with a public URL or non-loopback host, `--allow-writes` not yet available).
- Cloud Run support tests: OAuth state is ciphertext at rest and survives a restart (file store and a Firestore-style store, via `/register` then a rebuilt provider), a wrong key reads as missing, `PORT` is honoured, and `deploy.sh` is run against a fake `gcloud` that records commands and stdin (secrets reach Secret Manager over stdin only and never appear in a command line or output; deploy flags and least-privilege roles are asserted). This does not prove Google accepts the real flags.
- CI also builds the container image and checks it refuses to start unconfigured, runs as a non-root user, and holds no secrets.
- Not yet built: write and confirm tests (M4), mail tests, Swift helper tests. Not yet run: real GitHub sign-in, real iCloud, real Claude or ChatGPT connections.
- Real iCloud (2026-10-22): `scripts/probe_icloud.py` ran read-only from the developer's Mac and passed. Counts only: 6 event calendars; 35 events in the next 14 days (29 recurring occurrences, 0 all-day, 0 floating, 0 free/transparent, 0 with an override or exception); time zones Asia/Tokyo and Asia/Manila. Listing calendars took 8.2 s and the event search 2.9 s from the Mac, so the first tool call after a cold start can be slow. The account had no all-day, floating or exception events, so those paths are covered only by the fake-data tests.
- Cold start on Cloud Run (2026-10-22, revision 00003): 6.8 s for one sample after disabling FastMCP's startup update check (was 22.6 s). A second, real cold start (Claude's first request) took 22.6 s, with imports alone at 14.4 s, so cold starts vary a lot and can exceed Claude's 10 s limit for OAuth endpoints. Fallback options are in the project plan (Cloud Scheduler warm ping, lazy imports, `--min-instances 1`).
- Real Claude connection (2026-10-22/23, claude.ai custom connector): sign-in through GitHub works and `search_events` returned the real calendar. Two bugs found by this and fixed in commit `df588d9`: Firestore rejected Claude's URL-shaped client ID as a document name, and an expired GitHub refresh token became a 500 instead of a clean re-sign-in. Root cause of the second was GitHub "Token expiration" being on for the OAuth App; it is now opted out (see RUNBOOK-DEPLOY.md section 3).
- Write tools (M4, 2026-10-23): built and tested without touching real iCloud. Unit tests cover the confirm token (random, single use, five-minute expiry, tamper check, 10 confirmations per 10 minutes), gating (writes off, allow-list, re-checked at confirm time), the scope question for repeating events, conflicts, the re-read verification (each safeguard was checked by removing it and watching a test fail) and the MCP layer (tools absent when writes are off, annotations, instructions). Contract tests run create, update (one occurrence and the whole series), delete (one occurrence and the whole series), all-day, Manila-to-Tokyo display, an existing moved and deleted occurrence, and conflicts through a local Radicale server.
- Real-iCloud writes (2026-10-23): `tests/integration` (opt-in, `-m integration`, refuses unless a calendar named exactly `TEST` exists, deletes only what it created) **passes 5 of 5** against the real iCloud `TEST` calendar: create, update and delete a timed event, an all-day event, and a weekly series (move one occurrence, change reminders for the whole series, delete one occurrence, delete the series). `TEST` was left empty.
- **Bug found by that run, affecting reads too:** iCloud answers python-caldav's UID query (`event_by_uid`, and `search(uid=...)`) with `412 Precondition Failed` for every event, so `get_event` could never have worked on real iCloud (the earlier probe only listed and searched). Events are now fetched by address (the address seen in a search, then `<UID>.ics`, then a scan of the calendar). Regression tests simulate the 412.
- Write tools through the real claude.ai connector (2026-10-23, revision 00006, writes limited to `TEST`): create, edit (rename and move 15:00 to 17:00 Tokyo) and delete of one `icmcp-test` event, each previewed and then applied after an OK in chat. The created event was independently read back from iCloud (title, 15:00-16:00 Asia/Tokyo, 10-minute reminder) and `TEST` was empty afterwards. No warnings or errors in the Cloud Run logs. Observations: after a redeploy the connector shows the old tool list until **Customize > Connectors > iCloud Calendar > Refresh tools list**; claude.ai's own automatic permission check first blocked a tool then named `create_event` because the name sounds like a write (it only previews); the tools were therefore renamed `preview_create_event`, `preview_update_event` and `preview_delete_event` (re-tested on revision 00007 after the rename: the preview ran with no block, then create and delete were applied after an OK and `TEST` was empty again); the first call after a cold start took about 45 seconds end to end.
- Still untested against real services: a repeating series created through claude.ai. (ChatGPT and Mail: out of scope, see the note at the top.)


## Hardening branch (2026-11-03): what is and is not verified
Run locally on macOS with Python 3.11, 3.12 (the project venv) and 3.13: full offline suite, ruff, mypy. Not run: anything against real iCloud, GitHub, claude.ai or Cloud Run. Regression tests were written first and failed on the old code for: unconditional DELETE after a concurrent edit; writes without a strong ETag; guests on a detached occurrence; UNTIL comparison; RDATE left after removing a repeat; notes longer than the preview.

## Real-account tests (opt-in)
`ICLOUD_APPLE_ID=<id> ICLOUD_TEST_WRITES=yes uv run pytest -m integration tests/integration -q`. Refuses unless exactly one calendar is named `TEST`; allows writes by that calendar's ID only; writes each planned event ID to `tests/integration/.ledger.jsonl` (gitignored) *before* confirming; cleanup failures fail the run and list the leftovers; a later run cleans leftovers first. The ledger logic itself is tested offline (`tests/unit/test_integration_ledger.py`).

## iCloud Mail (2026-11-28 and 29)

**Deployed service, 2026-11-29** (through claude.ai): folders and newest messages listed with an unread message
left unread; a draft previewed, confirmed and seen in Mail; a move to `TEST` previewed, confirmed and verified.
Sending verified through the deployed service and claude.ai on 2026-11-29: delivered, exactly one Sent copy with `MAIL_SENT_COPY=append`, and the approval box showed to/cc/bcc/subject. iCloud does not save SMTP-sent mail to Sent itself; append is now the default, and none remains allowed. **Needs approval** did not reliably prompt (one send ran without one); set both confirm tools to **Always ask** or use **Manual mode**. The server cannot enforce or check that setting.
Not yet: reply, forward, read/flag and new folder through the deployed service.
**Offline** (`uv run pytest`): fake mailbox, recording IMAP/SMTP transports and, in
`tests/unit/test_mail_phase4.py`, the MCP tools as a client sees them: instructions inside subject, body, hidden
HTML, comments and attachments stay under `untrusted` and cause no change or send; approvals cannot be used for
a different send, expire and cannot be reused; a refused password is reported once and not retried; Japanese
(ISO-2022-JP), HTML-only, 1999-dated and oversized mail; a 61-message thread is capped; a reply to mail sent to
a relay address asks for the From instead of choosing. Offline fakes missed four real-server problems below.

**Real iCloud**, owner-run only (`ICLOUD_MAIL_ADDRESS=<primary>` plus the opt-in variable):

| Script | Opt-in | Changes | Result 2026-11-28 |
|---|---|---|---|
| `probe_mail.py` | none | nothing | capabilities and folders recorded in MAIL_DESIGN.md |
| `smoke_mail.py` | none | nothing | search (incl. Japanese), threads, attachment filter, read status unchanged |
| `smoke_drafts.py` | `ICLOUD_TEST_WRITES=yes` | test drafts, left in Trash | create and update verified |
| `smoke_organize.py` | `ICLOUD_TEST_WRITES=yes` | `TEST` folder, one test message | move, read, flag, archive, Trash verified |
| `smoke_send.py` | `ICLOUD_TEST_SEND=yes`, set `MAIL_FROM_NAME` | **sends one real email** | third attempt delivered; two bounced `CS101` |

Found only on real iCloud: nested search criteria rejected; hidden-text filter noisy and emptying bodies; one
CRLF added to appended messages; SMTP mail accepted then bounced.

**Read check, 2026-11-29** (newest 25 opened in each): hidden-check-incomplete Inbox 4, Sent 0 (was 16 and 10);
unread overview grouped 6 unread from 6 senders; body-text search found 3 of 5 sampled words (5 of 5 in earlier
runs; cause unknown).

**Not verified:** text-attachment reading, sending from an alias or custom domain,
Hide My Email header shape, a really revoked password, the delivery check of `smoke_send.py` after its last
fix. Aliases and custom domains remain UNVERIFIED.

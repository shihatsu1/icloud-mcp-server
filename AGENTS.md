# icloud-mcp-server (instructions for any coding agent)

This file mirrors `CLAUDE.md`. Statements about "Claude" below are about the Claude product (claude.ai, the connector, Claude in Chrome), not about you. If you are not Claude Code, your tool names, permission classifier and browser tooling differ: verify rather than assume (e.g. the Claude in Chrome extension is only available to Claude Code, and whether your agent can run `gcloud` depends on its own permissions).

MCP server giving Claude access to the owner's iCloud Calendar (the owner uses ChatGPT's native iCloud plugins separately; no custom ChatGPT work). Python, FastMCP 4, CalDAV
backend, OAuth through a GitHub OAuth App (owner-only), deployed on Google Cloud Run (project
`icloud-mcp-512404`, region `us-central1`, service `icloud-mcp-server`). Repo:
github.com/shihatsu1/icloud-mcp-server. Design: `docs/DESIGN.md`; tool spec: `docs/TOOLS.md`.

## Layout
- `src/icloud_mcp_server/core/`: models, service (tool logic), time zones, free/busy, errors.
- `src/icloud_mcp_server/backends/`: `caldav_backend.py` (iCloud), `fake.py` (tests), `ical_convert.py`.
- `src/icloud_mcp_server/{auth,state,server,__main__,secrets,config}.py`: OAuth, Firestore state, MCP tools, CLI.
- `tests/{unit,contract,auth,deploy}`: contract tests run against a local Radicale CalDAV server.
- `scripts/probe_icloud.py`: read-only real-iCloud check (counts only). `deploy/cloudrun/deploy.sh`: first deploy.

## Commands
- Setup: `uv sync` (the `.venv` here is a symlink to `~/.venvs/icloud-mcp-server`; exFAT's 1 MB blocks would make a venv on this drive ~11 GB).
- Tests: `uv run pytest`. Lint: `uv run ruff check . --extend-ignore EXE002` (exFAT marks every file 755, so EXE002 is noise). Types: `uv run mypy`. CI runs Python 3.11/3.12/3.13 (the container is 3.13).
- Secrets scan before any push: `gitleaks detect --no-git --source . --redact` and `gitleaks detect --source . --redact`.
- Release: the user runs `! deploy/cloudrun/release.sh` from a clean committed tree (no-traffic candidate, protected-settings check, smoke test, then traffic; prints the rollback). `deploy.sh` is bootstrap-only and refuses if the service exists. Some agents' permission classifiers (Claude Code's does) block deploys, so the user runs it with `! <command>`.
- Cloud Run logs: use a short window (`--freshness`/timestamp filter); a traceback fills `--limit` fast. Redact `code=`/`state=` query values before pasting.

## Rules
- Never read, print or log secrets (app-specific password, GitHub client secret, JWT key). No `gcloud secrets versions access`, no `security find-generic-password -w`, no env dumps.
- One step at a time. Ask before any git push or outward action. Mark anything unverified as UNVERIFIED.
- Keep `core.fileMode false` on the repo (exFAT). `.venv` and `._*` are in `.git/info/exclude`, not `.gitignore`.
- Writes (M4) only ever target a calendar named exactly `TEST` in automated tests, and real-account tests need `ICLOUD_TEST_WRITES=yes` (ask first). Planned event IDs go to `tests/integration/.ledger.jsonl` before each confirm; cleanup failures fail the run.

## Gotchas found in real use (do not regress)
- Claude's OAuth client ID is a URL (CIMD). Firestore rejects `/` in document names, so storage keys are hashed (`HashedKeys` in `state.py`).
- GitHub OAuth App "Token expiration" must stay opted out (Optional features tab; the button then reads "Opt-in"). Any refused upstream refresh is mapped to `invalid_grant` in `auth.py`.
- Cold starts range from about 7 s to over 22 s; Claude allows OAuth endpoints 10 s. Warm requests take about 0.2 s. The warm ping is a mitigation, not a guarantee; per-call `timing op=` and per-request `http ... in N ms` log lines show where time goes.
- A cold-start measurement is only valid after the logs show "Shutting down" (about 15 minutes after the last request).
- Reloading the OAuth callback page shows "Invalid or expired authorization transaction"; the first load already succeeded.
- `gcloud billing budgets create` fails in `deploy.sh`; budgets were made by hand (billing account is in JPY).
- Browser steps (driving claude.ai) need browser tooling your agent actually has; with Claude Code that is the Claude in Chrome extension. UNVERIFIED for other agents.
- iCloud answers python-caldav's UID query (`event_by_uid`, `search(uid=...)`) with `412 Precondition Failed` for EVERY event, so events are fetched by address (`CalDavBackend._event_by_uid`: remembered address, then `<UID>.ics`, then a scan). Radicale does not show this, so the opt-in integration run against real iCloud is what catches iCloud-only bugs.
- python-caldav 3.5: mutating `obj.icalendar_instance` then `obj.save()` persists; `edit_icalendar_instance()` needs an explicit `save()` too; `event_by_url(url).load()` works on iCloud.
- Name preview tools `preview_*`. claude.ai's automatic permission check blocked a tool named `create_event` because it sounded like a write (it only previews).
- Events with guests or invitations are refused for update/delete (`HAS_GUESTS`): iCloud may email guests, and attendees are not supported.

## Writes (milestone M4, live since 2026-10-23)
- Tools: `preview_create_event`, `preview_update_event`, `preview_delete_event` (never write) and `confirm_change` (the only write: single-use 5-minute token, version re-check, re-read and compare). Details in `docs/TOOLS.md`.
- Off by default. `ALLOW_WRITES=true` plus `WRITABLE_CALENDAR_IDS=<cal-...>` (preferred; wins) or `WRITABLE_CALENDARS=<names>` (names shared by two calendars are refused); startup refuses writes with no calendar named or with `--dev-no-auth`. Live setting: TEST, Personal, Work, School, Church. MLBB and Calendar are deliberately read-only.
- Real-iCloud tests only ever touch the calendar named exactly `TEST`: `scripts/create_test_calendar.py` (a write to the real account; ask first), then `ICLOUD_APPLE_ID=<id> ICLOUD_TEST_WRITES=yes uv run pytest -m integration tests/integration -q`.
- Deferred on purpose: attendees/invites, `respond_to_event`. Mail is a separate service (below). Full matrix: `docs/FEATURES.md`.

## Mail (started 2026-11-28; live as `icloud-mcp-mail` since 2026-11-29: writes on, send off)
- Deploy and stages: `docs/RUNBOOK-MAIL.md`. After enabling a stage, start a NEW claude.ai chat (an old one keeps the old tool list).
- Spec: `docs/MAIL_DESIGN.md`, `docs/MAIL_TOOLS.md`. Run with `--service mail` and `ENABLE_MAIL=true`; own password (Keychain `icloud-mcp-server-mail`), never the calendar one. Code: `backends/{imap_backend,fake_mail,smtp_backend}.py`, `core/mail_*.py`, `core/send_ledger.py`, `mail_server.py`.
- Phases stop for the owner's approval. Rules: read with `EXAMINE`/`BODY.PEEK` only; all message text under `untrusted`; no plain `EXPUNGE`/`CLOSE`; delete means move to Trash; no recipient is blocked but never-mailed ones are warned and confirmed by address.
- `scripts/probe_mail.py` and `scripts/smoke_mail.py` are read-only and owner-run (`! ICLOUD_MAIL_ADDRESS=<address> .venv/bin/python scripts/smoke_mail.py`, counts only). Run the smoke check after any read-path change: offline fakes missed real failures.
- iCloud (probed 2026-11-28): no `MOVE`, has `UIDPLUS`; only Sent and Trash carry role attributes.
- IMAPClient 4.3: never pass NESTED criteria lists with literals to `search` (it emits a space before `)` and the server rejects it). Build them flat.
- Mail HTML: when a style cannot be evaluated, keep the text and set `hidden_check_incomplete`; never drop it (that once emptied real bodies).
- iCloud SMTP accepts a message and may bounce it seconds later (`550 5.7.1 [CS101]`), so "applied" is not delivery. Bounced twice with a bare From, long `make_msgid` Message-ID and utf-8 ASCII text; delivered (2026-11-28) with a display name (`MAIL_FROM_NAME`), UUID Message-ID and `us-ascii`. Which of the three mattered is UNVERIFIED: keep all three and set `MAIL_FROM_NAME` wherever sending is enabled.
- iCloud appends one CRLF to every APPENDed message: compare with `stored_as_sent` (`backends/mail_mutations.py`), never `==`. Applies to the send path too.
- `get_thread` uses one subject search per folder (11-44 s before, 3-10 s now); if that finds nothing beyond the message itself, one ID header search runs; otherwise replies with a changed subject may be missed. Still slow: organising and draft updates, about 10-25 s per action.
- Owner-run checks that change the account: `smoke_drafts.py` and `smoke_organize.py` (`ICLOUD_TEST_WRITES=yes`), `smoke_send.py` (`ICLOUD_TEST_SEND=yes`, sends one real email; set `MAIL_FROM_NAME`). Results and what is unverified: `docs/TESTING.md`.
- iCloud does not save SMTP-sent mail to Sent itself (verified 2026-11-29): keep `MAIL_SENT_COPY=append` (default); `none` saves no copy.
- `gitleaks --no-git` flags the ignored `tests/integration/.send_ledger.json` (hashes only). Keep the file: deleting it removes duplicate-send protection.
- Git: mail work is on `mail-step1` (not pushed). Calendar behaviour must not change with it.

## Write-path rules (do not regress; tests exist for each)
- python-caldav deletes unconditionally and sends `If-Match` only with a STRONG ETag: the backend requires a strong ETag equal to the previewed version (`VERSION_UNAVAILABLE` otherwise) and uses `save(precondition="etag")` / `delete(if_match=tag, precondition="etag")`.
- Guests/organizer data on ANY component of the stored resource block update/delete (`Event.scheduling`), at preview and again in `_open`.
- Removing a repeat pops RRULE, RDATE, EXRULE and EXDATE; rule changes are refused when RDATE/EXRULE exist. UNTIL is compared as a local date.
- Input limits equal display limits (`core/untrusted.py`); control characters are stripped on input.
- `confirm_change` returns applied / not_applied / unknown with an `operation_id`; a used token replays the journal and never writes again; an uncertain write is settled by reading. Creates fix their UID at preview.

## Operating the live system
- Deploy: `deploy/cloudrun/release.sh` (above), run by the user. To change env vars whose value has commas, use the alternate delimiter: `--update-env-vars "^|^WRITABLE_CALENDARS=TEST,Personal,Work,School,Church"`. Release pins traffic to a named revision, so an env update can leave the old settings serving. Inspect the new latest revision's image and effective switches first (a failed release candidate may be the latest template); stop if either is unexpected. Then explicitly run `gcloud run services update-traffic icloud-mcp-server --project icloud-mcp-512404 --region us-central1 --to-revisions NAME=100` using that verified revision name, and verify `status.traffic` plus the serving revision's image and switches with services/revisions describe.
- After a deploy: claude.ai may keep an old tool list after a deploy. A "Refresh tools list" menu item was seen on 2026-10-23 but is UNVERIFIED now: on 2026-11-03 the ⋮ menu offered only Disconnect, and Anthropic's help article documents no refresh (only remove and re-add). If the tools or descriptions look stale, disconnect and re-add the connector (GitHub sign-in again). A release that keeps tool names unchanged needed no refresh. Read-only verification afterwards: `gcloud run services describe …`, then a short-window `gcloud logging read` (redact `code=`/`state=`).
- Warm ping: Cloud Scheduler job `icloud-mcp-warm-ping` (GET `/ping` every 5 minutes, us-central1) keeps the instance warm so Claude's OAuth calls avoid 7-22 s cold starts (limit 10 s). Created by the user (the classifier blocks Claude from creating scheduled jobs). Its free-tier fit is UNVERIFIED; check the bill monthly, delete with `gcloud scheduler jobs delete icloud-mcp-warm-ping --location us-central1 --project icloud-mcp-512404`.
- Each deploy leaves an image, a source zip and a revision. Clean up, keeping the serving revision AND the previous one (that is the rollback; see `last-release.txt`): `gcloud artifacts docker images delete <repo>/icloud-mcp-server@<digest> --delete-tags --quiet`, `gcloud storage rm gs://run-sources-icloud-mcp-512404-us-central1/services/icloud-mcp-server/<old>.zip`, `gcloud run revisions delete <old> --region us-central1 --quiet`. Compare against `gcloud run services describe … --format='value(spec.template.spec.containers[0].image)'` first.
- Claude Code's Bash tool blocks foreground `sleep` (other agents may not); wait with a bounded `until` loop run in the background.
- Driving claude.ai in Chrome: typing into the chat box can drop everything after the first word (select all, delete and retype); single waits are capped at 10 s; the reply box is near the bottom centre; a first call after a redeploy can take 45 s. Do not type approvals on the user's behalf without their say-so: a safety-check block in claude.ai is the user's to clear.

## Mail draft writes (Phase 3 step 3, offline verified only)
- Default: exactly six read tools. `ALLOW_MAIL_WRITES=true` adds `preview_create_draft`, `preview_update_draft`, `preview_reply`, `preview_reply_all`, `preview_forward`, `confirm_change`; transport has a separate default-off guard. Refused with `--dev-no-auth`. `ALLOW_MAIL_SEND` requires writes and a durable `MAIL_SEND_STORE` (firestore or file:<absolute path>); both refuse --dev-no-auth.
- Draft versions use fresh Message-IDs (From domain, no local hostname), fixed preview Date and sealed MIME bytes. Updates preserve unlisted supported fields and reply headers; only faithful single-part text/plain is accepted.
- Confirm rechecks old raw hash and flags, APPENDs once, verifies by APPENDUID or unique Message-ID plus identical bytes. Unknown replays only read; identical creates are blocked while unknown in the in-memory journal (not durable across restart).
- Old draft cleanup uses UID MOVE or verified UID COPY/COPYUID, STORE Deleted, UID EXPUNGE of exactly the source UID. Never CLOSE/plain EXPUNGE/remove from Trash. Cleanup failure keeps the saved draft applied and reports uncertainty.
- Owner-run `scripts/smoke_drafts.py` requires `ICLOUD_TEST_WRITES=yes`; ask before a real run. Ledger `tests/integration/.mail_ledger.jsonl` is ignored and written before each append. It touches only Message-IDs created by its run and moves them to Trash; no permanent deletion except expunging the copied source. Verified on real iCloud 2026-11-28 (owner-run `scripts/smoke_drafts.py`); update takes about 25 s.
- `get_thread` may add one flat HEADER search per folder over at most three target IDs if the subject pass finds only a target with reply headers or Answered. Bound: 38 commands/attempt, 76 with one read retry.

## Mail send/reply/forward (Phase 3 step 4; sending live verified 2026-11-29)
- Only confirm_send submits SMTP. Separate token action from confirm_change; mismatched repeated To/Cc/Bcc/subject/confirm_new_addresses never consumes a token. Replies/forwards only create drafts, never mark answered. Strict sender-controlled address validation precedes sanitization.
- Re-read raw draft hash/flags before atomically reserving quota and claiming canonical content plus draft Message-ID. Durable ledger stores only hashes/times/outcomes. Identical content blocks a new send for 24h for applied and unknown/unsettled claims alike, even from a new draft. The same draft (Message-ID key) stays blocked for 30 days when applied, 24h when unknown/unsettled; retain records for those draft windows. Unknown/unsettled claims count toward quotas; future timestamps stay blocked and count on clock rollback. Limits 5/hour, 20/day, 10 recipients. Unreadable/corrupt store fails closed. Never reset a live ledger.
- SMTP: smtp.mail.me.com:587, explicit certifi verified STARTTLS context before full-address login; inject factory in every test. One DATA call, never reconnect/resend. Pre-DATA and explicit 4xx/5xx DATA rejections are not_applied; ambiguous submission is unknown. Never retry unknown. Server reply text never leaves transport.
- Send rebuilds allowlisted MIME fields, fresh From-domain Message-ID and fixed Date at preview. Bcc envelope-only. Faithful text/plain or mixed with one plain part and opaque risk-checked attachments, body <=20000, decoded attachments <=10MB, raw <=15MB; pending memory <=30MB. Ignored headers disclosed, Reply-To/Sender/Resent-* refused.
- MAIL_SENT_COPY defaults append; none is allowed and saves no copy. append adds one Seen Sent copy after acceptance. Verify stored bytes with stored_as_sent. Draft safe_move cleanup failure stays applied with detail, never resubmits. Delivery and a Sent copy verified through the deployed service and claude.ai on 2026-11-29; aliases remain UNVERIFIED.
- Owner-run scripts/smoke_send.py does nothing without ICLOUD_TEST_SEND=yes. Ask before real use. One primary-only email per run, file ledger tests/integration/.send_ledger.json, no automatic rerun. Unknown prints do_not_retry=True; poll reads only, max60s. Organising tools are built offline in step 5 (below).


## Mail organising (Phase 3 step 5, offline verified only)
- `ALLOW_MAIL_WRITES` adds `preview_move_message`, `preview_set_read`, `preview_set_flag`, `preview_create_mailbox` through `confirm_change`. Defaults stay six read tools; sending is unchanged.
- One message or a sealed list of at most 50 same-folder thread messages; preview lists each and warns `THREAD_MAY_BE_INCOMPLETE`. Preflight every UIDVALIDITY/existence/Message-ID/size/flags/header before any mutation. Then stop on first failure, unknown with done/not_done/unknown items; no rollback or retry. Replays return the record.
- Ordinary safe_move permits large and Message-ID-less messages: COPYUID must map that UID; destination size and complete headers must match, plus exact full bytes at <=256 KiB. Never fetch large bodies. Draft/send cleanup retains its stronger hash. Recheck after writable SELECT, refuse Deleted, STORE Deleted then UID EXPUNGE only that UID. Never remove from Trash, CLOSE or plain EXPUNGE.
- Seen/Flagged are the only editable flags; verified no-ops do not STORE. Release writable selection with UNSELECT or EXAMINE. CREATE validates top-level names, modified UTF-7 via IMAPClient; never retry, settle unknown by listing. No custom folder names in logs.
- Owner-run only `scripts/smoke_organize.py` requires `ICLOUD_TEST_WRITES=yes`; ask before a real run. Keeps TEST folder, creates one primary-only draft, records Message-ID in ignored `.mail_ledger.jsonl` before APPEND, verifies that identity and stored_as_sent before every action, then Drafts -> TEST, unread/read, flag/unflag, TEST -> Archive -> Trash. No sends or retries; failure reports possible locations as booleans. Real iCloud organising remains UNVERIFIED.

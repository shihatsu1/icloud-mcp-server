# Security

## What is stored where

| Item | LOCAL mode | HOSTED mode |
|---|---|---|
| Apple ID password | **Never used, never stored** | **Never used, never stored** |
| App-specific password | Not used | Hosting platform's secret store: Google Secret Manager on Cloud Run (mounted as an environment variable; the deploy script pipes it in over stdin, never on a command line), or `fly secrets` on Fly.io; macOS Keychain on your Mac for development only |
| Calendar data | Read live from macOS Calendar; not cached to disk | Read live from iCloud over CalDAV; not cached to disk |
| Pending write tokens | In memory; lost on restart | In memory; lost on restart |
| OAuth tokens (hosted) | n/a | Issued by the identity provider; the server validates them and stores none beyond what the framework needs (to be confirmed at build time) |
| OAuth state (hosted) | n/a | Client registrations and tokens in Firestore on Cloud Run (or a volume on Fly.io), **encrypted** with a key derived from your signing key before they are stored; Google only holds ciphertext |
| Logs | No credentials, no event titles or notes | Same. Uvicorn's access log is off because OAuth callback URLs carry one-time codes |

The repository must never contain credentials. `.gitignore` excludes env files, keys and local configs, and CI runs [gitleaks](https://github.com/gitleaks/gitleaks) over the full history on every push. GitHub push protection for users is on by default for personal accounts on github.com. Enable repository secret scanning in the repo settings as well.

## Blast radius (HOSTED mode)

An iCloud app-specific password is **not limited to Calendar**. Per Apple, it lets a third-party app sign in to your Apple Account services such as Mail, Contacts and Calendar. If the hosted server or its secret store is compromised, an attacker could:

- read and send iCloud Mail as you,
- read, change and delete contacts,
- read, change and delete calendar events.

It does not reveal your Apple ID password. Whether it reaches other iCloud data (Drive, Photos) is **UNVERIFIED**; Apple's page does not list scope.

**Mail server (separate service, in progress):** it uses its **own** app-specific password so you can revoke mail alone. That is not containment: either password opens Mail, Contacts and Calendar. Whoever holds one can read all mail (including password-reset links and codes), send as you, and move or delete mail; this server's own limits do not bind a thief.

| Mail item | Where |
|---|---|
| Mail app-specific password | Secret store as `ICLOUD_MAIL_APP_PASSWORD`; locally Keychain service `icloud-mcp-server-mail`. Never falls back to the calendar password |
| Mail content | Read live over IMAP (verified TLS); pending draft MIME held in memory; confirmed drafts saved to iCloud Drafts. No local content files |
| Logs | Tool, mailbox role, counts, size bucket, status, time, error code. No addresses, subjects, bodies or attachment names. `MAIL_LOG=off` silences them |

- **Read-only by default.** `ALLOW_MAIL_WRITES=true` enables draft creation/update through preview and confirmation. The transport also rejects writes when disabled. `--dev-no-auth` refuses mail writes; sending remains unavailable.
- Each draft uses sealed MIME bytes, a fresh Message-ID and a principal-bound, five-minute single-use token. Mail has its own in-memory outcome journal and a 20-per-10-minute confirmation limit. Replays never write; uncertain appends are settled by reads only. State and duplicate protection do not survive a restart or journal eviction.
- Updates recheck raw content and flags before saving. Only faithful single-part text/plain drafts are accepted. Unknown transport headers are disclosed then removed; Reply-To, Sender, Resent-* and multipart content are refused.
- Old drafts move to Trash only after a verified save. COPYUID and the destination copy must verify before marking the source Deleted; only UID EXPUNGE of that source is allowed. No CLOSE, plain EXPUNGE or removal from Trash. Cleanup uncertainty is reported without retrying or undoing the saved draft.
- No send, general move, flag or folder tools exist. Verified on real iCloud 2026-11-28 (owner-run `scripts/smoke_drafts.py`). Every draft update leaves the old version in Trash.
- **Prompt injection.** Anyone can email you text aimed at the AI. Mail text is labelled `untrusted` and hidden HTML is dropped where recognised. This reduces the risk; it does not remove it, and a misled model may also have other connectors in the same chat.
- **Data leaves your account.** Anything the model reads is sent to the AI provider (Anthropic).
- **Revoke:** remove the mail app-specific password at account.apple.com, then `security delete-generic-password -s icloud-mcp-server-mail` on your Mac, and later the mail connector and its OAuth app.

**A possible future improvement:** Apple documents an authorisation flow that avoids app-specific passwords, but it is a pilot for "supported" apps with no published way for us to qualify ([Apple developer forum](https://developer.apple.com/forums/thread/825772), Sep to Oct 2026). Not available today.

**Cloud Run specifics:** the service is publicly reachable (Claude cannot present Google credentials), so access control rests entirely on the app's OAuth layer, which only accepts your numeric GitHub user ID. Your Google project and account are now part of the trust chain for the app-specific password: anyone with access to the project's Secret Manager could read it, so protect the Google account with two-factor authentication. The service account has only Firestore access and read access to three secrets.

LOCAL mode has no such credential. Its exposure is limited to whatever can run as your macOS user.

## Revoking access

- **App-specific password:** sign in at account.apple.com → Sign-In and Security → App-Specific Passwords → remove it (or revoke all). Apps using it are signed out. Changing or resetting your Apple Account password also revokes all app-specific passwords. ([Apple Support, Oct 2025](https://support.apple.com/en-us/102654))
- **LOCAL calendar permission:** System Settings → Privacy & Security → Calendars → switch off the helper.
- **Claude connector:** remove the connector in claude.ai (Customize > Connectors), then revoke the OAuth app at GitHub. ChatGPT's native iCloud plugins are separate and are not served by this server.
- **If Apple Account authorisation is ever used:** account.apple.com → Sign-In and Security → Account Data Sharing → Remove access ([Apple](https://support.apple.com/en-gb/121539)).
- **If you suspect a leak:** revoke the app-specific password first, then rotate the OAuth client secret, then check iCloud Mail rules and forwarding addresses.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting for this repository (Security tab → Report a vulnerability). Please do not open a public issue for security problems or paste real credentials or calendar data anywhere in this repo.

## Known limits

- Prompt injection through event text is mitigated (labelling, previews, two-step writes), not eliminated.
- Confirmation is only as good as the person reading the preview.
- Single-user design: hosted mode must reject every account except the owner's.

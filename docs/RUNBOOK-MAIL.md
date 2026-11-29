# Separate iCloud Mail service on Cloud Run

This runbook prepares `icloud-mcp-mail` in project `icloud-mcp-512404`, region
`us-central1`. Run these commands yourself, one stage at a time. Nothing has been
deployed by this change. Calendar remains on `icloud-mcp-server` with its existing
OAuth App, settings, secrets and storage keys.

**UNVERIFIED:** Apple accepting IMAP/SMTP connections from Google's addresses;
Firestore send ledger in production; free-tier cost of a second Cloud Run service
and Cloud Scheduler job. Offline fakes cannot establish these. Review billing
and budget alerts monthly; a budget alert is not a spending cap.

## First deploy

From a clean committed checkout, run:

```bash
deploy/cloudrun/deploy-mail.sh icloud-mcp-512404
```

The bootstrap refuses an existing service. `--bootstrap-again` explicitly resets
its settings to read-only defaults; use routine releases for code updates instead.
Create a **NEW GitHub OAuth App** for mail with the printed Homepage URL and
`/auth/callback` URL. Leave **Token expiration opted out** on Optional features
(the button should read **Opt-in**). Do not change the calendar App.

Use a separate Apple app-specific password for mail. Type both passwords/secrets
only at the script's hidden prompts; they travel to Secret Manager over stdin.
The signing key is generated once and retained. The dedicated service account
`icloud-mcp-mail-run` gets `roles/datastore.user` and secret accessor on exactly:

- `icloud-mail-app-password`
- `icloud-mcp-mail-github-client-secret`
- `icloud-mcp-mail-jwt-signing-key`

No calendar secret is granted. Firestore is shared; `STATE_NAMESPACE=mail`
is mandatory for mail and isolates every OAuth key, including Claude's CIMD URL.
Keep this namespace and the signing key stable across releases. The calendar's
empty namespace retains its original keys. IAM datastore access is database-wide;
the namespace prevents accidental collisions, not access by a compromised account.

The script prompts for the mail address, optional IMAP login (blank uses the
address local part), sender display name and optional comma-separated From
addresses (blank uses the mail address). Names may contain spaces, dots and
commas. Values containing `|` are refused because it is the gcloud delimiter.
It sets `MAIL_SENT_COPY=append` because iCloud does not save SMTP-sent mail to Sent itself (verified 2026-11-29), and
`MAIL_SEND_STORE=firestore` for the later sending stage. Both write switches
start at `false`; these values are accepted by startup.

## Verify what is serving

Require `status.traffic` to show `$MAIL_REVISION` receiving 100% (ignore
zero-percent tagged entries). Then inspect the actual serving revision:

```bash
SERVING_MAIL_REVISION=$(gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format=json | python3 -c 'import json, sys; print(next(t["revisionName"] for t in json.load(sys.stdin)["status"]["traffic"] if t.get("percent") == 100))')
gcloud run revisions describe "$SERVING_MAIL_REVISION" --project icloud-mcp-512404 --region us-central1 --format=json | python3 -c '
import json, sys
r = json.load(sys.stdin)
c = r["spec"]["containers"][0]
e = {v["name"]: v.get("value", "<secret reference: STOP>") for v in c.get("env", [])}
print("revision:", r["metadata"]["name"], "image:", c["image"], "digest:", r.get("status", {}).get("imageDigest", "UNVERIFIED"))
for k in ("SERVICE", "ENABLE_MAIL", "ALLOW_MAIL_WRITES", "ALLOW_MAIL_SEND"):
    print(k + "=" + e.get(k, "calendar" if k == "SERVICE" else "false"))
'
```

Stop if the serving name, image or effective switches differ from the verified
configuration revision. Do not assume the update succeeded from its exit status.

## Stage 1: read-only

`release.sh` pins traffic to a named revision. An environment update creates a
new revision but can leave all traffic on the old one. For **every** settings
change below, inspect the new latest revision before routing traffic. A failed
release candidate could be the latest service template, so an env update can
inherit its image and settings. **Stop if the image or effective switches are
not what you expect; do not promote that revision.** Compare the image digest
with the approved serving image/release record, not just a mutable image tag.
The commands below print only the image and selected switches, never secret
values. Unset boolean switches default to false; `SERVICE` defaults to calendar.
Run each inspection and promotion separately, checking output before continuing.

These are exact commands for the default project and region:

```bash
gcloud run services update icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --update-env-vars '^|^SERVICE=mail|ENABLE_MAIL=true|ALLOW_MAIL_WRITES=false|ALLOW_MAIL_SEND=false|STATE_BACKEND=firestore|STATE_NAMESPACE=mail|MAIL_SEND_STORE=firestore|MAIL_SENT_COPY=append'
MAIL_REVISION=$(gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='value(status.latestCreatedRevisionName)')
gcloud run revisions describe "$MAIL_REVISION" --project icloud-mcp-512404 --region us-central1 --format=json | python3 -c '
import json, sys
r = json.load(sys.stdin)
c = r["spec"]["containers"][0]
e = {v["name"]: v.get("value", "<secret reference: STOP>") for v in c.get("env", [])}
print("revision:", r["metadata"]["name"], "image:", c["image"], "digest:", r.get("status", {}).get("imageDigest", "UNVERIFIED"))
for k in ("SERVICE", "ENABLE_MAIL", "ALLOW_MAIL_WRITES", "ALLOW_MAIL_SEND"):
    print(k + "=" + e.get(k, "calendar" if k == "SERVICE" else "false"))
'
```

Expected: `SERVICE=mail`, `ENABLE_MAIL=true`, `ALLOW_MAIL_WRITES=false`, `ALLOW_MAIL_SEND=false`.
**Stop if the image or effective switches are unexpected:** the latest template
may be a failed release candidate. Only after verifying them, route traffic:

```bash
gcloud run services update-traffic icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --to-revisions "$MAIL_REVISION=100"
gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='yaml(status.traffic)'
```

Complete [Verify what is serving](#verify-what-is-serving) above and require the
same image and expected switches before continuing.

Use the URL printed by bootstrap:

```bash
MAIL_URL=https://icloud-mcp-mail-PROJECT_NUMBER.us-central1.run.app
curl -fsS "$MAIL_URL/ping"
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$MAIL_URL/mcp"
```

Expect `ok` and `401`. In claude.ai add a custom connector named **iCloud Mail**
at `$MAIL_URL/mcp`, and sign in with the owner's GitHub account. Verify exactly
six read tools, list mailboxes, search, read a message and a thread. Check that
reading preserves unread status. Keep this stage until real IMAP access works.
If tools look stale, disconnect and re-add this mail connector; a refresh menu
is UNVERIFIED. Do not disconnect the calendar connector.

## Stage 2: drafts and organising

After verifying stage 1:

```bash
gcloud run services update icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --update-env-vars '^|^ALLOW_MAIL_WRITES=true|ALLOW_MAIL_SEND=false'
MAIL_REVISION=$(gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='value(status.latestCreatedRevisionName)')
gcloud run revisions describe "$MAIL_REVISION" --project icloud-mcp-512404 --region us-central1 --format=json | python3 -c '
import json, sys
r = json.load(sys.stdin)
c = r["spec"]["containers"][0]
e = {v["name"]: v.get("value", "<secret reference: STOP>") for v in c.get("env", [])}
print("revision:", r["metadata"]["name"], "image:", c["image"], "digest:", r.get("status", {}).get("imageDigest", "UNVERIFIED"))
for k in ("SERVICE", "ENABLE_MAIL", "ALLOW_MAIL_WRITES", "ALLOW_MAIL_SEND"):
    print(k + "=" + e.get(k, "calendar" if k == "SERVICE" else "false"))
'
```

Expected: `SERVICE=mail`, `ENABLE_MAIL=true`, `ALLOW_MAIL_WRITES=true`, `ALLOW_MAIL_SEND=false`.
**Stop if the image or effective switches are unexpected:** the latest template
may be a failed release candidate. Only after verifying them, route traffic:

```bash
gcloud run services update-traffic icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --to-revisions "$MAIL_REVISION=100"
gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='yaml(status.traffic)'
```

Complete [Verify what is serving](#verify-what-is-serving) above and require the
same image and expected switches before continuing.

Reconnect the mail connector if necessary. Verify previews make no changes,
then approve one disposable draft and an organising action on test content.
Keep `confirm_change` on **Always ask** (or use **Manual mode**). Verify replay does not repeat a
write, and inspect the saved draft and destination. No send is enabled yet.

Before stage 3, confirm in claude.ai that the approval prompt for `confirm_send`
shows **to/cc/bcc/subject** and that `confirm_send` stays on **Always ask** (or use **Manual mode**).
If the disabled tool cannot be inspected in the UI, inspect it in an isolated
test environment first; do not enable production sending to discover the UI.
Verified through the deployed service and claude.ai on 2026-11-29: delivery, a Sent copy, and an approval box showing to/cc/bcc/subject. However, **Needs approval** did NOT reliably show a prompt: a send ran without one. The owner must set both `confirm_send` and `confirm_change` to **Always ask**, or use **Manual mode**. The server cannot enforce or check that setting.

## Stage 3: sending

Only after the approval prompt check above and successful stage 2:

```bash
gcloud run services update icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --update-env-vars '^|^ALLOW_MAIL_WRITES=true|ALLOW_MAIL_SEND=true|MAIL_SEND_STORE=firestore|MAIL_SENT_COPY=append'
MAIL_REVISION=$(gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='value(status.latestCreatedRevisionName)')
gcloud run revisions describe "$MAIL_REVISION" --project icloud-mcp-512404 --region us-central1 --format=json | python3 -c '
import json, sys
r = json.load(sys.stdin)
c = r["spec"]["containers"][0]
e = {v["name"]: v.get("value", "<secret reference: STOP>") for v in c.get("env", [])}
print("revision:", r["metadata"]["name"], "image:", c["image"], "digest:", r.get("status", {}).get("imageDigest", "UNVERIFIED"))
for k in ("SERVICE", "ENABLE_MAIL", "ALLOW_MAIL_WRITES", "ALLOW_MAIL_SEND"):
    print(k + "=" + e.get(k, "calendar" if k == "SERVICE" else "false"))
'
```

Expected: `SERVICE=mail`, `ENABLE_MAIL=true`, `ALLOW_MAIL_WRITES=true`, `ALLOW_MAIL_SEND=true`.
**Stop if the image or effective switches are unexpected:** the latest template
may be a failed release candidate. Only after verifying them, route traffic:

```bash
gcloud run services update-traffic icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --to-revisions "$MAIL_REVISION=100"
gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='yaml(status.traffic)'
```

Complete [Verify what is serving](#verify-what-is-serving) above and require the
same image and expected switches before continuing.

Keep the prompted `MAIL_FROM_NAME` and allowlisted `MAIL_FROM_ADDRESSES` in place.
Keep `confirm_send` on **Always ask** (or use **Manual mode**). First approve a single message to
your own primary address; check actual receipt, bounces, Sent and draft cleanup.
`applied` means SMTP acceptance, not delivery. If the result is `unknown`, inspect
mail read-only and never retry the submission. Never clear/reset the live send
ledger: it prevents duplicate submissions across restarts and releases.

## Warm ping

After replacing PROJECT_NUMBER with the value printed at bootstrap:

```bash
gcloud services enable cloudscheduler.googleapis.com --project icloud-mcp-512404
gcloud scheduler jobs create http icloud-mcp-mail-warm-ping --project icloud-mcp-512404 --location us-central1 --schedule '*/5 * * * *' --time-zone Etc/UTC --uri 'https://icloud-mcp-mail-PROJECT_NUMBER.us-central1.run.app/ping' --http-method GET
```

This mitigates cold starts exceeding Claude's OAuth timeout; it does not
guarantee warmth. The second job's free-tier cost is UNVERIFIED.

## Disable, revoke, release and rollback

Disable sends and writes, keeping reads:

```bash
gcloud run services update icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --update-env-vars '^|^ALLOW_MAIL_SEND=false|ALLOW_MAIL_WRITES=false'
MAIL_REVISION=$(gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='value(status.latestCreatedRevisionName)')
gcloud run revisions describe "$MAIL_REVISION" --project icloud-mcp-512404 --region us-central1 --format=json | python3 -c '
import json, sys
r = json.load(sys.stdin)
c = r["spec"]["containers"][0]
e = {v["name"]: v.get("value", "<secret reference: STOP>") for v in c.get("env", [])}
print("revision:", r["metadata"]["name"], "image:", c["image"], "digest:", r.get("status", {}).get("imageDigest", "UNVERIFIED"))
for k in ("SERVICE", "ENABLE_MAIL", "ALLOW_MAIL_WRITES", "ALLOW_MAIL_SEND"):
    print(k + "=" + e.get(k, "calendar" if k == "SERVICE" else "false"))
'
```

Expected: `SERVICE=mail`, `ENABLE_MAIL=true`, `ALLOW_MAIL_WRITES=false`, `ALLOW_MAIL_SEND=false`.
**Stop if the image or effective switches are unexpected:** the latest template
may be a failed release candidate. Only after verifying them, route traffic:

```bash
gcloud run services update-traffic icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --to-revisions "$MAIL_REVISION=100"
gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='yaml(status.traffic)'
```

Complete [Verify what is serving](#verify-what-is-serving) above and require the
same image and expected switches before continuing.

Turn mail off (startup refuses mail mode while disabled). Run the inspection
below even if the update fails. A non-ready revision cannot take traffic; if the
update or traffic move fails, the old revision can still allow mail access.
Use the disconnect/delete procedure below to stop access in that case:

```bash
gcloud run services update icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --update-env-vars '^|^ALLOW_MAIL_SEND=false|ALLOW_MAIL_WRITES=false|ENABLE_MAIL=false'
MAIL_REVISION=$(gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='value(status.latestCreatedRevisionName)')
gcloud run revisions describe "$MAIL_REVISION" --project icloud-mcp-512404 --region us-central1 --format=json | python3 -c '
import json, sys
r = json.load(sys.stdin)
c = r["spec"]["containers"][0]
e = {v["name"]: v.get("value", "<secret reference: STOP>") for v in c.get("env", [])}
print("revision:", r["metadata"]["name"], "image:", c["image"], "digest:", r.get("status", {}).get("imageDigest", "UNVERIFIED"))
for k in ("SERVICE", "ENABLE_MAIL", "ALLOW_MAIL_WRITES", "ALLOW_MAIL_SEND"):
    print(k + "=" + e.get(k, "calendar" if k == "SERVICE" else "false"))
'
```

Expected: `SERVICE=mail`, `ENABLE_MAIL=false`, `ALLOW_MAIL_WRITES=false`, `ALLOW_MAIL_SEND=false`.
**Stop if the image or effective switches are unexpected:** the latest template
may be a failed release candidate. Only after verifying them, route traffic:

```bash
gcloud run services update-traffic icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --to-revisions "$MAIL_REVISION=100"
gcloud run services describe icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --format='yaml(status.traffic)'
```

Complete [Verify what is serving](#verify-what-is-serving) above and require the
same image and expected switches before continuing.

```bash
gcloud scheduler jobs pause icloud-mcp-mail-warm-ping --project icloud-mcp-512404 --location us-central1
```

Only treat mail as off after verifying the serving state or deleting the service.
A failed new revision may leave the previous revision serving. To stop all mail
access, disconnect iCloud Mail in claude.ai and delete the mail service:

```bash
gcloud run services delete icloud-mcp-mail --project icloud-mcp-512404 --region us-central1
gcloud scheduler jobs delete icloud-mcp-mail-warm-ping --project icloud-mcp-512404 --location us-central1
```

Revoke the **mail-only** app-specific password at account.apple.com, revoke the
mail GitHub OAuth App authorization and delete that App if retiring it. Retire
only the three mail secrets and mail service account listed above. Do not delete
the shared Firestore database or calendar resources. Retain the send ledger for
its duplicate-protection windows if mail could be restarted.

For routine releases from a clean committed tree:

```bash
SERVICE=icloud-mcp-mail deploy/cloudrun/release.sh
```

The script preserves live settings, compares protected settings on a no-traffic
candidate, smoke-tests it, then moves traffic. Mail rollback history is
`deploy/cloudrun/last-release-icloud-mcp-mail.txt`; calendar still uses
`last-release.txt`. Keep the serving and previous revision/images. Use the exact
rollback command printed by the release (replace PREVIOUS_MAIL_REVISION below):

```bash
gcloud run services update-traffic icloud-mcp-mail --project icloud-mcp-512404 --region us-central1 --to-revisions PREVIOUS_MAIL_REVISION=100
```

Rollback restores that revision's write switches too; review them first. Pending
confirm tokens vanish across revisions. Unknown sends must be checked read-only,
never resubmitted. Read logs with short freshness windows and redact OAuth
`code=`/`state=` query values before sharing them.

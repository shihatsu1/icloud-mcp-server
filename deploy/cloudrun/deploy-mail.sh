#!/usr/bin/env bash
# Deploy the iCloud Mail MCP server to Google Cloud Run. Run from the repository root:
#   deploy/cloudrun/deploy-mail.sh YOUR_PROJECT_ID
#
# Secrets are typed at hidden prompts and piped to Secret Manager over stdin. They are never put on a
# command line (visible in `ps`), never echoed, never written to a file. Safe to re-run.
set -euo pipefail

# BOOTSTRAP ONLY. For routine releases of the running service use deploy/cloudrun/release.sh: this script's
# --set-env-vars would reset the live settings (including the mail write switches) to the bootstrap defaults.
PROJECT_ID="${1:?usage: deploy/cloudrun/deploy-mail.sh PROJECT_ID [--bootstrap-again]}"
BOOTSTRAP_AGAIN="${2:-}"
REGION="${REGION:-us-central1}"          # a Tier 1 region (larger free allowances, per Google's pricing page)
RUN_SERVICE="icloud-mcp-mail"
SA_NAME="icloud-mcp-mail-run"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

S_APP_PASSWORD="icloud-mail-app-password"
S_GITHUB_SECRET="icloud-mcp-mail-github-client-secret"
S_JWT_KEY="icloud-mcp-mail-jwt-signing-key"

say() { printf '\n== %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }

put_secret() { # put_secret NAME  (reads the value from stdin)
  local name="$1" value
  IFS= read -r value
  [ -n "$value" ] || { echo "empty value for $name; aborting" >&2; exit 1; }
  if gcloud secrets describe "$name" --project "$PROJECT_ID" >/dev/null 2>&1; then
    printf '%s' "$value" | gcloud secrets versions add "$name" --data-file=- --project "$PROJECT_ID" >/dev/null
  else
    printf '%s' "$value" | gcloud secrets create "$name" --replication-policy=automatic --data-file=- --project "$PROJECT_ID" >/dev/null
  fi
  value=""
}

ask() { # ask VARNAME "prompt"
  local __var="$1" __prompt="$2" __val
  read -r -p "$__prompt: " __val
  [ -n "$__val" ] || { echo "a value is required" >&2; exit 1; }
  printf -v "$__var" '%s' "$__val"
}

ask_secret() { # ask_secret SECRET_NAME "prompt"  (hidden input; goes straight to Secret Manager)
  local name="$1" prompt="$2" value
  read -r -s -p "$prompt (hidden): " value
  echo
  [ -n "$value" ] || { echo "a value is required" >&2; exit 1; }
  printf '%s\n' "$value" | put_secret "$name"
  value=""
}

if gcloud run services describe "$RUN_SERVICE" --project "$PROJECT_ID" --region "$REGION" >/dev/null 2>&1 \
   && [ "$BOOTSTRAP_AGAIN" != "--bootstrap-again" ]; then
  echo "The service $RUN_SERVICE already exists. Use deploy/cloudrun/release.sh for releases." >&2
  echo "(Re-running this bootstrap resets env vars such as ALLOW_MAIL_WRITES and ALLOW_MAIL_SEND; pass --bootstrap-again only if you mean that.)" >&2
  exit 3
fi

PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
BASE_URL="https://${RUN_SERVICE}-${PROJECT_NUMBER}.${REGION}.run.app"

say "Your service URL will be (Google's deterministic URL form)"
echo "  $BASE_URL"
echo "  MCP endpoint for Claude:            ${BASE_URL}/mcp"
echo
echo "Create a NEW GitHub OAuth App for iCloud Mail now (GitHub > Settings > Developer settings > OAuth Apps > New):"
echo "  Homepage URL:                ${BASE_URL}"
echo "  Authorization callback URL:  ${BASE_URL}/auth/callback"
echo '  Leave "Token expiration" opted out (Optional features; button reads "Opt-in").'
read -r -p "Press Enter when the OAuth App exists (you will paste its Client ID and secret next)... " _

say "Enabling Google Cloud APIs (can take a minute)"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com firestore.googleapis.com billingbudgets.googleapis.com --project "$PROJECT_ID"

say "Details (the secrets are hidden and go straight to Secret Manager)"
ask GITHUB_CLIENT_ID "GitHub OAuth App Client ID"
ask ALLOWED_GITHUB_USER_ID "Your numeric GitHub user ID"
ask ICLOUD_MAIL_ADDRESS "Your iCloud Mail address"
read -r -p "IMAP login (optional; blank uses the address local part): " ICLOUD_IMAP_USER
ask MAIL_FROM_NAME "Sender display name (spaces, dots and commas are allowed)"
read -r -p "Allowed From addresses (comma-separated; blank uses the mail address): " MAIL_FROM_ADDRESSES
MAIL_FROM_ADDRESSES="${MAIL_FROM_ADDRESSES:-$ICLOUD_MAIL_ADDRESS}"
# gcloud's alternate list delimiter must never appear in a value; commas are ordinary data.
for value in "$PROJECT_ID" "$REGION" "$BASE_URL" "$GITHUB_CLIENT_ID" "$ALLOWED_GITHUB_USER_ID" \
  "$ICLOUD_MAIL_ADDRESS" "$ICLOUD_IMAP_USER" "$MAIL_FROM_NAME" "$MAIL_FROM_ADDRESSES"; do
  case "$value" in *'|'*) echo "Values must not contain the gcloud delimiter |; aborting" >&2; exit 1;; esac
done
IMAP_ENV=""
if [ -n "$ICLOUD_IMAP_USER" ]; then
  IMAP_ENV="|ICLOUD_IMAP_USER=${ICLOUD_IMAP_USER}"
fi
ask_secret "$S_GITHUB_SECRET" "GitHub OAuth App Client secret"
ask_secret "$S_APP_PASSWORD" "Separate iCloud MAIL app-specific password (NOT the calendar password)"

say "Firestore database (holds encrypted OAuth sign-in state)"
if ! gcloud firestore databases describe --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud firestore databases create --location="$REGION" --type=firestore-native --project "$PROJECT_ID"
fi

say "Signing key for OAuth state (created once; never rotated silently)"
if ! gcloud secrets describe "$S_JWT_KEY" --project "$PROJECT_ID" >/dev/null 2>&1; then
  openssl rand -base64 48 | tr -d '\n' | gcloud secrets create "$S_JWT_KEY" --replication-policy=automatic --data-file=- --project "$PROJECT_ID" >/dev/null
fi

say "Service account with the minimum roles"
if ! gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$SA_NAME" --display-name="iCloud Mail MCP server (Cloud Run)" --project "$PROJECT_ID"
fi
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/datastore.user" --condition=None >/dev/null
for s in "$S_APP_PASSWORD" "$S_GITHUB_SECRET" "$S_JWT_KEY"; do
  gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:${SA_EMAIL}" \
    --role="roles/secretmanager.secretAccessor" --project "$PROJECT_ID" >/dev/null
done

say "Deploying to Cloud Run (builds the container with Cloud Build)"
gcloud run deploy "$RUN_SERVICE" --project "$PROJECT_ID" --region "$REGION" --source . \
  --service-account "$SA_EMAIL" \
  --allow-unauthenticated \
  --max-instances 1 --min-instances 0 \
  --memory 512Mi --cpu 1 --cpu-boost --timeout 300 \
  --set-env-vars "^|^SERVICE=mail|ENABLE_MAIL=true|PUBLIC_BASE_URL=${BASE_URL}|ICLOUD_MAIL_ADDRESS=${ICLOUD_MAIL_ADDRESS}${IMAP_ENV}|MAIL_FROM_NAME=${MAIL_FROM_NAME}|MAIL_FROM_ADDRESSES=${MAIL_FROM_ADDRESSES}|ALLOW_MAIL_WRITES=false|ALLOW_MAIL_SEND=false|MAIL_SEND_STORE=firestore|MAIL_SENT_COPY=append|GITHUB_CLIENT_ID=${GITHUB_CLIENT_ID}|ALLOWED_GITHUB_USER_ID=${ALLOWED_GITHUB_USER_ID}|STATE_BACKEND=firestore|STATE_NAMESPACE=mail|GOOGLE_CLOUD_PROJECT=${PROJECT_ID}|DEFAULT_TIMEZONE=Asia/Tokyo|DISPLAY_TIMEZONES=Asia/Tokyo,Asia/Manila" \
  --set-secrets "ICLOUD_MAIL_APP_PASSWORD=${S_APP_PASSWORD}:latest,GITHUB_CLIENT_SECRET=${S_GITHUB_SECRET}:latest,JWT_SIGNING_KEY=${S_JWT_KEY}:latest"

say "Cost guard: a \$1 budget alert (best effort; check it exists in the console)"
BILLING_ACCOUNT="$(gcloud billing projects describe "$PROJECT_ID" --format='value(billingAccountName)' 2>/dev/null || true)"
BILLING_ACCOUNT="${BILLING_ACCOUNT#billingAccounts/}"
if [ -n "$BILLING_ACCOUNT" ]; then
  gcloud billing budgets create --billing-account="$BILLING_ACCOUNT" \
    --display-name="icloud-mcp-mail guard" --budget-amount=1USD \
    --filter-projects="projects/${PROJECT_NUMBER}" \
    --threshold-rule=percent=0.5 --threshold-rule=percent=1.0 >/dev/null \
    || warn "could not create the budget alert; create one by hand in Billing > Budgets & alerts"
else
  warn "no billing account found on the project; Cloud Run needs one. Link billing, then re-run."
fi

say "Done. Checks to run now:"
echo "  curl -s -o /dev/null -w '%{http_code}\n' ${BASE_URL}/ping        # expect 200"
echo "  curl -si -X POST ${BASE_URL}/mcp | head -5                          # expect 401 + WWW-Authenticate"
echo "  Then add ${BASE_URL}/mcp as the iCloud Mail custom connector in Claude (docs/RUNBOOK-MAIL.md)."

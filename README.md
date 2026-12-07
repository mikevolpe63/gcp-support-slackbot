# GCP Cloud Support Slackbot

A standalone Python (**Slack Bolt + Flask**) Slackbot designed for **Google Cloud Run** that lets engineering and SRE teams open, comment on, escalate, close, and monitor Google Cloud Support cases directly in Slack using the **Cloud Support API v2**.

## Key Features

- **Open Cases Interactively (`/gcp-support open`)**
  - Opens a Slack modal with project/org targeting, priority (`P1`–`P4`), live searchable GCP issue classifications (`caseClassifications.search` backed by an in-memory TTL cache), detailed description, optional CC emails, and optional `testCase=true` mode.
  - Posts a rich case card in the channel and binds the thread to the case in Cloud Firestore.
- **Escalate Cases (`/gcp-support escalate` & One-Click Buttons)**
  - Supports Cloud Support API v2 `cases.escalate` with all official escalation reasons (`RESOLUTION_TIME`, `TECHNICAL_EXPERTISE`, `BUSINESS_IMPACT`) and justification.
  - Accessible from slash commands, the case card's **Escalate Case** button, or pre-filled from an SLA staleness alert.
- **Hybrid Real-Time + Polling Case Monitoring**
  - **Real-time Pub/Sub push (`/pubsub/push`)**: Consumes Cloud Support v2 `SupportEventSubscription` notifications (`CASE_CREATED`, `CASE_UPDATED`, `COMMENT_ADDED`, `ATTACHMENT_ADDED`, `ATTACHMENT_DELETED`), fetches full details from CSAPI, and streams updates into the case's Slack thread.
  - **Polling fallback (`/jobs/poll`)**: Periodically queries `cases.search` with `updateTime>"..."` (using a configurable 30-minute overlap window) and `cases.comments.list` to catch any missed events and support project-scoped deployments without an org-level subscription.
  - **Idempotent deduplication**: Tracks seen comments, attachments, and case states in Cloud Firestore so Pub/Sub, polling, and outbound Slack comments never produce duplicate messages or echo loops.
- **Automated SLA Staleness Alerts (`/jobs/sla-check`)**
  - Evaluates open, unescalated cases waiting on Google Support (`NEW` / `IN_PROGRESS_GOOGLE_SUPPORT`) against configurable per-priority SLA thresholds (`P0`/`P1`: 15m, `P2`: 4h, `P3`: 8h, `P4`: 24h by default).
  - Re-verifies live case state before alerting, broadcasts urgent (`P0`/`P1`) alerts to the channel, and includes one-click **Escalate Case** (pre-filled with justification) and **Snooze** buttons.
- **Bidirectional Commenting & Case Controls**
  - Add comments via the **Add Comment** button, `/gcp-support comment <id> [message]`, or by mentioning `@GCP Support Bot <message>` inside a tracked case thread (regular team chatter in the thread is never forwarded accidentally).
  - Update priority (`/gcp-support priority <id> <P1-P4>` using `updateMask=priority`), check live status, list open/closed cases, refresh, or close cases with confirmation.

---

## Architecture

```text
                        ┌────────────────────────────────────┐
Slack Users ──(HTTPS)──▶│  Cloud Run (Flask + Slack Bolt)    │
                        │                                    │
  /gcp-support ────────▶│  POST /slack/events (HMAC-SHA256)  │
  Buttons / Modals ────▶│                                    │
                        │  POST /pubsub/push  (Google OIDC)  │◀── Cloud Pub/Sub Push
                        │  POST /jobs/poll    (Google OIDC)  │◀── Cloud Scheduler (5m)
                        │  POST /jobs/sla-check (OIDC)       │◀── Cloud Scheduler (5m)
                        │  GET  /healthz                     │
                        └─────────┬────────────────┬─────────┘
                                  │                │
                                  ▼                ▼
                    Cloud Support API v2     Cloud Firestore
                   (cloudsupport.googleapis) (Case↔Thread state,
                                              seen comments, cursor)
```

---

## Slack Commands

| Command | Description |
| :--- | :--- |
| `/gcp-support` or `/gcp-support open` | Open the interactive **Open GCP Support Case** modal |
| `/gcp-support escalate [case_id]` | Open the **Escalate Support Case** modal |
| `/gcp-support status <case_id>` | Show live status and action card for a case |
| `/gcp-support list [open\|closed\|all]` | List support cases under `GCP_SUPPORT_PARENT` |
| `/gcp-support comment <case_id> [text]` | Post a comment directly or open the comment modal |
| `/gcp-support priority <case_id> <P1-P4>` | Update a case's priority (`updateMask=priority`) |
| `/gcp-support close <case_id>` | Close a support case |
| `/gcp-support sync` | Run an immediate poll + SLA staleness check |
| `/gcp-support help` | Display command reference |
| `@GCP Support Bot <message>` (in thread) | Post a comment on the linked support case |

---

## Prerequisites & Setup

### 1. Create the Slack App

1. Go to [api.slack.com/apps](https://api.slack.com/apps) and choose **Create New App → From a manifest**.
2. Paste the contents of [`slack_manifest.yaml`](slack_manifest.yaml) (you can update `REPLACE_WITH_CLOUD_RUN_URL` after step 3).
3. Install the app to your workspace and copy:
   - **Bot User OAuth Token** (`xoxb-...`)
   - **Signing Secret** (under *Basic Information → App Credentials*)

### 2. Store Slack Secrets in Secret Manager

```bash
export PROJECT_ID="my-bot-host-project"

printf '%s' "xoxb-your-bot-token" | \
  gcloud secrets create slack-bot-token --data-file=- --project="${PROJECT_ID}"

printf '%s' "your-signing-secret" | \
  gcloud secrets create slack-signing-secret --data-file=- --project="${PROJECT_ID}"
```

### 3. Deploy to Cloud Run

Make sure Firestore is initialized in Native mode in `PROJECT_ID`, then run:

```bash
chmod +x scripts/deploy.sh scripts/setup_pubsub_subscription.sh

PROJECT_ID="my-bot-host-project" \
GCP_SUPPORT_PARENT="organizations/123456789" \
DEFAULT_SLACK_CHANNEL="C0123456789" \
GCP_DEFAULT_PROJECT="my-prod-project" \
REGION="us-central1" \
./scripts/deploy.sh
```

> **Note:** If you only want project-level scope without organization-wide Pub/Sub events, set `GCP_SUPPORT_PARENT="projects/my-prod-project"`. Polling via `/jobs/poll` works for both project and organization parents.

### 4. Finish Slack & Pub/Sub Wiring

1. In your Slack App settings, update **Slash Commands**, **Interactivity Request URL**, **Options Load URL**, and **Event Subscriptions Request URL** to:
   `https://<your-cloud-run-url>/slack/events`
2. Invite `@GCP Support Bot` to your default channel (`DEFAULT_SLACK_CHANNEL`) and any incident channels where teams will use `/gcp-support`.
3. For real-time organization-level event delivery via Cloud Support v2 `SupportEventSubscription`, run:

```bash
ORG_ID="123456789" \
PROJECT_ID="my-bot-host-project" \
PUBSUB_TOPIC="gcp-support-events" \
./scripts/setup_pubsub_subscription.sh
```

Verify the response shows `"state": "WORKING"`.

---

## Local Development & Testing

### Run Unit Tests (Zero External Dependencies Required)

All core modules can be tested directly with Python's standard library `unittest` (or `pytest` if installed):

```bash
python3 -m unittest discover -s tests -v
```

### Run Locally with a Virtualenv

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
# Edit .env with STATE_BACKEND=memory, VERIFY_GCP_OIDC=false, and your Slack tokens
set -a; source .env; set +a
python3 -m bot.app
```

---

## Security Notes

- **Slack requests (`/slack/events`)** are authenticated by Slack Bolt's HMAC-SHA256 signing secret verification.
- **Pub/Sub push (`/pubsub/push`) and Cloud Scheduler (`/jobs/poll`, `/jobs/sla-check`)** endpoints verify Google-signed OIDC Bearer tokens (`VERIFY_GCP_OIDC=true`) against both `SERVICE_URL` and `ALLOWED_PUSH_SERVICE_ACCOUNTS`.
- **Cloud Support IAM**: The runtime service account needs `roles/cloudsupport.techSupportEditor` (and `roles/resourcemanager.organizationViewer` for org-scoped access). Note that case escalation requires a GCP Customer Care tier that includes technical support escalations (e.g., Enhanced or Premium Support).
- **Backup path**: Per Google Cloud Support API best practices, ensure on-call responders retain direct Google Cloud Console permissions to open P1 cases if Slack or the bot service is degraded.

#!/usr/bin/env bash
# Provisions GCP infrastructure and deploys the GCP Support Slackbot to Cloud Run.
#
# Required environment variables:
#   PROJECT_ID              - GCP project hosting Cloud Run, Firestore, Pub/Sub, Scheduler
#   GCP_SUPPORT_PARENT      - 'organizations/<ORG_ID>' or 'projects/<PROJECT_ID>'
#   DEFAULT_SLACK_CHANNEL   - Slack channel ID (e.g., C0123456789)
#
# Optional environment variables:
#   REGION                  - Cloud Run & Scheduler region (default: us-central1)
#   SERVICE_NAME            - Cloud Run service name (default: gcp-support-slackbot)
#   PUBSUB_TOPIC            - Pub/Sub topic for Cloud Support events (default: gcp-support-events)
#   GCP_DEFAULT_PROJECT     - Default project pre-filled in the Open Case modal
#   GCP_ALLOW_TEST_CASES    - 'true' or 'false' (default: false)

set -euo pipefail

: "${PROJECT_ID:?Set PROJECT_ID to the host GCP project ID}"
: "${GCP_SUPPORT_PARENT:?Set GCP_SUPPORT_PARENT (e.g. organizations/123456789 or projects/my-proj)}"
: "${DEFAULT_SLACK_CHANNEL:?Set DEFAULT_SLACK_CHANNEL (e.g. C0123456789)}"

REGION="${REGION:-us-central1}"
SERVICE_NAME="${SERVICE_NAME:-gcp-support-slackbot}"
PUBSUB_TOPIC="${PUBSUB_TOPIC:-gcp-support-events}"
PUBSUB_SUBSCRIPTION="${PUBSUB_SUBSCRIPTION:-${PUBSUB_TOPIC}-push}"
RUNTIME_SA_NAME="${RUNTIME_SA_NAME:-gcp-support-slackbot-sa}"
INVOKER_SA_NAME="${INVOKER_SA_NAME:-gcp-support-bot-invoker}"
RUNTIME_SA="${RUNTIME_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
INVOKER_SA="${INVOKER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "==> 1. Enabling required Google Cloud APIs in ${PROJECT_ID}..."
gcloud services enable \
  cloudsupport.googleapis.com \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  firestore.googleapis.com \
  pubsub.googleapis.com \
  cloudscheduler.googleapis.com \
  secretmanager.googleapis.com \
  --project="${PROJECT_ID}"

echo "==> 2. Creating service accounts (idempotent)..."
gcloud iam service-accounts create "${RUNTIME_SA_NAME}" \
  --display-name="GCP Support Slackbot Runtime SA" \
  --project="${PROJECT_ID}" 2>/dev/null || true

gcloud iam service-accounts create "${INVOKER_SA_NAME}" \
  --display-name="GCP Support Slackbot Pub/Sub & Scheduler Invoker SA" \
  --project="${PROJECT_ID}" 2>/dev/null || true

echo "==> 3. Granting IAM roles to runtime SA (${RUNTIME_SA})..."
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/datastore.user" \
  --quiet

if [[ "${GCP_SUPPORT_PARENT}" == organizations/* ]]; then
  ORG_ID="${GCP_SUPPORT_PARENT#organizations/}"
  gcloud organizations add-iam-policy-binding "${ORG_ID}" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/cloudsupport.techSupportEditor" \
    --quiet
  gcloud organizations add-iam-policy-binding "${ORG_ID}" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/resourcemanager.organizationViewer" \
    --quiet
else
  TARGET_PROJECT="${GCP_SUPPORT_PARENT#projects/}"
  gcloud projects add-iam-policy-binding "${TARGET_PROJECT}" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/cloudsupport.techSupportEditor" \
    --quiet
fi

echo "==> 4. Ensuring Secret Manager secrets exist and granting accessor role..."
for SECRET_NAME in slack-bot-token slack-signing-secret; do
  if ! gcloud secrets describe "${SECRET_NAME}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    echo "ERROR: Secret '${SECRET_NAME}' not found in project '${PROJECT_ID}'."
    echo "Create it first with:"
    echo "  printf '%s' '<value>' | gcloud secrets create ${SECRET_NAME} --data-file=- --project=${PROJECT_ID}"
    exit 1
  fi
  gcloud secrets add-iam-policy-binding "${SECRET_NAME}" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="${PROJECT_ID}" \
    --quiet
done

echo "==> 5. Deploying Cloud Run service '${SERVICE_NAME}'..."
# Note: --allow-unauthenticated is required so Slack can POST to /slack/events
# (verified via SLACK_SIGNING_SECRET). Internal endpoints (/pubsub/push,
# /jobs/poll, /jobs/sla-check) enforce Google OIDC JWT verification against
# ALLOWED_PUSH_SERVICE_ACCOUNTS inside the application.
gcloud run deploy "${SERVICE_NAME}" \
  --source="${APP_DIR}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --service-account="${RUNTIME_SA}" \
  --allow-unauthenticated \
  --no-cpu-throttling \
  --min-instances=0 \
  --max-instances=5 \
  --concurrency=20 \
  --set-secrets="SLACK_BOT_TOKEN=slack-bot-token:latest,SLACK_SIGNING_SECRET=slack-signing-secret:latest" \
  --set-env-vars="GCP_SUPPORT_PARENT=${GCP_SUPPORT_PARENT},DEFAULT_SLACK_CHANNEL=${DEFAULT_SLACK_CHANNEL},GCP_DEFAULT_PROJECT=${GCP_DEFAULT_PROJECT:-},GCP_ALLOW_TEST_CASES=${GCP_ALLOW_TEST_CASES:-false},STATE_BACKEND=firestore,FIRESTORE_PROJECT=${PROJECT_ID},VERIFY_GCP_OIDC=true,ALLOWED_PUSH_SERVICE_ACCOUNTS=${INVOKER_SA}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --format='value(status.url)')"

echo "==> 6. Updating SERVICE_URL=${SERVICE_URL} on Cloud Run..."
gcloud run services update "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --update-env-vars="SERVICE_URL=${SERVICE_URL}"

echo "==> 7. Provisioning Pub/Sub topic and OIDC-authenticated push subscription..."
gcloud pubsub topics create "${PUBSUB_TOPIC}" \
  --project="${PROJECT_ID}" 2>/dev/null || true

gcloud pubsub topics add-iam-policy-binding "${PUBSUB_TOPIC}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:cloud-support-apievents@system.gserviceaccount.com" \
  --role="roles/pubsub.publisher" \
  --quiet

if gcloud pubsub subscriptions describe "${PUBSUB_SUBSCRIPTION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud pubsub subscriptions modify-push-config "${PUBSUB_SUBSCRIPTION}" \
    --project="${PROJECT_ID}" \
    --push-endpoint="${SERVICE_URL}/pubsub/push" \
    --push-auth-service-account="${INVOKER_SA}" \
    --push-auth-token-audience="${SERVICE_URL}/pubsub/push"
else
  gcloud pubsub subscriptions create "${PUBSUB_SUBSCRIPTION}" \
    --project="${PROJECT_ID}" \
    --topic="${PUBSUB_TOPIC}" \
    --push-endpoint="${SERVICE_URL}/pubsub/push" \
    --push-auth-service-account="${INVOKER_SA}" \
    --push-auth-token-audience="${SERVICE_URL}/pubsub/push" \
    --ack-deadline=30 \
    --min-retry-delay=10s \
    --max-retry-delay=300s
fi

echo "==> 8. Provisioning Cloud Scheduler jobs (polling fallback + SLA check)..."
upsert_scheduler_job() {
  local JOB_NAME="$1"
  local SCHEDULE="$2"
  local ENDPOINT="$3"

  if gcloud scheduler jobs describe "${JOB_NAME}" --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud scheduler jobs update http "${JOB_NAME}" \
      --location="${REGION}" \
      --project="${PROJECT_ID}" \
      --schedule="${SCHEDULE}" \
      --uri="${ENDPOINT}" \
      --http-method=POST \
      --oidc-service-account-email="${INVOKER_SA}" \
      --oidc-token-audience="${ENDPOINT}"
  else
    gcloud scheduler jobs create http "${JOB_NAME}" \
      --location="${REGION}" \
      --project="${PROJECT_ID}" \
      --schedule="${SCHEDULE}" \
      --uri="${ENDPOINT}" \
      --http-method=POST \
      --oidc-service-account-email="${INVOKER_SA}" \
      --oidc-token-audience="${ENDPOINT}"
  fi
}

upsert_scheduler_job "${SERVICE_NAME}-poll" "*/5 * * * *" "${SERVICE_URL}/jobs/poll"
upsert_scheduler_job "${SERVICE_NAME}-sla-check" "*/5 * * * *" "${SERVICE_URL}/jobs/sla-check"

echo ""
echo "========================================================================="
echo "Deployment complete!"
echo "Service URL: ${SERVICE_URL}"
echo ""
echo "Next steps:"
echo "  1. Update slack_manifest.yaml URLs to: ${SERVICE_URL}/slack/events"
echo "  2. Invite the bot to Slack channel ${DEFAULT_SLACK_CHANNEL}"
if [[ "${GCP_SUPPORT_PARENT}" == organizations/* ]]; then
  echo "  3. Enable real-time Pub/Sub events for your organization:"
  echo "     ORG_ID=${GCP_SUPPORT_PARENT#organizations/} PROJECT_ID=${PROJECT_ID} PUBSUB_TOPIC=${PUBSUB_TOPIC} ./scripts/setup_pubsub_subscription.sh"
fi
echo "========================================================================="

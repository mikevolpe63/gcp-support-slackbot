#!/usr/bin/env bash
# Registers an organization-level Cloud Support API v2 SupportEventSubscription
# so Google Cloud Support publishes real-time case/comment/attachment events to
# your Pub/Sub topic.
#
# Required environment variables:
#   ORG_ID        - Numeric GCP organization ID (e.g., 123456789)
#   PROJECT_ID    - GCP project containing the Pub/Sub topic
#
# Optional environment variables:
#   PUBSUB_TOPIC  - Pub/Sub topic name (default: gcp-support-events)

set -euo pipefail

: "${ORG_ID:?Set ORG_ID to your numeric GCP organization ID}"
: "${PROJECT_ID:?Set PROJECT_ID to the GCP project hosting the Pub/Sub topic}"
PUBSUB_TOPIC="${PUBSUB_TOPIC:-gcp-support-events}"
TOPIC_RESOURCE="projects/${PROJECT_ID}/topics/${PUBSUB_TOPIC}"

echo "==> Granting roles/pubsub.publisher to cloud-support-apievents@system.gserviceaccount.com..."
gcloud pubsub topics add-iam-policy-binding "${PUBSUB_TOPIC}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:cloud-support-apievents@system.gserviceaccount.com" \
  --role="roles/pubsub.publisher" \
  --quiet

echo "==> Creating Cloud Support v2 SupportEventSubscription for organizations/${ORG_ID}..."
ACCESS_TOKEN="$(gcloud auth print-access-token)"
curl -fsS -X POST \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "x-goog-user-project: ${PROJECT_ID}" \
  -H "Content-Type: application/json" \
  "https://cloudsupport.googleapis.com/v2/organizations/${ORG_ID}/supportEventSubscriptions" \
  -d "{\"pubSubTopic\": \"${TOPIC_RESOURCE}\"}"

echo ""
echo "==> Verify the returned JSON above has \"state\": \"WORKING\"."

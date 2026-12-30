#!/usr/bin/env bash
set -euo pipefail

# One-time, administrator-only grant for the importer runtime.
# This is intentionally not Terraform-managed: the GitHub deploy identity must
# not have permission to change project-wide IAM policies.

PROJECT_ID=""
SERVICE_ACCOUNT="episode-calendar-import"

usage() {
  echo "Usage: $0 --project PROJECT_ID [--service-account ACCOUNT_ID]" >&2
  echo "  --service-account ACCOUNT_ID (default: episode-calendar-import)" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT_ID="$2"; shift 2 ;;
    --service-account) SERVICE_ACCOUNT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

[[ -n "$PROJECT_ID" ]] || { usage; exit 2; }
IMPORT_EMAIL="${SERVICE_ACCOUNT}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud projects describe "$PROJECT_ID" >/dev/null
gcloud iam service-accounts describe "$IMPORT_EMAIL" --project="$PROJECT_ID" >/dev/null
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --role=roles/cloudsql.client \
  --member="serviceAccount:${IMPORT_EMAIL}" \
  >/dev/null

echo "Granted roles/cloudsql.client to ${IMPORT_EMAIL} in ${PROJECT_ID}."

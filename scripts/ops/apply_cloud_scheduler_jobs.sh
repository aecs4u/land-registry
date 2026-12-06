#!/usr/bin/env bash
# Provision the saved-parcel alert Cloud Run Job and its hourly trigger.
# Called by the shared cloudrun-deploy.yml scheduler.provision hook.
set -euo pipefail

CONFIG="${CLOUDRUN_CONFIG:-.cloudrun.yml}"

fail() {
  printf 'Cloud Scheduler provisioning: %s\n' "$1" >&2
  exit 1
}

[[ -f "$CONFIG" ]] || fail "manifest not found: $CONFIG"
SCHEDULER_ENABLED="$(yq -r '.scheduler.enabled // false' "$CONFIG")"
# Cleanup has to be shown to run before the trigger may be enabled. This switch
# deploys only the job, for manual execution; the code release gates still apply.
VERIFY_JOB="$(yq -r '.scheduler.deploy_job_for_verification // false' "$CONFIG")"
if [[ "$SCHEDULER_ENABLED" != "true" && "$VERIFY_JOB" != "true" ]]; then
  printf 'Cloud Scheduler provisioning skipped: scheduler.enabled is not true in %s\n' "$CONFIG"
  exit 0
fi

[[ "$(yq -r '.retention.document_archive_days // 0' "$CONFIG")" == "30" ]] \
  || fail "retention.document_archive_days must remain 30"
[[ "$(yq -r '.retention.resolved_alert_days // 0' "$CONFIG")" == "90" ]] \
  || fail "retention.resolved_alert_days must remain 90"
[[ "$(yq -r '.retention.deleted_backup_max_days // 0' "$CONFIG")" == "30" ]] \
  || fail "retention.deleted_backup_max_days must remain 30"
if [[ "$SCHEDULER_ENABLED" == "true" ]]; then
  [[ "$(yq -r '.retention.backup_restore_verified // false' "$CONFIG")" == "true" ]] \
    || fail "database/object-store backup expiry and restore behavior are not marked verified in $CONFIG"
fi

PROJECT_ID="${GCP_PROJECT_ID:?GCP_PROJECT_ID is required}"
RUN_REGION="${GCP_REGION:?GCP_REGION is required}"
SERVICE="${CLOUD_RUN_SERVICE:-$(yq -r '.service // ""' "$CONFIG")}"

[[ -n "$SERVICE" ]] || fail "service name is missing from $CONFIG"

JOB="$(yq -r '.scheduler.job // ""' "$CONFIG")"
SCHEDULER_NAME="$(yq -r '.scheduler.name // ""' "$CONFIG")"
SCHEDULE="$(yq -r '.scheduler.schedule // ""' "$CONFIG")"
SCHEDULER_REGION="$(yq -r '.scheduler.region // ""' "$CONFIG")"
TIME_ZONE="$(yq -r '.scheduler.time_zone // "Etc/UTC"' "$CONFIG")"
TASK_TIMEOUT="$(yq -r '.scheduler.task_timeout // "900s"' "$CONFIG")"
JOB_MAX_RETRIES="$(yq -r '.scheduler.job_max_retries // 3' "$CONFIG")"
ATTEMPT_DEADLINE="$(yq -r '.scheduler.attempt_deadline // "320s"' "$CONFIG")"
MAX_RETRY_ATTEMPTS="$(yq -r '.scheduler.max_retry_attempts // 3' "$CONFIG")"
RUNTIME_SERVICE_ACCOUNT="$(yq -r '.runtime_service_account // ""' "$CONFIG")"
INVOKER_EMAIL="$(yq -r '.scheduler.invoker_service_account // .runtime_service_account // ""' "$CONFIG")"

[[ -n "$JOB" ]] || fail "scheduler.job is required"
[[ -n "$SCHEDULER_NAME" ]] || fail "scheduler.name is required"
[[ -n "$SCHEDULE" ]] || fail "scheduler.schedule is required"
[[ -n "$SCHEDULER_REGION" ]] || SCHEDULER_REGION="$RUN_REGION"
[[ -n "$RUNTIME_SERVICE_ACCOUNT" ]] || fail "runtime_service_account is required for the alert job"
[[ -n "$INVOKER_EMAIL" ]] || fail "scheduler.invoker_service_account is required"

DB_SECRET="$(yq -r '.secrets.DATABASE_URL // ""' "$CONFIG")"
STATS_SECRET="$(yq -r '.scheduler.job_secrets.STATS_POSTGRES_DSN // ""' "$CONFIG")"
FIRMS_SECRET="$(yq -r '.secrets.FIRMS_MAP_KEY // ""' "$CONFIG")"
[[ -n "$DB_SECRET" ]] || fail "secrets.DATABASE_URL is required for saved parcels and notifications"
[[ -n "$STATS_SECRET" ]] || fail "scheduler.job_secrets.STATS_POSTGRES_DSN is required for DPC and hazard sources"
[[ -n "$FIRMS_SECRET" ]] || fail "secrets.FIRMS_MAP_KEY is required for FIRMS detections"

with_latest_version() {
  if [[ "$1" == *:* ]]; then printf '%s' "$1"; else printf '%s:latest' "$1"; fi
}

IMAGE="$(gcloud run services describe "$SERVICE" \
  --region="$RUN_REGION" --project="$PROJECT_ID" \
  --format='value(spec.template.spec.containers[0].image)')"
[[ -n "$IMAGE" ]] || fail "could not read the deployed image for $SERVICE"

ENV_PAIRS="$(yq -r '(.env // {}) | to_entries | map("\(.key)=\(.value | tostring)") | join("~")' "$CONFIG")"
[[ -n "$ENV_PAIRS" ]] || fail "env must provide the alert job runtime settings"
SECRET_PAIRS="DATABASE_URL=$(with_latest_version "$DB_SECRET"),STATS_POSTGRES_DSN=$(with_latest_version "$STATS_SECRET"),FIRMS_MAP_KEY=$(with_latest_version "$FIRMS_SECRET")"
RUN_JOB_URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${RUN_REGION}/jobs/${JOB}:run"

gcloud run jobs deploy "$JOB" \
  --image="$IMAGE" \
  --region="$RUN_REGION" \
  --project="$PROJECT_ID" \
  --command=python \
  --args=-m,land_registry.parcel_alerts \
  --service-account="$RUNTIME_SERVICE_ACCOUNT" \
  --tasks=1 \
  --parallelism=1 \
  --max-retries="$JOB_MAX_RETRIES" \
  --task-timeout="$TASK_TIMEOUT" \
  --cpu=1 \
  --memory=512Mi \
  --set-env-vars="^~^${ENV_PAIRS}" \
  --set-secrets="$SECRET_PAIRS" \
  --quiet

if [[ "$SCHEDULER_ENABLED" != "true" ]]; then
  printf 'Deployed %s without a trigger. Run it manually: gcloud run jobs execute %s --region=%s --project=%s --wait\n' \
    "$JOB" "$JOB" "$RUN_REGION" "$PROJECT_ID"
  exit 0
fi

# This account already runs the web service. Cloud Run grants its scheduler
# identity invocation access only on this alert job.
gcloud iam service-accounts describe "$INVOKER_EMAIL" --project="$PROJECT_ID" >/dev/null \
  || fail "scheduler invoker service account is unavailable: $INVOKER_EMAIL"
gcloud services enable cloudscheduler.googleapis.com --project="$PROJECT_ID"

gcloud run jobs add-iam-policy-binding "$JOB" \
  --member="serviceAccount:${INVOKER_EMAIL}" \
  --role=roles/run.invoker \
  --region="$RUN_REGION" \
  --project="$PROJECT_ID" \
  --quiet

scheduler_args=(
  "$SCHEDULER_NAME"
  --location="$SCHEDULER_REGION"
  --project="$PROJECT_ID"
  --schedule="$SCHEDULE"
  --time-zone="$TIME_ZONE"
  --uri="$RUN_JOB_URI"
  --http-method=POST
  --oauth-service-account-email="$INVOKER_EMAIL"
  --attempt-deadline="$ATTEMPT_DEADLINE"
  --max-retry-attempts="$MAX_RETRY_ATTEMPTS"
  --message-body='{}'
  --headers='Content-Type=application/json'
  --quiet
)

if gcloud scheduler jobs describe "$SCHEDULER_NAME" \
  --location="$SCHEDULER_REGION" --project="$PROJECT_ID" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${scheduler_args[@]}"
else
  gcloud scheduler jobs create http "${scheduler_args[@]}"
fi

printf 'Provisioned %s and hourly scheduler %s in %s\n' "$JOB" "$SCHEDULER_NAME" "$RUN_REGION"

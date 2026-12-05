# Saved-parcel alert job

The saved-parcel matcher runs as a Cloud Run Job using the same image and
runtime identity as the web service. The deployment manifest configures an
hourly Cloud Scheduler trigger in `Europe/Rome`; the existing post-health
workflow hook deploys the job and upserts that trigger.

The job command is:

```text
python -m land_registry.parcel_alerts
```

It reads opted-in parcel rows and notifications from `DATABASE_URL`, the
hazards and source stores through `STATS_POSTGRES_DSN`, DPC bulletin records
through the hazards database, and FIRMS detections through `FIRMS_MAP_KEY`.
The Cloud Run runtime service account needs Secret Manager access to those
secrets. The deploy workflow validates secret names before building; it does
not read or print their values.

The Scheduler OAuth identity is configured as
`land-registry-runtime@apps-aecs4u.iam.gserviceaccount.com`. The workflow
identity needs permission to act as that account, manage Cloud Scheduler jobs,
and grant `roles/run.invoker` on the alert job. The Cloud Scheduler API must be
enabled; the provisioning hook enables it when permitted. The scheduler is
created only after the service passes its health check.

The job uses one task, disables Cloud Run task retries, and lets Cloud
Scheduler retry failed trigger requests. Database event uniqueness keeps
duplicate executions from creating duplicate notifications. No live job,
service account, IAM binding or schedule was created as part of this source
change.

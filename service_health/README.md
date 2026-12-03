# Service Health dashboard (prototype)

> [!IMPORTANT]
> **Status: prototype, deployed, not final.** This pipeline is live in
> `datcom-ci` and feeds a working Service Health dashboard, but the scoring
> model, coverage, and tooling are still evolving. It is parked here so the
> deployed infrastructure has an org-owned home, a code owner, and CI while
> work continues. Expect breaking changes to views and scores. See
> [Roadmap](#roadmap) for what is still to come.

The Service Health dashboard scores each Data Commons service daily on three
categories: runtime performance, delivery-pipeline robustness, and
observability. Terraform in this directory owns every GCP resource behind it.

## Deployed resources

All resources live in the hub project `datcom-ci` (region `us-central1`).

| Resource | Link |
|---|---|
| Dashboard (Looker Studio) | [Service Health dashboard][dashboard] |
| Function image | [gcf-artifacts/…health--ingest--v2][image] |
| Cloud Function | [datacommons-health-ingest-v2][function] |
| Scheduler job | [daily-metrics-ingestion][scheduler] |
| BigQuery dataset | [oncall_health][dataset] |

[dashboard]: https://datastudio.google.com/reporting/4b0aa3be-1e0a-4515-88c0-2f4dc01c40bc
[image]: https://pantheon.corp.google.com/artifacts/docker/datcom-ci/us-central1/gcf-artifacts/datcom--ci__us--central1__datacommons--health--ingest--v2?project=datcom-ci
[function]: https://pantheon.corp.google.com/functions/details/us-central1/datacommons-health-ingest-v2?project=datcom-ci
[scheduler]: https://pantheon.corp.google.com/cloudscheduler/jobs/edit/us-central1/daily-metrics-ingestion?project=datcom-ci
[dataset]: https://pantheon.corp.google.com/bigquery?project=datcom-ci&ws=!1m4!1m3!3m2!1sdatcom-ci!2soncall_health

Dashboard access is controlled by the report's sharing settings; its BigQuery
data source runs on the report owner's credentials.

The function image is built by Cloud Functions from `ingestion/` on every
deploy (repository `gcf-artifacts`, package
`datcom--ci__us--central1__datacommons--health--ingest--v2`). It belongs in
the Data Commons maintained-images inventory (`images.md` in the
dc-oncall-copilot oncall skill); keep that entry in sync if the function is
renamed or retired.

The dataset is named `oncall_health` for historical reasons: the project began
as an "On-call Health Audit". It holds only service-health data; no on-call or
paging signals are ingested today.

## How it works

```
Cloud Scheduler daily-metrics-ingestion
  (01:00 America/Los_Angeles, OIDC as health-scheduler-sa)
    -> Cloud Function Gen2 datacommons-health-ingest-v2
       (python312, internal-only ingress, runs as health-ingest-sa)
         reads  Cloud Monitoring for yesterday (UTC): request counts,
                4xx/5xx, p50/p95 latency for Cloud Run, HTTPS LB,
                Endpoints, Apigee across the datcom-ci metrics scope
         writes oncall_health.raw_metrics

Pub/Sub cloud-builds           -> BQ subscription -> cloud_builds_raw
Pub/Sub clouddeploy-operations -> BQ subscription -> cloud_deploy_raw
Observability survey Sheet     -> external table  -> observability_survey_sheet

Views -> Looker Studio dashboard (link above)
```

| Category | View | Source |
|---|---|---|
| 1. Runtime performance | `service_performance_scores` | `raw_metrics` |
| 2. Pipeline robustness | `pipeline_robustness_scores` | build/deploy events |
| 3. Observability | `observability_scores` | survey Sheet |
| Composite | `composite_health_scores` | categories 1–3 |

`deployment_events_raw` normalizes Cloud Build and Cloud Deploy events into one
stream. Cloud Build events are attributed to a service through the first build
tag (for example `tags: ['cloudrun--dc-dev']` in `cloudbuild.yaml`).

The metrics scope of `datcom-ci` includes the Data Commons mixer and website
projects (dev, autopush, staging, prod), which is how one function reads
metrics across environments.

## Layout

| Path | Contents |
|---|---|
| `terraform/` | All GCP resources |
| `terraform/environments/` | Per-environment backend config and tfvars |
| `ingestion/` | Function source; zipped and deployed as-is |
| `sql/` | View definitions, templated by Terraform |
| `smt/` | Pub/Sub transform that scrubs build events (applied out of band) |
| `tools/backfill.py` | One-off backfill of `raw_metrics` |

## Security posture

* The function runs as `health-ingest-sa` with only `roles/monitoring.viewer`
  on `datcom-ci` and `roles/bigquery.dataEditor` on the `raw_metrics` table.
* Ingress is internal-only. Cloud Scheduler in the same project is the only
  invoker (`roles/run.invoker` on the service for `health-scheduler-sa`).
* The Pub/Sub service agent can write only the two raw event tables, and
  build events are scrubbed of `substitutions` and API keys at ingest.
* The dataset ACL is project owners plus named owners. Raw tables have
  Terraform deletion protection.
* Terraform state is in a dedicated, versioned bucket readable only by
  datcom-core and named owners (see [Terraform state](#terraform-state)).
* Nothing in this directory is a secret, including
  `environments/ci-prod.tfvars`. Never add credentials to tfvars.

## Runbook

Prerequisites: Terraform 1.14 or later, `gcloud auth application-default
login`, and object access to the state bucket.

### Terraform state

State lives in a dedicated bucket, `gs://datcom-ci-service-health-tfstate`
(prefix `service-health/ci-prod`). It has uniform bucket-level access,
enforced public access prevention, object versioning (20 noncurrent versions
kept), and 7-day soft delete. Only `datcom-core@google.com` and named owners
have object access; project viewers and editors do not. Ask an owner for
`roles/storage.objectAdmin` on the bucket if you need to plan or apply.

### Plan and apply

```bash
cd service_health/terraform
terraform init -backend-config=environments/ci-prod.backend.hcl
terraform plan -var-file=environments/ci-prod.tfvars -out=tfplan
# Review the plan, then:
terraform apply tfplan
```

### Verify after a function change

```bash
gcloud scheduler jobs run daily-metrics-ingestion \
  --location=us-central1 --project=datcom-ci
gcloud logging read \
  'resource.labels.service_name="datacommons-health-ingest-v2"
   AND textPayload:"Streaming"' --project=datcom-ci --freshness=10m
```

A manual run re-ingests "yesterday", so it duplicates that day's rows in
`raw_metrics`. Delete the duplicate batch by its `timestamp` once it leaves the
streaming buffer (about 90 minutes).

### Roll back

Revert the commit and re-apply. A failed function build leaves the previous
revision serving.

### Backfill

`tools/backfill.py` inserts rows for a range of past days and does not check
for existing rows. The range is hard-coded in its `__main__` block
(`backfill(start_days_ago, end_days_ago)`); set it to only the missing days
before running, or you will create duplicates.

```bash
cd service_health
PROJECT_ID=datcom-ci python3 tools/backfill.py
```

## Roadmap

Known gaps and planned work; this list is the "more to come".

* **Scoring model.** Category weights and thresholds are provisional.
  Observability divides 10 checks by 8 (the two pipeline-only checks are extra
  credit) and caps at 100; per-archetype denominators would be more precise. The
  "log health" component is a placeholder constant (1.0); no log signal is
  ingested yet. A future version may use log-based metrics read through the
  existing metrics scope.
* **Coverage.** Services deployed only through Cloud Build need a build tag to
  appear in pipeline scores. The observability survey covers a subset of
  services.
* **Attribution.** Since 2026-03-28 most rows carry `project_id = datcom-ci`
  (the scoping project) rather than the service's own project.
* **Noise.** The Apigee latency metric returns 404 daily and is skipped.
* **Ingestion hygiene.** Make ingestion idempotent per `target_date` so
  retries and manual runs do not duplicate rows; make `backfill.py` take
  arguments. In `ingestion/main.py`, switch `print` to `logging` (configured so
  INFO lines still reach Cloud Logging), replace `datetime.utcnow()`, and add
  type hints.
* **Event scrubbing.** A Pub/Sub single message transform (`smt/`) strips
  build `substitutions` and API keys at ingest. It is applied with `gcloud`
  today; manage it in Terraform after a provider upgrade.
* **Repository follow-ups.** Pinned Python dependencies.
* **On-call signals.** Paging, alert, and bug data are out of scope today.

## History

Moved from `gmechali/terraform_samples` (archived) during the 2026-12 Security
Sprint; see that repository for earlier history. Owner: @gmechali.

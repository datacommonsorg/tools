# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# 1. Central BigQuery Dataset
resource "google_bigquery_dataset" "health_metrics" {
  dataset_id    = "oncall_health"
  friendly_name = "On-call Health Metrics"
  description   = "Central dataset for Data Commons service health and on-call metrics"
  location      = var.region

  # Hardened 2026-12-03: refuse to destroy a non-empty dataset
  delete_contents_on_destroy = false

  # Dataset ACL (authoritative): project owners plus named owners only. Writers
  # are granted per table (see ingest_sa.tf and pubsub_and_logging.tf).
  access {
    role          = "OWNER"
    special_group = "projectOwners"
  }

  dynamic "access" {
    for_each = toset(var.dataset_owner_users)
    content {
      role          = "OWNER"
      user_by_email = access.value
    }
  }
}

# Define the Raw Metrics Table schema
resource "google_bigquery_table" "raw_metrics_table" {
  dataset_id = google_bigquery_dataset.health_metrics.dataset_id
  table_id   = "raw_metrics"

  deletion_protection = true

  schema = <<EOF
[
  {
    "name": "timestamp",
    "type": "TIMESTAMP",
    "mode": "REQUIRED"
  },
  {
    "name": "target_date",
    "type": "STRING",
    "mode": "REQUIRED"
  },
  {
    "name": "project_id",
    "type": "STRING",
    "mode": "NULLABLE"
  },
  {
    "name": "service_name",
    "type": "STRING",
    "mode": "REQUIRED"
  },
  {
    "name": "archetype",
    "type": "STRING",
    "mode": "NULLABLE"
  },
  {
    "name": "availability_ratio",
    "type": "FLOAT",
    "mode": "NULLABLE"
  },
  {
    "name": "total_requests",
    "type": "INTEGER",
    "mode": "NULLABLE"
  },
  {
    "name": "error_5xx_requests",
    "type": "INTEGER",
    "mode": "NULLABLE"
  },
  {
    "name": "error_4xx_requests",
    "type": "INTEGER",
    "mode": "NULLABLE"
  },
  {
    "name": "total_errors",
    "type": "INTEGER",
    "mode": "NULLABLE"
  },
  {
    "name": "latency_p50_ms",
    "type": "FLOAT",
    "mode": "NULLABLE"
  },
  {
    "name": "latency_p95_ms",
    "type": "FLOAT",
    "mode": "NULLABLE"
  }
]
EOF
}

# 4a. Native Raw Tables for Cloud Build & Cloud Deploy
resource "google_bigquery_table" "cloud_build_raw" {
  dataset_id          = google_bigquery_dataset.health_metrics.dataset_id
  table_id            = "cloud_builds_raw"
  project             = var.hub_project_id
  deletion_protection = true

  schema = <<EOF
[
  {"name": "subscription_name", "type": "STRING", "mode": "NULLABLE"},
  {"name": "message_id", "type": "STRING", "mode": "NULLABLE"},
  {"name": "publish_time", "type": "TIMESTAMP", "mode": "NULLABLE"},
  {"name": "data", "type": "STRING", "mode": "NULLABLE"},
  {"name": "attributes", "type": "STRING", "mode": "NULLABLE"}
]
EOF
}

resource "google_bigquery_table" "cloud_deploy_raw" {
  dataset_id          = google_bigquery_dataset.health_metrics.dataset_id
  table_id            = "cloud_deploy_raw"
  project             = var.hub_project_id
  deletion_protection = true

  schema = <<EOF
[
  {"name": "subscription_name", "type": "STRING", "mode": "NULLABLE"},
  {"name": "message_id", "type": "STRING", "mode": "NULLABLE"},
  {"name": "publish_time", "type": "TIMESTAMP", "mode": "NULLABLE"},
  {"name": "data", "type": "STRING", "mode": "NULLABLE"},
  {"name": "attributes", "type": "STRING", "mode": "NULLABLE"}
]
EOF
}

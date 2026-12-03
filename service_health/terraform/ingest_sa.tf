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
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied. See the License for the specific language governing
# permissions and limitations under the License.

# Dedicated least-privilege runtime identity for the ingestion function (Security Sprint 2026-12-03).
# Replaces the Default Compute SA (project Editor).
resource "google_service_account" "ingest_sa" {
  account_id   = "health-ingest-sa"
  display_name = "Oncall health metrics ingest (runtime)"
}

# Read Cloud Monitoring time series in the hub metrics scope (incl. monitored spoke projects).
resource "google_project_iam_member" "ingest_monitoring_viewer" {
  project = var.hub_project_id
  role    = "roles/monitoring.viewer"
  member  = "serviceAccount:${google_service_account.ingest_sa.email}"
}

# Streaming inserts into raw_metrics only (insertAll needs tables.get + tables.updateData; no jobUser needed).
resource "google_bigquery_table_iam_member" "ingest_raw_metrics_writer" {
  project    = var.hub_project_id
  dataset_id = google_bigquery_dataset.health_metrics.dataset_id
  table_id   = google_bigquery_table.raw_metrics_table.table_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.ingest_sa.email}"
}

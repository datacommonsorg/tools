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

# Production values for the hub project datcom-ci. Nothing here is a secret:
# project IDs are public, and the Sheet is access-controlled by its own ACL.
hub_project_id = "datcom-ci"
region         = "us-central1"
spoke_project_ids = [
  "datcom-mixer",
  "datcom-mixer-autopush",
  "datcom-mixer-dev-316822",
  "datcom-mixer-staging",
  "datcom-website-autopush",
  "datcom-website-dev",
  "datcom-website-prod",
  "datcom-website-staging",
]

# Category 3 observability survey (BigQuery external table source).
observability_sheet_url = "https://docs.google.com/spreadsheets/d/1ucJhJbpjbGEW6i_WQF4qYUAudMkNH-Xm2MfuIciWEnc"

# Terraform operators with object access to the function source bucket.
function_code_object_admins = [
  "group:datcom-core@google.com",
  "user:gmechali@google.com",
]

# Named owners on the oncall_health dataset (in addition to project owners).
dataset_owner_users = ["gmechali@google.com"]

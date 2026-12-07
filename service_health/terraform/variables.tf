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

variable "hub_project_id" {
  description = "The central Hub project ID where metrics will be stored"
  type        = string
}

variable "region" {
  description = "GCP region for resources"
  type        = string
  default     = "us-central1"
}

variable "spoke_project_ids" {
  description = "List of Spoke project IDs to collect metrics and logs from"
  type        = list(string)
  default     = []
}

variable "observability_sheet_url" {
  description = "The Google Sheets URL for the Category 3 Observability survey answers"
  type        = string
  default     = ""
}

variable "function_code_object_admins" {
  description = "IAM members granted roles/storage.objectAdmin on the function source bucket (Terraform operators)"
  type        = list(string)
  default     = []
}

variable "dataset_owner_users" {
  description = "Users granted OWNER on the oncall_health dataset in addition to project owners"
  type        = list(string)
  default     = []
}

-- Copyright 2026 Google LLC
--
-- Licensed under the Apache License, Version 2.0 (the "License");
-- you may not use this file except in compliance with the License.
-- You may obtain a copy of the License at
--
--      http://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing, software
-- distributed under the License is distributed on an "AS IS" BASIS,
-- WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
-- See the License for the specific language governing permissions and
-- limitations under the License.

SELECT
  service_name,
  
  -- Extract Feature Flag compliance explicitly (Maps "TRUE" string to 100.0)
  IF(TRIM(LOWER(CAST(has_feature_flags AS STRING))) IN ('true', 'yes', 'y', '1', 't'), 100.0, 0.0) AS feature_flag_score,
  
  -- Calculate boolean TRUE string representations into ints (1 or 0)
  -- Sums the 'true' answers over 10 checks and divides by 8.0, yielding a
  -- 0.0 - 100.0 score. Eight checks apply to every service; has_staleness_alert
  -- and has_silent_failure_monitor apply only to async/pipeline services and
  -- act as extra credit, so serving services can still reach 100. Capped at
  -- 100.0 so pipelines that pass all 10 checks do not exceed it.
  LEAST(100.0, (
    IF(LOWER(CAST(has_staging AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_sanity_tests AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_test_coverage AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_routing_rule AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_runbook AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_error_signal AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_blackbox_prober AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_latency_threshold AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_staleness_alert AS STRING)) = 'true', 1, 0) +
    IF(LOWER(CAST(has_silent_failure_monitor AS STRING)) = 'true', 1, 0)
  ) / 8.0 * 100.0) AS observability_score
FROM `${hub_project_id}.${dataset_id}.${table_id}`

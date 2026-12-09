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

-- One row per service: service_performance_scores has one row per
-- (target_date, service), which would otherwise multiply deployment counts.
WITH services AS (
  SELECT DISTINCT service_name, archetype
  FROM `${hub_project_id}.${dataset_id}.service_performance_scores`
),

base_metrics AS (
  SELECT
    r.service_name,
    r.archetype,

    -- Rollback rollouts are tracked separately and never count as deployments.
    MAX(IF(d.status IN ('SUCCESS', 'SUCCEEDED') AND NOT d.is_rollback, d.publish_time, NULL)) AS last_successful_deployment,
    COUNTIF(NOT d.is_rollback) AS total_deployments_in_window,

    -- Days since deploy defaults to 999 if never
    IFNULL(DATE_DIFF(CURRENT_DATE(), DATE(MAX(IF(d.status IN ('SUCCESS', 'SUCCEEDED') AND NOT d.is_rollback, d.publish_time, NULL))), DAY), 999) AS days_since_last_deploy,

    -- Unique successful deployment months
    COUNT(DISTINCT IF(d.status IN ('SUCCESS', 'SUCCEEDED') AND NOT d.is_rollback, EXTRACT(MONTH FROM d.publish_time), NULL)) AS months_deployed_in_window,

    -- Delivery Success Logic defaults to 0.0 if never deployed
    IFNULL((COUNTIF(d.status IN ('SUCCESS', 'SUCCEEDED') AND NOT d.is_rollback) / NULLIF(COUNTIF(NOT d.is_rollback), 0)) * 100.0, 0.0) AS raw_delivery_success,

    -- Rollbacks within the 30-day penalty window, counted once per release so a
    -- multi-region rollout (e.g. website-prod-central + -west) counts once.
    COUNT(DISTINCT IF(d.is_rollback AND DATE_DIFF(CURRENT_DATE(), DATE(d.publish_time), DAY) <= 30, d.release_id, NULL)) AS total_rollbacks_30d,

    -- Cold Start Fix: The denominator scales linearly from 1 (March 2026) up to 6 months max
    GREATEST(1, LEAST(6, DATE_DIFF(CURRENT_DATE(), DATE '2026-03-01', MONTH) + 1)) AS valid_months_denominator

  FROM services r
  LEFT JOIN `${hub_project_id}.${dataset_id}.deployment_events_raw` d
    ON r.service_name = d.service_name
    AND DATE(d.publish_time) >= DATE_SUB(CURRENT_DATE(), INTERVAL 6 MONTH)
  GROUP BY
    r.service_name,
    r.archetype
),

scored AS (
  SELECT
    *,
    -- Rollback Score (0 rollbacks = 100%, 1 = 50%, 2+ = 0%); services with no
    -- deployments in the window score 0 rather than getting free credit.
    IF(total_deployments_in_window = 0, 0.0,
       IF(total_rollbacks_30d = 0, 100.0, IF(total_rollbacks_30d = 1, 50.0, 0.0))) AS rollback_score,

    -- Deployment Cadence Score (> 30 days since last deploy => 0), capped at 100
    -- because a 6-month lookback can span 7 calendar months.
    IF(days_since_last_deploy > 30, 0.0,
       LEAST(100.0, (months_deployed_in_window / valid_months_denominator) * 100.0)) AS cadence_score
  FROM base_metrics
)

SELECT
  service_name,
  last_successful_deployment,
  total_deployments_in_window,
  days_since_last_deploy,
  months_deployed_in_window,

  -- Calculated Delivery Success Score (Pre-Rollback avg)
  raw_delivery_success,
  total_rollbacks_30d,
  rollback_score,

  -- Final Delivery Success Score as the average of Raw Success and Rollback Score
  ((raw_delivery_success + rollback_score) / 2.0) AS delivery_success_score,
  cadence_score,

  -- Component Parts (Placeholders default to 0% to highlight missing integrations)
  0.0 AS code_lead_time_score,
  0.0 AS feature_flag_score,

  -- Sync / API: 30% Success, 30% Cadence, 30% Lead Time, 10% Feature Flag
  -- Async: 30% Success, 40% Cadence, 30% Lead Time
  IF(
    REGEXP_CONTAINS(archetype, r"(?i)async|pipeline|cron|ingest"),
    (((raw_delivery_success + rollback_score) / 2.0) * 0.3) + (cadence_score * 0.4) + (0.0 * 0.3),
    (((raw_delivery_success + rollback_score) / 2.0) * 0.3) + (cadence_score * 0.3) + (0.0 * 0.3) + (0.0 * 0.1)
  ) AS pipeline_score

FROM scored

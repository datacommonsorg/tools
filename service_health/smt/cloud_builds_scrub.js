// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Pub/Sub single message transform attached to cloud-builds-bq-sub.
//
// Cloud Build publishes the full Build resource, including trigger
// `substitutions`, which can carry plaintext secrets. This empties
// `substitutions` and masks Google API keys before the message is written to
// oncall_health.cloud_builds_raw. Text replacement (not JSON re-serialization)
// keeps every other byte unchanged. It never drops a message.
//
// Applied out of band until the Google provider is upgraded to a version that
// supports message_transforms:
//   gcloud pubsub subscriptions update cloud-builds-bq-sub --project datcom-ci \
//     --message-transforms-file=smt/cloud_builds_scrub.yaml
function scrub(message, metadata) {
  message.data = message.data
    .replace(/"substitutions"\s*:\s*\{\s*(?:"(?:[^"\\]|\\.)*"\s*:\s*"(?:[^"\\]|\\.)*"(?:\s*,\s*"(?:[^"\\]|\\.)*"\s*:\s*"(?:[^"\\]|\\.)*")*)?\s*\}/g, '"substitutions":{}')
    .replace(/AIza[0-9A-Za-z_\-]{35}/g, 'REDACTED_API_KEY');
  return message;
}

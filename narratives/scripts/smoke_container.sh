#!/usr/bin/env bash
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
#
# Pre-deploy local/CI container smoke test for the Narratives runtime image
# under GKE's containerSecurityContext constraints (defined in
# datacommons-website). For post-deploy live-URL checks, see deploy/smoke.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
readonly SCRIPT_DIR
readonly PROBE_SCRIPT="${SCRIPT_DIR}/smoke_probe.py"

readonly EXPECTED_ARCH="amd64"
readonly EXPECTED_UID_GID="10001:10001"
readonly READY_TIMEOUT_SECS=30
readonly PROBE_TIMEOUT_SECS=2
readonly POLL_INTERVAL_SECS=1
readonly STOP_TIMEOUT_SECS=15
readonly GKE_INGRESS_PORT=8080
readonly SIDECAR_FALLBACK_PORT=5002

readonly BASE_SECURITY_FLAGS=(
  --read-only
  --tmpfs /tmp:size=64m
  --cap-drop=ALL
  --security-opt=no-new-privileges
)
readonly GKE_SECURITY_FLAGS=(
  --user "${EXPECTED_UID_GID}"
  "${BASE_SECURITY_FLAGS[@]}"
)

CONTAINER_ID=""

usage() {
  cat <<'USAGE'
Pre-deploy in-container smoke test for the Narratives runtime image.

Usage: bash scripts/smoke_container.sh [--help] <image>

Arguments:
  <image>   Built Docker image tag or ID to verify.

Options:
  -h, --help  Show this help and exit.
USAGE
}

# Remove any running test container on script exit or interruption.
# Globals:
#   CONTAINER_ID
cleanup() {
  if [[ -n "${CONTAINER_ID}" ]]; then
    docker rm -f "${CONTAINER_ID}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# Print failure diagnostics and container logs, then exit 1.
# Globals:
#   CONTAINER_ID
# Arguments:
#   $1: scenario label
#   $2: expected listening port
#   $3: failure reason
fail_container() {
  local scenario="$1"
  local port="$2"
  local reason="$3"
  echo "FATAL: [${scenario}] port ${port}: ${reason}" >&2
  docker logs "${CONTAINER_ID}" >&2 || true
  exit 1
}

# Confirm the image targets linux/amd64 (Cloud Run rejects arm64 silently).
# Arguments:
#   $1: image tag or ID
check_architecture() {
  local image="$1"
  local arch
  arch="$(docker inspect --format '{{.Architecture}}' "${image}")"
  if [[ "${arch}" != "${EXPECTED_ARCH}" ]]; then
    echo "FATAL: expected ${EXPECTED_ARCH} image, got ${arch}" >&2
    exit 1
  fi
  echo "OK: image architecture is ${arch}"
}

# Verify default USER, build-artifact hygiene, native deps, prompt contracts,
# defaults/ loading, tzdata, and CA roots without overriding `--user`.
# Globals:
#   BASE_SECURITY_FLAGS, PROBE_SCRIPT
# Arguments:
#   $1: image tag or ID
check_image_contents() {
  local image="$1"
  if ! docker run --rm -i "${BASE_SECURITY_FLAGS[@]}" -e HOME=/tmp "${image}" \
    python - image < "${PROBE_SCRIPT}"; then
    echo "FATAL: image contents check failed for ${image}" >&2
    exit 1
  fi
  echo "OK: default user, artifact hygiene, imports, contracts, defaults, tzdata, and CA roots verified"
}

# Boot the image, verify /healthz, PID 1 uvicorn, GET / runtime-config stamping,
# and clean SIGTERM shutdown (exit code 0).
# Globals:
#   CONTAINER_ID, GKE_SECURITY_FLAGS, PROBE_SCRIPT, READY_TIMEOUT_SECS,
#   PROBE_TIMEOUT_SECS, POLL_INTERVAL_SECS, STOP_TIMEOUT_SECS
# Arguments:
#   $1: scenario label
#   $2: expected listening port
#   $3: image tag or ID
#   $4...: extra `docker run` flags (e.g. `-e PORT=8080`)
verify_boot() {
  local scenario="$1"
  local port="$2"
  local image="$3"
  shift 3

  CONTAINER_ID="$(docker run -d "${GKE_SECURITY_FLAGS[@]}" "$@" "${image}")"

  local running
  running="$(docker inspect --format '{{.State.Running}}' "${CONTAINER_ID}")"
  if [[ "${running}" != "true" ]]; then
    fail_container "${scenario}" "${port}" "container exited immediately on startup"
  fi

  if ! docker exec -i "${CONTAINER_ID}" python - server "${port}" \
    --ready-timeout="${READY_TIMEOUT_SECS}" \
    --probe-timeout="${PROBE_TIMEOUT_SECS}" \
    --poll-interval="${POLL_INTERVAL_SECS}" < "${PROBE_SCRIPT}"; then
    fail_container "${scenario}" "${port}" "server probe failed"
  fi

  docker stop --time="${STOP_TIMEOUT_SECS}" "${CONTAINER_ID}" >/dev/null
  local exit_code
  exit_code="$(docker inspect --format '{{.State.ExitCode}}' "${CONTAINER_ID}")"
  if [[ "${exit_code}" != "0" ]]; then
    fail_container "${scenario}" "${port}" "expected exit code 0 on SIGTERM, got ${exit_code}"
  fi

  docker rm -f "${CONTAINER_ID}" >/dev/null
  CONTAINER_ID=""
  echo "OK: [${scenario}] port ${port} healthy, PID 1 uvicorn, GET / stamped, SIGTERM exit 0"
}

main() {
  local -a positional=()
  local parse_options=true
  local arg
  for arg in "$@"; do
    if [[ "${parse_options}" == "true" ]]; then
      case "${arg}" in
        -h|--help)
          usage
          exit 0
          ;;
        --)
          parse_options=false
          continue
          ;;
        -*)
          echo "Error: unknown option '${arg}'" >&2
          usage >&2
          exit 2
          ;;
      esac
    fi
    positional+=("${arg}")
  done

  if [[ "${#positional[@]}" -ne 1 || -z "${positional[0]}" ]]; then
    echo "Error: expected exactly one <image> argument" >&2
    usage >&2
    exit 2
  fi

  if [[ ! -r "${PROBE_SCRIPT}" ]]; then
    echo "FATAL: missing probe script at ${PROBE_SCRIPT}" >&2
    exit 1
  fi

  local image="${positional[0]}"
  check_architecture "${image}"
  check_image_contents "${image}"
  # GKE ingress shape (PORT set, HOME=/tmp).
  verify_boot "gke-ingress" "${GKE_INGRESS_PORT}" "${image}" \
    -e HOME=/tmp -e "PORT=${GKE_INGRESS_PORT}"
  # Sidecar / Cloud Run fallback shape (PORT empty -> AGENT_PORT, default HOME).
  verify_boot "sidecar-fallback" "${SIDECAR_FALLBACK_PORT}" "${image}" \
    -e PORT= -e "AGENT_PORT=${SIDECAR_FALLBACK_PORT}"
  echo "SMOKE: PASS"
}

main "$@"

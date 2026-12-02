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
# In-container smoke test for the Narratives runtime image under GKE's
# containerSecurityContext constraints (UID 10001, read-only rootfs, dropped
# capabilities, /tmp tmpfs).
#
# Usage:
#   bash scripts/smoke_container.sh <image>

set -euo pipefail

if [[ $# -ne 1 || -z "$1" ]]; then
  echo "Usage: $0 <image>" >&2
  exit 2
fi

readonly IMG="$1"

ARCH="$(docker inspect --format '{{.Architecture}}' "$IMG")"
if [[ "$ARCH" != "amd64" ]]; then
  echo "FATAL: expected amd64 image, got $ARCH" >&2
  exit 1
fi

readonly SEC_FLAGS=(
  --user 10001:10001
  --read-only
  --tmpfs /tmp:size=64m
  --cap-drop=ALL
  --security-opt=no-new-privileges
)

# Verify build-only artifacts are absent and the app, packaged prompt
# contracts, tzdata, and TLS CA roots load cleanly on Alpine/musl.
docker run --rm "${SEC_FLAGS[@]}" -e HOME=/tmp "$IMG" python -c '
import shutil
import ssl
import typing
import zoneinfo
from pathlib import Path

from narratives_agent.server.app import app
from narratives_agent.workflows.prompt_contracts import (
    ContractAddendumName,
    ContractName,
    load_prompt_contract,
)

assert shutil.which("uv") is None, "uv should not ship in runtime image"
for path in ("/app/src", "/app/pyproject.toml", "/app/uv.lock"):
    assert not Path(path).exists(), f"unexpected build file: {path}"
contract_names = (
    *typing.get_args(ContractName.__value__),
    *typing.get_args(ContractAddendumName.__value__),
)
assert contract_names, "no prompt contracts discovered"
for name in contract_names:
    assert load_prompt_contract(name), f"empty contract: {name}"
assert zoneinfo.ZoneInfo("America/Los_Angeles")
assert ssl.create_default_context().cert_store_stats()["x509_ca"] > 0
assert app is not None
'

CID=""
cleanup() {
  if [[ -n "$CID" ]]; then
    docker rm -f "$CID" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# Boot the server, confirm uvicorn is PID 1, /healthz returns 200, and GET /
# serves the stamped SPA shell, then verify SIGTERM exits cleanly with code 0.
smoke_boot() {
  local port="$1"
  shift
  CID="$(docker run -d "${SEC_FLAGS[@]}" "$@" "$IMG")"

  local ready=0
  local i
  for ((i = 0; i < 30; i++)); do
    if docker exec "$CID" python -c '
import sys
import urllib.request
from pathlib import Path

port = sys.argv[1]
cmdline = Path("/proc/1/cmdline").read_bytes().replace(b"\x00", b" ").decode()
assert cmdline.startswith("/app/.venv/bin/python") and "uvicorn" in cmdline, cmdline
with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
    assert r.status == 200, r.status
' "$port" 2>/dev/null; then
      ready=1
      break
    fi
    sleep 1
  done

  if [[ "$ready" -ne 1 ]]; then
    echo "FATAL: container failed /healthz on port $port" >&2
    docker logs "$CID" >&2 || true
    exit 1
  fi

  if ! docker exec "$CID" python -c '
import sys
import urllib.request

port = sys.argv[1]
with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as r:
    assert r.status == 200, r.status
    body = r.read()
assert b"<script id=\"runtime-config\" type=\"application/json\">{" in body, (
    "missing stamped runtime-config script in GET / response"
)
' "$port"; then
    echo "FATAL: container failed GET / check on port $port" >&2
    docker logs "$CID" >&2 || true
    exit 1
  fi

  docker stop --time=15 "$CID" >/dev/null
  local exit_code
  exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$CID")"
  if [[ "$exit_code" != "0" ]]; then
    echo "FATAL: expected exit code 0 on SIGTERM, got $exit_code" >&2
    docker logs "$CID" >&2 || true
    exit 1
  fi

  docker rm -f "$CID" >/dev/null
  CID=""
}

# GKE ingress shape (PORT set, HOME=/tmp).
smoke_boot 8080 -e HOME=/tmp -e PORT=8080
# Sidecar / Cloud Run fallback shape (PORT empty -> AGENT_PORT, default HOME).
smoke_boot 5002 -e PORT= -e AGENT_PORT=5002

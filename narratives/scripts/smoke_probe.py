#!/usr/bin/env python3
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
"""In-container verification probes run by `scripts/smoke_container.sh`.

Streamed into the runtime container over stdin (`python - <subcommand> ...`) so
the checks stay out of the Docker build context (excluded via `.dockerignore`)
while still being formatted, linted, and type-checked by `ruff` and `mypy`.
"""

import argparse
import importlib
import json
import os
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.request
import zoneinfo
from collections.abc import Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Never, get_args

_EXPECTED_UID = 10001
_EXPECTED_GID = 10001
_FORBIDDEN_BUILD_PATHS = ("/app/src", "/app/pyproject.toml", "/app/uv.lock")
_TIMEZONE_PROBE = "America/Los_Angeles"
# `uvicorn[standard]` is a direct dependency, but its `auto` loop/HTTP modes
# silently swallow ImportError and fall back to asyncio/h11 on broken wheels.
_UVICORN_NATIVE_EXTRAS = ("uvloop", "httptools")
_RUNTIME_CONFIG_ID = "runtime-config"
_RUNTIME_CONFIG_MIME = "application/json"
_RUNTIME_CONFIG_REQUIRED_KEY = "enable_chat"


class _RuntimeConfigParser(HTMLParser):
    """Extracts the text body of `<script id="runtime-config">` elements."""

    def __init__(self) -> None:
        super().__init__()
        self._in_slot = False
        self._chunks: list[str] = []
        self.found = False

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag != "script" or self.found:
            return
        attr_map = dict(attrs)
        if (
            attr_map.get("id") == _RUNTIME_CONFIG_ID
            and attr_map.get("type") == _RUNTIME_CONFIG_MIME
        ):
            self._in_slot = True
            self.found = True

    def handle_data(self, data: str) -> None:
        if self._in_slot:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_slot:
            self._in_slot = False

    def payload_text(self) -> str:
        """Returns the concatenated text inside the matched script element."""
        return "".join(self._chunks).strip()


def _fail(message: str) -> Never:
    """Writes an error message to stderr and exits with code 1."""
    print(f"FATAL: {message}", file=sys.stderr)
    raise SystemExit(1)


def _check_image() -> None:
    """Verifies image hygiene, default USER, native deps, and defaults/."""
    actual_id = (os.getuid(), os.getgid())
    expected_id = (_EXPECTED_UID, _EXPECTED_GID)
    if actual_id != expected_id:
        _fail(f"expected default UID:GID {expected_id}, got {actual_id}")

    if shutil.which("uv") is not None:
        _fail("uv should not ship in runtime image")
    for raw_path in _FORBIDDEN_BUILD_PATHS:
        if Path(raw_path).exists():
            _fail(f"unexpected build file in runtime image: {raw_path}")

    # `importlib.import_module` verifies native wheels without requiring stubs.
    for module_name in _UVICORN_NATIVE_EXTRAS:
        importlib.import_module(module_name)

    from narratives_agent.config import load_config
    from narratives_agent.config_model import PROMPT_SLOTS
    from narratives_agent.server.app import app
    from narratives_agent.workflows.prompt_contracts import (
        ContractAddendumName,
        ContractName,
        load_decision_questions,
        load_prompt_contract,
    )

    if app is None:
        _fail("narratives_agent.server.app resolved to None")

    # Confirms `--no-editable` wheel packaging includes `contracts/*.md` and
    # `contracts/classify_decisions.json` now that `/app/src` is absent. Both
    # names are PEP 695 `type` aliases.
    contract_names: tuple[ContractName | ContractAddendumName, ...] = (
        *get_args(ContractName.__value__),
        *get_args(ContractAddendumName.__value__),
    )
    if not contract_names:
        _fail("no prompt contracts discovered from type aliases")
    for name in contract_names:
        if not load_prompt_contract(name):
            _fail(f"empty packaged prompt contract: {name}")
    if not load_decision_questions():
        _fail("empty packaged decision contract: classify_decisions.json")

    # Explicitly loads `defaults/` because `GET /` falls back silently to
    # identical `ChatConfig()` defaults when `defaults/` is missing.
    config = load_config()
    if config is None:
        _fail("defaults/agent-config.json failed to load (check AGENT_ROOT)")
    for slot in PROMPT_SLOTS:
        if not getattr(config.prompts, slot):
            _fail(f"empty default prompt slot: {slot}")

    # Raises ZoneInfoNotFoundError if Alpine `tzdata` is missing.
    zoneinfo.ZoneInfo(_TIMEZONE_PROBE)

    ca_count = ssl.create_default_context().cert_store_stats()["x509_ca"]
    if ca_count <= 0:
        _fail("no x509 CA certificates loaded")


def _wait_for_healthz(
    port: int,
    ready_timeout: float,
    probe_timeout: float,
    poll_interval: float,
) -> None:
    """Polls `/healthz` until HTTP 200 or `ready_timeout` elapses."""
    url = f"http://127.0.0.1:{port}/healthz"
    deadline = time.monotonic() + ready_timeout
    last_error = "no probe attempts completed"

    while True:
        try:
            with urllib.request.urlopen(url, timeout=probe_timeout) as response:
                if response.status == 200:
                    return
                last_error = f"HTTP {response.status}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(exc)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _fail(
                f"timed out waiting for {url} after {ready_timeout:.0f}s "
                f"(last error: {last_error})"
            )
        time.sleep(min(poll_interval, remaining))


def _check_pid_one() -> None:
    """Confirms BusyBox `sh` `exec`'d the virtualenv `uvicorn` as PID 1."""
    raw = Path("/proc/1/cmdline").read_bytes().rstrip(b"\x00")
    argv = [
        part.decode(errors="replace") for part in raw.split(b"\x00") if part
    ]
    venv_bin = Path(sys.executable).parent
    if (
        len(argv) < 2
        or Path(argv[0]).parent != venv_bin
        or Path(argv[1]).name != "uvicorn"
    ):
        _fail(f"expected virtualenv uvicorn as PID 1, got {argv!r}")


def _check_root_shell(port: int, probe_timeout: float) -> None:
    """Confirms `GET /` serves the UI shell with valid stamped runtime JSON."""
    url = f"http://127.0.0.1:{port}/"
    try:
        with urllib.request.urlopen(url, timeout=probe_timeout) as response:
            if response.status != 200:
                _fail(f"GET {url} returned HTTP {response.status}")
            html = response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _fail(f"GET {url} failed: {exc}")

    parser = _RuntimeConfigParser()
    parser.feed(html)
    parser.close()
    if not parser.found:
        _fail(
            f"missing <script id={_RUNTIME_CONFIG_ID!r} "
            f"type={_RUNTIME_CONFIG_MIME!r}> in GET / response"
        )

    raw_json = parser.payload_text()
    try:
        payload: object = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        _fail(f"invalid runtime-config JSON in GET / response: {exc}")

    if (
        not isinstance(payload, dict)
        or _RUNTIME_CONFIG_REQUIRED_KEY not in payload
    ):
        _fail(
            f"runtime-config JSON missing {_RUNTIME_CONFIG_REQUIRED_KEY!r}: "
            f"{payload!r}"
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="In-container smoke probes for the Narratives runtime."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "image",
        help="Verify UID/GID, image hygiene, native deps, contracts, defaults.",
    )
    server_parser = subparsers.add_parser(
        "server",
        help="Wait for /healthz, assert PID 1 uvicorn, and check GET /.",
    )
    server_parser.add_argument("port", type=int)
    server_parser.add_argument("--ready-timeout", type=float, default=30.0)
    server_parser.add_argument("--probe-timeout", type=float, default=2.0)
    server_parser.add_argument("--poll-interval", type=float, default=1.0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the image and server smoke probes."""
    args = _build_parser().parse_args(argv)
    if args.command == "image":
        _check_image()
        return 0
    _wait_for_healthz(
        port=args.port,
        ready_timeout=args.ready_timeout,
        probe_timeout=args.probe_timeout,
        poll_interval=args.poll_interval,
    )
    _check_pid_one()
    _check_root_shell(port=args.port, probe_timeout=args.probe_timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

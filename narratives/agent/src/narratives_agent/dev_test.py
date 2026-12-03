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
"""Tests for local development environment and config staging in `dev`."""

import json
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from narratives_agent import dev
from narratives_agent.settings import LOG_FORMAT_ENV


@pytest.fixture(autouse=True)
def _isolate_environ() -> Iterator[None]:
    """Isolates os.environ before and after each test."""
    saved = os.environ.copy()
    for key in (
        "GEMINI_API_KEY",
        "MCP_SERVER_URL",
        "DC_API_KEY",
        "AGENT_URL",
        "CUSTOM_QUOTED",
        LOG_FORMAT_ENV,
    ):
        os.environ.pop(key, None)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _write_baseline_checkout(root: Path, base_config: dict[str, Any]) -> None:
    """Creates a minimal `defaults/agent-config.json` in `root`."""
    defaults_dir = root / "defaults"
    defaults_dir.mkdir(parents=True, exist_ok=True)
    (defaults_dir / "agent-config.json").write_text(
        json.dumps(base_config), encoding="utf-8"
    )


def test_creates_env_local_from_example_when_missing(tmp_path: Path) -> None:
    # Test: Automatic creation of .env.local from .env.local.example.
    # Situation: .env.local does not exist, .env.local.example exists with
    #   MCP_SERVER_URL and GEMINI_API_KEY, and stage_local_environment runs.
    # Expectation: .env.local is copied from .env.local.example, its variables
    #   are loaded into os.environ, and agent/config.json gets GEMINI_API_KEY.
    _write_baseline_checkout(
        tmp_path, {"thinking": {"discovery_level": "medium"}}
    )
    (tmp_path / ".env.local.example").write_text(
        "MCP_SERVER_URL=https://api.datacommons.org/mcp/v1\n"
        "GEMINI_API_KEY=example-gemini-key\n",
        encoding="utf-8",
    )

    config_path = dev.stage_local_environment(tmp_path)

    assert (tmp_path / ".env.local").is_file()
    assert (
        os.environ.get("MCP_SERVER_URL") == "https://api.datacommons.org/mcp/v1"
    )
    staged = json.loads(config_path.read_text(encoding="utf-8"))
    assert staged["gemini"]["api_key"] == "example-gemini-key"


def test_touches_empty_env_local_when_example_missing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Test: Fallback creation of an empty .env.local when .env.local.example is
    #   absent.
    # Situation: Neither .env.local nor .env.local.example exists in root dir.
    # Expectation: An empty .env.local file is created, a warning is logged for
    #   the missing GEMINI_API_KEY, and config staging succeeds with the
    #   placeholder key.
    _write_baseline_checkout(
        tmp_path, {"thinking": {"discovery_level": "medium"}}
    )

    config_path = dev.stage_local_environment(tmp_path)

    assert (tmp_path / ".env.local").read_text(encoding="utf-8") == ""
    staged = json.loads(config_path.read_text(encoding="utf-8"))
    assert staged["gemini"]["api_key"] == "REPLACE_ME_WITH_GEMINI_API_KEY"
    assert "GEMINI_API_KEY is not set" in caplog.text


def test_parses_env_local_quotes_and_inline_comments(tmp_path: Path) -> None:
    # Test: Parsing of .env.local with quotes, escaped quotes, and inline
    #   comments.
    # Situation: .env.local contains double-quoted values with escaped quotes
    #   and trailing inline comments, single-quoted values, and unquoted values
    #   with inline comments.
    # Expectation: Keys and values are cleanly extracted with escaped quotes
    #   unescaped and without leaking surrounding quotes or inline comments.
    _write_baseline_checkout(tmp_path, {})
    (tmp_path / ".env.local").write_text(
        "# Comment line\n"
        'GEMINI_API_KEY="quoted-gemini-key" # inline comment\n'
        "MCP_SERVER_URL='https://api.datacommons.org/mcp/v1' # single-quoted\n"
        "DC_API_KEY=unquoted-dc-key # trailing note\n"
        r'CUSTOM_QUOTED="value\"with\"escaped" # comment after escaped quotes'
        "\n",
        encoding="utf-8",
    )

    config_path = dev.stage_local_environment(tmp_path)

    assert (
        os.environ.get("MCP_SERVER_URL") == "https://api.datacommons.org/mcp/v1"
    )
    assert os.environ.get("DC_API_KEY") == "unquoted-dc-key"
    assert os.environ.get("CUSTOM_QUOTED") == 'value"with"escaped'
    staged = json.loads(config_path.read_text(encoding="utf-8"))
    assert staged["gemini"]["api_key"] == "quoted-gemini-key"


def test_shell_environment_overrides_env_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test: Precedence of non-empty shell environment variables over .env.local.
    # Situation: GEMINI_API_KEY and MCP_SERVER_URL are set in os.environ, while
    #   DC_API_KEY is set to an empty string "", and .env.local defines all 3.
    # Expectation: Non-empty shell variables win over .env.local, while an empty
    #   shell variable is treated as unset and populated from .env.local.
    monkeypatch.setenv("GEMINI_API_KEY", "shell-gemini-key")
    monkeypatch.setenv("MCP_SERVER_URL", "https://custom.example.org/mcp")
    monkeypatch.setenv("DC_API_KEY", "   ")
    _write_baseline_checkout(tmp_path, {})
    (tmp_path / ".env.local").write_text(
        "GEMINI_API_KEY=dotenv-gemini-key\n"
        "MCP_SERVER_URL=https://api.datacommons.org/mcp/v1\n"
        "DC_API_KEY=dotenv-dc-key\n",
        encoding="utf-8",
    )

    config_path = dev.stage_local_environment(tmp_path)

    assert os.environ.get("MCP_SERVER_URL") == "https://custom.example.org/mcp"
    assert os.environ.get("DC_API_KEY") == "dotenv-dc-key"
    staged = json.loads(config_path.read_text(encoding="utf-8"))
    assert staged["gemini"]["api_key"] == "shell-gemini-key"


def test_merges_nested_config_overrides_without_losing_sibling_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test: Recursive merging of config/agent-config.json over defaults/.
    # Situation: defaults/agent-config.json defines multiple keys under
    #   `template_vars` and `thinking`, and config/agent-config.json overrides
    #   only `template_vars.name` and `gemini: null`.
    # Expectation: `template_vars.region` and `thinking.discovery_level` from
    #   defaults are preserved alongside the overridden `template_vars.name`,
    #   and `gemini: null` is safely normalized to a dict carrying `api_key`.
    monkeypatch.setenv("GEMINI_API_KEY", "merged-key")
    _write_baseline_checkout(
        tmp_path,
        {
            "thinking": {
                "discovery_level": "medium",
                "synthesis_level": "medium",
            },
            "template_vars": {
                "name": "Example Data Commons",
                "region": "the world",
            },
        },
    )
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "agent-config.json").write_text(
        json.dumps(
            {
                "template_vars": {"name": "Acme Data Commons"},
                "gemini": None,
            }
        ),
        encoding="utf-8",
    )

    config_path = dev.stage_local_environment(tmp_path)

    staged = json.loads(config_path.read_text(encoding="utf-8"))
    assert staged["template_vars"] == {
        "name": "Acme Data Commons",
        "region": "the world",
    }
    assert staged["thinking"] == {
        "discovery_level": "medium",
        "synthesis_level": "medium",
    }
    assert staged["gemini"] == {"api_key": "merged-key"}


def test_inlines_prompt_slots_and_preserves_inline_overrides(
    tmp_path: Path,
) -> None:
    # Test: Prompt markdown inlining, HTML comment stripping, and precedence.
    # Situation: defaults/prompts/ provides discovery.md (with HTML comments),
    #   synthesis.md, and an unrelated README.md; config/prompts/ overrides
    #   synthesis.md and has a comment-only follow_up.md;
    #   config/agent-config.json defines an inline `prompts.discovery` override.
    # Expectation: HTML comments are stripped, non-slot files (README.md) and
    #   comment-only files are omitted, config/prompts/ overrides
    #   defaults/prompts/, and inline `prompts` in agent-config.json win over
    #   markdown files.
    _write_baseline_checkout(tmp_path, {})
    defaults_prompts = tmp_path / "defaults" / "prompts"
    defaults_prompts.mkdir()
    (defaults_prompts / "discovery.md").write_text(
        "<!-- header comment -->\nDefault discovery prompt", encoding="utf-8"
    )
    (defaults_prompts / "synthesis.md").write_text(
        "Default synthesis prompt", encoding="utf-8"
    )
    (defaults_prompts / "README.md").write_text(
        "Unrelated documentation", encoding="utf-8"
    )

    config_prompts = tmp_path / "config" / "prompts"
    config_prompts.mkdir(parents=True)
    (config_prompts / "synthesis.md").write_text(
        "Overridden synthesis <!-- note --> prompt", encoding="utf-8"
    )
    (config_prompts / "follow_up.md").write_text(
        "<!-- comment only -->", encoding="utf-8"
    )

    (tmp_path / "config" / "agent-config.json").write_text(
        json.dumps({"prompts": {"discovery": "Inline discovery override"}}),
        encoding="utf-8",
    )

    config_path = dev.stage_local_environment(tmp_path)

    staged = json.loads(config_path.read_text(encoding="utf-8"))
    assert staged["prompts"] == {
        "discovery": "Inline discovery override",
        "synthesis": "Overridden synthesis  prompt",
    }


def test_preserves_existing_config_api_key_when_env_unset(
    tmp_path: Path,
) -> None:
    # Test: Fallback to existing Gemini API key in agent/config.json.
    # Situation: Neither os.environ nor .env.local provides GEMINI_API_KEY, but
    #   agent/config.json already contains a valid non-placeholder key.
    # Expectation: The existing key in agent/config.json is preserved.
    _write_baseline_checkout(tmp_path, {})
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps({"gemini": {"api_key": "existing-staged-key"}}),
        encoding="utf-8",
    )

    config_path = dev.stage_local_environment(tmp_path)

    staged = json.loads(config_path.read_text(encoding="utf-8"))
    assert staged["gemini"]["api_key"] == "existing-staged-key"


def test_exits_on_missing_or_malformed_config(tmp_path: Path) -> None:
    # Test: Fail-fast behavior when baseline or override config is invalid.
    # Situation: First defaults/agent-config.json is missing; next
    #   config/agent-config.json contains invalid JSON.
    # Expectation: Both cases raise SystemExit with a clear FATAL message.
    with pytest.raises(SystemExit, match="Missing baseline config"):
        dev.stage_local_environment(tmp_path)

    _write_baseline_checkout(tmp_path, {})
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "agent-config.json").write_text("{broken", encoding="utf-8")

    with pytest.raises(SystemExit, match="Failed to load"):
        dev.stage_local_environment(tmp_path)


@pytest.fixture
def served_environments(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Replaces Uvicorn, for a test that calls `dev.main`.

    Returns:
        A list that receives the `LOG_FORMAT` of the environment each time
        `uvicorn.run` is called, which is the value that the server process
        inherits.
    """
    served: list[str | None] = []

    def record_log_format(app: str, **options: object) -> None:
        served.append(os.environ.get(LOG_FORMAT_ENV))

    monkeypatch.setattr(uvicorn, "run", record_log_format)
    return served


@pytest.fixture
def logged_staging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces the staging with a step that logs one `INFO` message."""

    def stage_and_log() -> None:
        logging.getLogger(dev.__name__).info("Staged local config")

    monkeypatch.setattr(dev, "stage_local_environment", stage_and_log)


@pytest.mark.usefixtures("restore_logging_state", "logged_staging")
@pytest.mark.parametrize(
    ("exported", "expected"),
    [
        pytest.param(None, "text", id="unset"),
        pytest.param("  ", "text", id="blank"),
        pytest.param("json", "json", id="json"),
        pytest.param("text", "text", id="text"),
    ],
)
def test_main_selects_text_logs_unless_log_format_is_set(
    exported: str | None,
    expected: str,
    served_environments: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: The `LOG_FORMAT` that `main` gives the server process.
    # Situation: `LOG_FORMAT` is unset, blank, or already set to a format
    #   when `main` runs. The staging and `uvicorn.run` are replaced.
    # Expectation: Uvicorn starts once. Its environment has `LOG_FORMAT`
    #   "text" when the variable was unset or blank, and the exported value
    #   otherwise.
    if exported is not None:
        monkeypatch.setenv(LOG_FORMAT_ENV, exported)

    dev.main()

    assert served_environments == [expected]


@pytest.mark.usefixtures("restore_logging_state")
def test_main_keeps_a_log_format_from_env_local(
    tmp_path: Path,
    served_environments: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: A `LOG_FORMAT` that `.env.local` provides.
    # Situation: `LOG_FORMAT` is unset in the environment, and `main` stages
    #   a checkout whose `.env.local` sets it to "json". `uvicorn.run` is
    #   replaced.
    # Expectation: Uvicorn starts with `LOG_FORMAT` "json", so the default
    #   "text" does not replace the value from `.env.local`.
    _write_baseline_checkout(tmp_path, {})
    (tmp_path / ".env.local").write_text("LOG_FORMAT=json\n", encoding="utf-8")
    monkeypatch.setattr(dev, "_NARRATIVES_DIR", tmp_path)

    dev.main()

    assert served_environments == ["json"]


@pytest.mark.usefixtures(
    "restore_logging_state", "served_environments", "logged_staging"
)
def test_main_writes_the_staging_messages_as_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: The log lines of the process that stages the configuration.
    # Situation: `LOG_FORMAT` is "json", and `main` runs with a staging step
    #   that logs one `INFO` message. `uvicorn.run` is replaced.
    # Expectation: The message is written to stderr as a plain-text line
    #   with its level name, and stdout is empty.
    monkeypatch.setenv(LOG_FORMAT_ENV, "json")

    dev.main()

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.rstrip().endswith(" - INFO - Staged local config")

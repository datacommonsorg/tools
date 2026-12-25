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
"""Pytest fixtures shared by every test in the agent package."""

import logging
from collections.abc import Iterator

import pytest

from narratives_agent import logging_setup, telemetry
from narratives_agent.gcp_auth import reset_adc_credentials, reset_dc_api_key
from narratives_agent.model_armor import reset_model_armor_client
from narratives_agent.secret_manager import reset_secret_manager_client
from narratives_agent.settings import (
    DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    DC_API_KEY_ENV,
    DC_API_KEY_SECRET_ENV,
    DC_WEB_COMPONENT_API_ROOT_ENV,
    DC_WEB_COMPONENT_URL_ENV,
    DEBUG_REPORT_ENV,
    DEBUG_REPORT_TABLES_ENV,
    ENABLE_CHAT_ENV,
    HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    LOG_FORMAT_ENV,
    MODEL_ARMOR_TEMPLATE_ENV,
    RECAPTCHA_CHECKBOX_SITE_KEY_ENV,
    RECAPTCHA_SESSION_SITE_KEY_ENV,
    TRANSCRIPT_HMAC_SECRET_ENV,
    TRANSCRIPT_HMAC_SECRET_NAME_ENV,
    UNAVAILABLE_MESSAGE_ENV,
    UNAVAILABLE_TITLE_ENV,
    get_settings,
)
from narratives_agent.token_budget import reset_token_budgets
from narratives_agent.workflows.transcript import reset_signing_key

# The loggers that `configure_logging` and Uvicorn's logging configuration
# change. The empty name is the root logger.
_CONFIGURED_LOGGER_NAMES = ("", "uvicorn", "uvicorn.error", "uvicorn.access")

# The level of the root logger when pytest loads this file, which is before
# it imports a test module.
_ROOT_LEVEL_BEFORE_COLLECTION = logging.getLogger().level


@pytest.fixture(scope="session", autouse=True)
def remove_import_time_logging() -> None:
    """Removes the logging configuration that collecting the tests installs.

    Importing `server/app.py` configures logging, so collecting a test module
    that imports it leaves a stdout handler on the root logger at level
    `INFO`. Without this fixture, what a test writes to stdout would depend
    on which modules the session collected.
    """
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if handler.name == logging_setup.__name__:
            root.removeHandler(handler)
    root.setLevel(_ROOT_LEVEL_BEFORE_COLLECTION)


@pytest.fixture(autouse=True)
def clear_settings_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Clears cached settings, clients, and keys before and after each test.

    `get_settings`, `_resolve_signing_key`, and `_resolve_dc_api_key` read the
    environment once and cache the result, so without this a test would see the
    environment of whichever test or import called them first rather than the
    variables it sets itself.
    """
    for var in (
        DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
        DC_API_KEY_ENV,
        DC_API_KEY_SECRET_ENV,
        DC_WEB_COMPONENT_API_ROOT_ENV,
        DC_WEB_COMPONENT_URL_ENV,
        DEBUG_REPORT_ENV,
        DEBUG_REPORT_TABLES_ENV,
        ENABLE_CHAT_ENV,
        HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
        "K_SERVICE",
        "KUBERNETES_SERVICE_HOST",
        LOG_FORMAT_ENV,
        MODEL_ARMOR_TEMPLATE_ENV,
        RECAPTCHA_CHECKBOX_SITE_KEY_ENV,
        RECAPTCHA_SESSION_SITE_KEY_ENV,
        TRANSCRIPT_HMAC_SECRET_ENV,
        TRANSCRIPT_HMAC_SECRET_NAME_ENV,
        UNAVAILABLE_MESSAGE_ENV,
        UNAVAILABLE_TITLE_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    reset_signing_key()
    reset_dc_api_key()
    reset_adc_credentials()
    reset_model_armor_client()
    reset_secret_manager_client()
    reset_token_budgets()
    yield
    get_settings.cache_clear()
    reset_signing_key()
    reset_dc_api_key()
    reset_adc_credentials()
    reset_model_armor_client()
    reset_secret_manager_client()
    reset_token_budgets()


class _StructuredLineCollector(logging.Handler):
    """Collects the lines that the server writes for structured records."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def structured_lines() -> Iterator[list[str]]:
    """Collects each structured record as the line that the server writes.

    The lines are the strings that `telemetry.write_structured_record`
    hands to the stdout handler, before the handler adds the newline. A
    test can therefore check the serialized form of a record, and not only
    its parsed fields.
    """
    collector = _StructuredLineCollector()
    logger = telemetry._turn_logger
    previous_level = logger.level
    logger.addHandler(collector)
    logger.setLevel(logging.INFO)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(previous_level)


@pytest.fixture
def restore_logging_state(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[None]:
    """Restores the loggers that a test's logging configuration changes.

    The fixture records the handlers, the level, and the `propagate` flag of
    the root logger and of Uvicorn's loggers, and restores them when the test
    ends. pytest attaches capture handlers of its own to the root logger for
    each phase of a test and removes them itself, so the fixture does not
    record or remove a handler of that type.
    """
    capture_handler_type = type(caplog.handler)

    def list_handlers(logger: logging.Logger) -> list[logging.Handler]:
        return [
            handler
            for handler in logger.handlers
            if not isinstance(handler, capture_handler_type)
        ]

    saved = [
        (logger, list_handlers(logger), logger.level, logger.propagate)
        for logger in map(logging.getLogger, _CONFIGURED_LOGGER_NAMES)
    ]
    yield
    for logger, handlers, level, propagate in saved:
        for handler in list_handlers(logger):
            logger.removeHandler(handler)
        for handler in handlers:
            logger.addHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate

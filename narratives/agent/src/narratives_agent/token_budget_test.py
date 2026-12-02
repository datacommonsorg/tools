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
"""Tests for the per-instance daily Gemini token budget.

Verifies that `DailyTokenBudget`, `DailyTokenBudgetRecord`, and the
module-level token-budget facade:
1. Reject non-positive token limits.
2. Accumulate token counts across turns and exhaust at the exact limit.
3. Emit `warning` once at 80% and `exhausted` once at 100% per UTC day as
   compact `daily_token_budget` JSON lines, including when a single turn
   crosses both thresholds.
4. Ignore zero and negative token counts.
5. Reset counters and re-arm telemetry when the UTC date advances, while
   ignoring backward clock skew.
6. Fix the four `StructuredRecord` header fields as `init=False` on
   `DailyTokenBudgetRecord` and serialize compact JSON with `schema_version` 1.
7. Resolve from `DAILY_TOKEN_BUDGET_PER_INSTANCE` via the facade
   (`init_token_budgets`, `get_exhausted_budget_reason`, `record_token_usage`,
   `reset_token_budgets`), preserving singleton usage until reset and logging
   one startup `INFO` line describing the active limit or disabled state.
"""

import dataclasses
import json
import logging
from datetime import date

import pytest

from narratives_agent import token_budget
from narratives_agent.settings import (
    DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    get_settings,
)
from narratives_agent.telemetry import ErrorType, write_structured_record
from narratives_agent.token_budget import (
    BudgetEventState,
    DailyTokenBudget,
    DailyTokenBudgetRecord,
    get_exhausted_budget_reason,
    init_token_budgets,
    record_token_usage,
    reset_token_budgets,
)

_DAY_ONE = date(2026, 11, 20)
_DAY_TWO = date(2026, 11, 21)

type _BudgetEvent = tuple[BudgetEventState, int, int, str]


def _parse_budget_events(lines: list[str]) -> list[_BudgetEvent]:
    """Decodes emitted `daily_token_budget` JSON lines into event tuples."""
    events: list[_BudgetEvent] = []
    for line in lines:
        payload = json.loads(line)
        events.append(
            (
                BudgetEventState(payload["state"]),
                payload["used_tokens"],
                payload["limit_tokens"],
                payload["utc_day"],
            )
        )
    return events


@pytest.mark.parametrize("limit", [0, -1, -100])
def test_non_positive_limit_is_rejected(limit: int) -> None:
    # Test: Limit validation on `DailyTokenBudget`.
    # Situation: A caller constructs `DailyTokenBudget` with zero or a negative
    #   token limit.
    # Expectation: Construction raises `ValueError`.
    with pytest.raises(ValueError, match="limit_tokens"):
        DailyTokenBudget(limit)


def test_budget_exhausts_at_exact_limit_and_emits_each_threshold_once(
    structured_lines: list[str],
) -> None:
    # Test: Token accumulation, boundary exhaustion, and once-per-day events.
    # Situation: A 100-token budget records 79 tokens (below warning), 1 token
    #   (hits 80% warning), 19 tokens (99 total, still below cap), 1 token
    #   (hits exact 100-token cap), and another 50 tokens after exhaustion.
    # Expectation: `is_exhausted()` turns True at 100 tokens (not 99);
    #   `warning` is emitted once at 80 and `exhausted` is emitted once at 100.
    budget = DailyTokenBudget(100, clock=lambda: _DAY_ONE)

    budget.record(79)
    assert not budget.is_exhausted()
    assert structured_lines == []

    budget.record(1)
    assert not budget.is_exhausted()
    assert _parse_budget_events(structured_lines) == [
        (BudgetEventState.WARNING, 80, 100, "2026-11-20")
    ]

    budget.record(19)
    assert not budget.is_exhausted()
    assert len(structured_lines) == 1

    budget.record(1)
    assert budget.is_exhausted()
    assert _parse_budget_events(structured_lines) == [
        (BudgetEventState.WARNING, 80, 100, "2026-11-20"),
        (BudgetEventState.EXHAUSTED, 100, 100, "2026-11-20"),
    ]

    budget.record(50)
    assert budget.is_exhausted()
    assert len(structured_lines) == 2


def test_single_turn_crossing_both_thresholds_emits_warning_and_exhausted(
    structured_lines: list[str],
) -> None:
    # Test: Single turn jumping from 0% past 100%.
    # Situation: A 1-token budget records a 250-token turn.
    # Expectation: Both `warning` and `exhausted` events are emitted once, and
    #   the budget is exhausted.
    budget = DailyTokenBudget(1, clock=lambda: _DAY_ONE)

    budget.record(250)

    assert budget.is_exhausted()
    assert _parse_budget_events(structured_lines) == [
        (BudgetEventState.WARNING, 250, 1, "2026-11-20"),
        (BudgetEventState.EXHAUSTED, 250, 1, "2026-11-20"),
    ]


@pytest.mark.parametrize("tokens", [0, -1, -500])
def test_non_positive_recorded_tokens_are_ignored(
    tokens: int,
    structured_lines: list[str],
) -> None:
    # Test: Non-positive token counts passed to `record()`.
    # Situation: A budget with 10-token cap records 0 or a negative count.
    # Expectation: The budget stays unexhausted and emits no telemetry.
    budget = DailyTokenBudget(10, clock=lambda: _DAY_ONE)

    budget.record(tokens)

    assert not budget.is_exhausted()
    assert structured_lines == []


def test_budget_resets_when_utc_day_advances_and_ignores_backward_skew(
    structured_lines: list[str],
) -> None:
    # Test: UTC midnight rollover and monotonicity under clock skew.
    # Situation: A 100-token budget is exhausted on day 1, the clock advances
    #   to day 2, tokens are recorded on day 2, and the clock steps backward
    #   to day 1 before more tokens are recorded.
    # Expectation: Advancing to day 2 resets usage and re-arms both threshold
    #   events; stepping backward to day 1 does not reset day 2's usage.
    current_day = _DAY_ONE
    budget = DailyTokenBudget(100, clock=lambda: current_day)

    budget.record(100)
    assert budget.is_exhausted()
    assert len(structured_lines) == 2

    current_day = _DAY_TWO
    assert not budget.is_exhausted()

    budget.record(60)
    assert not budget.is_exhausted()

    # Simulate minor backward clock skew across midnight.
    current_day = _DAY_ONE
    budget.record(40)
    assert budget.is_exhausted()
    assert _parse_budget_events(structured_lines) == [
        (BudgetEventState.WARNING, 100, 100, "2026-11-20"),
        (BudgetEventState.EXHAUSTED, 100, 100, "2026-11-20"),
        (BudgetEventState.WARNING, 100, 100, "2026-11-21"),
        (BudgetEventState.EXHAUSTED, 100, 100, "2026-11-21"),
    ]


def test_a_caller_cannot_set_the_first_four_budget_record_keys() -> None:
    # Test: The fields of `DailyTokenBudgetRecord` that a caller cannot pass.
    # Situation: The test inspects the dataclass fields of
    #   `DailyTokenBudgetRecord`.
    # Expectation: `severity`, `message`, `event`, and `schema_version` are the
    #   only fields with `init=False`, so callers cannot override the header.
    fixed = [
        field.name
        for field in dataclasses.fields(DailyTokenBudgetRecord)
        if not field.init
    ]

    assert fixed == ["severity", "message", "event", "schema_version"]


@pytest.mark.parametrize(
    ("state", "expected_severity", "used_tokens"),
    [
        pytest.param(BudgetEventState.WARNING, "WARNING", 800, id="warning"),
        pytest.param(BudgetEventState.EXHAUSTED, "ERROR", 1000, id="exhausted"),
    ],
)
def test_daily_token_budget_record_emits_compact_structured_json(
    structured_lines: list[str],
    state: BudgetEventState,
    expected_severity: str,
    used_tokens: int,
) -> None:
    # Test: Structured `daily_token_budget` schema, formatting, and severity.
    # Situation: `DailyTokenBudgetRecord` is written for the `warning` and
    #   `exhausted` states via `write_structured_record`.
    # Expectation: One compact JSON line is emitted with keys in
    #   `StructuredRecord` declaration order, `schema_version` 1, derived
    #   severity (`WARNING` or `ERROR`), and only allowlisted budget fields.
    write_structured_record(
        DailyTokenBudgetRecord(
            state=state,
            used_tokens=used_tokens,
            limit_tokens=1000,
            utc_day="2026-11-20",
        )
    )

    (message,) = structured_lines
    assert message == (
        f'{{"severity":"{expected_severity}",'
        f'"message":"daily token budget {state}",'
        '"event":"daily_token_budget","schema_version":1,'
        f'"state":"{state}","used_tokens":{used_tokens},'
        '"limit_tokens":1000,"utc_day":"2026-11-20"}'
    )


def test_token_budget_facade_tracks_usage_and_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Process singleton accounting and reset through the facade.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is unset (recording tokens
    #   is a no-op), then set to 500, recorded across two calls up to the cap,
    #   re-initialized via `init_token_budgets()`, and cleared with
    #   `reset_token_budgets()`.
    # Expectation: Exhaustion reason is `None` while unset or below cap,
    #   becomes `DAILY_TOKEN_BUDGET_EXHAUSTED` once 500 tokens accumulate,
    #   stays exhausted across a redundant `init_token_budgets()` call, and
    #   starts a fresh 500-token counter after `reset_token_budgets()`.
    assert get_exhausted_budget_reason() is None
    record_token_usage(500)
    assert get_exhausted_budget_reason() is None

    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "500")
    get_settings.cache_clear()

    assert get_exhausted_budget_reason() is None
    record_token_usage(200)
    assert get_exhausted_budget_reason() is None

    record_token_usage(300)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    init_token_budgets()
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    reset_token_budgets()
    assert get_exhausted_budget_reason() is None
    record_token_usage(499)
    assert get_exhausted_budget_reason() is None
    record_token_usage(1)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )


@pytest.mark.parametrize(
    "raw_value",
    [
        pytest.param(None, id="unset"),
        pytest.param("  ", id="blank"),
    ],
)
def test_init_token_budgets_logs_info_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    raw_value: str | None,
) -> None:
    # Test: Startup `INFO` log when `DAILY_TOKEN_BUDGET_PER_INSTANCE` is
    #   disabled.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is unset or blank and
    #   `init_token_budgets()` runs.
    # Expectation: One `INFO` log line states the variable is unset or blank
    #   and enforcement is disabled, and subsequent usage is not capped.
    if raw_value is not None:
        monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, raw_value)
        get_settings.cache_clear()

    with caplog.at_level(logging.INFO, logger=token_budget.logger.name):
        init_token_budgets()

    (record,) = caplog.records
    assert record.levelname == "INFO"
    message = record.getMessage()
    assert DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV in message
    assert "unset or blank" in message
    assert "disabled" in message
    record_token_usage(500)
    assert get_exhausted_budget_reason() is None


def test_init_token_budgets_initializes_and_logs_info_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Test: Startup initialization and `INFO` log when a daily cap is set.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is set to `"500"`,
    #   `init_token_budgets()` runs, and the environment is then raised to
    #   `"1000"` without resetting the singleton.
    # Expectation: One `INFO` log line reports the configured 500-token daily
    #   limit, and 500 recorded tokens exhaust the cached startup singleton.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "500")
    get_settings.cache_clear()

    with caplog.at_level(logging.INFO, logger=token_budget.logger.name):
        init_token_budgets()

    (record,) = caplog.records
    assert record.levelname == "INFO"
    message = record.getMessage()
    assert "500" in message
    assert DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV in message
    # Raise the env var after startup so exhaustion at 500 proves eager init.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "1000")
    get_settings.cache_clear()
    record_token_usage(500)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

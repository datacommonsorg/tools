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
"""Tests for the per-instance rolling Gemini token budget.

Verifies that `RollingTokenBudget`, `DailyTokenBudgetRecord`, and the
module-level token-budget facade:
1. Reject non-positive `limit_tokens`, `slot_count`, and `slot_seconds`.
2. Accumulate token counts across turns and exhaust at the exact limit.
3. Ignore zero and negative token counts without altering existing usage.
4. Recover capacity gradually as slots age out, wrap cleanly across multiple
   ring cycles, and clear fully when advancing by at least `slot_count` slots.
5. Ignore same-slot ticks and backward clock skew without resetting counters,
   misplacing tokens into stale slots, or re-emitting suppressed events.
6. Emit `warning` at 80% and `exhausted` at 100% (including when a single turn
   pushes usage past both), with independent `slot_count`-slot cooldowns that
   re-arm in lockstep with slot expiration.
7. Fix the four `StructuredRecord` header fields as `init=False` on
   `DailyTokenBudgetRecord` and serialize compact JSON with `schema_version` 2
   and `window_seconds`.
8. Resolve from `DAILY_TOKEN_BUDGET_PER_INSTANCE` via the facade
   (`init_token_budgets`, `get_exhausted_budget_reason`, `record_token_usage`,
   `reset_token_budgets`), enforce a `1440 * 60s` rolling window, emit
   `daily_token_budget` telemetry with `window_seconds: 86400`, preserve
   singleton usage until reset, and log one startup `INFO` line describing the
   rolling 24-hour limit or disabled state.
"""

import dataclasses
import json
import logging
import time

import pytest

from narratives_agent import token_budget
from narratives_agent.settings import (
    DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    get_settings,
)
from narratives_agent.telemetry import ErrorType, write_structured_record
from narratives_agent.token_budget import (
    BudgetEventState,
    DailyTokenBudgetRecord,
    MonotonicClock,
    RollingTokenBudget,
    get_exhausted_budget_reason,
    init_token_budgets,
    record_token_usage,
    reset_token_budgets,
)

type _ThresholdEvent = tuple[BudgetEventState, int, int]
type _RecordEvent = tuple[int, BudgetEventState, int, int, int]


def _make_budget(
    limit_tokens: int,
    *,
    clock: MonotonicClock,
    slot_count: int = 4,
    slot_seconds: int = 60,
) -> tuple[RollingTokenBudget, list[_ThresholdEvent]]:
    """Constructs a `RollingTokenBudget` wired to a recorded event list."""
    events: list[_ThresholdEvent] = []

    def _record(state: BudgetEventState, used_tokens: int, limit: int) -> None:
        events.append((state, used_tokens, limit))

    budget = RollingTokenBudget(
        limit_tokens,
        slot_count=slot_count,
        slot_seconds=slot_seconds,
        clock=clock,
        on_threshold=_record,
    )
    return budget, events


def _parse_budget_records(lines: list[str]) -> list[_RecordEvent]:
    """Decodes emitted `daily_token_budget` JSON lines into field tuples."""
    events: list[_RecordEvent] = []
    for line in lines:
        payload = json.loads(line)
        events.append(
            (
                payload["schema_version"],
                BudgetEventState(payload["state"]),
                payload["used_tokens"],
                payload["limit_tokens"],
                payload["window_seconds"],
            )
        )
    return events


@pytest.mark.parametrize(
    ("limit_tokens", "slot_count", "slot_seconds", "expected_field"),
    [
        pytest.param(0, 4, 60, "limit_tokens", id="limit-zero"),
        pytest.param(-1, 4, 60, "limit_tokens", id="limit-neg-one"),
        pytest.param(100, 0, 60, "slot_count", id="slots-zero"),
        pytest.param(100, -1, 60, "slot_count", id="slots-neg-one"),
        pytest.param(100, 4, 0, "slot_seconds", id="slot-seconds-zero"),
        pytest.param(100, 4, -60, "slot_seconds", id="slot-seconds-neg"),
    ],
)
def test_non_positive_constructor_arguments_are_rejected(
    limit_tokens: int,
    slot_count: int,
    slot_seconds: int,
    expected_field: str,
) -> None:
    # Test: Constructor validation on `RollingTokenBudget`.
    # Situation: A caller passes zero or a negative value for `limit_tokens`,
    #   `slot_count`, or `slot_seconds`.
    # Expectation: Construction raises `ValueError` naming the invalid field.
    with pytest.raises(ValueError, match=expected_field):
        RollingTokenBudget(
            limit_tokens,
            slot_count=slot_count,
            slot_seconds=slot_seconds,
            clock=lambda: 0.0,
        )


def test_budget_exhausts_at_exact_limit_and_emits_each_threshold_once() -> None:
    # Test: Accumulation, exact exhaustion, and threshold deduplication.
    # Situation: A 100-token, `4 * 60s` budget records 79, 1 (80% warning),
    #   19 (99 total), 1 (exact 100 cap), and 50 more tokens in the same slot.
    # Expectation: `is_exhausted()` turns True at 100 (not 99); `warning` fires
    #   once at 80 and `exhausted` fires once at 100.
    budget, events = _make_budget(100, clock=lambda: 10.0)
    assert budget.limit_tokens == 100

    budget.record(79)
    assert not budget.is_exhausted()
    assert events == []

    budget.record(1)
    assert not budget.is_exhausted()
    assert events == [(BudgetEventState.WARNING, 80, 100)]

    budget.record(19)
    assert not budget.is_exhausted()
    assert len(events) == 1

    budget.record(1)
    assert budget.is_exhausted()
    assert events == [
        (BudgetEventState.WARNING, 80, 100),
        (BudgetEventState.EXHAUSTED, 100, 100),
    ]

    budget.record(50)
    assert budget.is_exhausted()
    assert len(events) == 2


def test_single_turn_past_limit_emits_warning_and_exhausted() -> None:
    # Test: Single turn jumping from 0% past 100%.
    # Situation: A 1-token budget records a 250-token turn.
    # Expectation: Both `warning` and `exhausted` fire once in order, and the
    #   budget is exhausted.
    budget, events = _make_budget(1, clock=lambda: 0.0)

    budget.record(250)

    assert budget.is_exhausted()
    assert events == [
        (BudgetEventState.WARNING, 250, 1),
        (BudgetEventState.EXHAUSTED, 250, 1),
    ]


@pytest.mark.parametrize("tokens", [0, -1, -500])
def test_non_positive_recorded_tokens_are_ignored(tokens: int) -> None:
    # Test: Non-positive token counts passed to `record()`.
    # Situation: A 10-token budget is seeded with 9 tokens (emitting `warning`),
    #   then records 0 or a negative count, followed by 1 more token.
    # Expectation: The non-positive call leaves the budget unexhausted with no
    #   new event and does not subtract from existing usage, so the next 1 token
    #   exhausts the cap.
    budget, events = _make_budget(10, clock=lambda: 0.0)

    budget.record(9)
    assert events == [(BudgetEventState.WARNING, 9, 10)]
    events.clear()

    budget.record(tokens)
    assert not budget.is_exhausted()
    assert events == []

    budget.record(1)
    assert budget.is_exhausted()


def test_partial_slot_aging_recovers_capacity_gradually() -> None:
    # Test: Partial slot expiration and gradual capacity recovery.
    # Situation: A 100-token, `4 * 60s` budget records 60 in slot 0 and 40 in
    #   slot 1 (exhausted), holds through slot 3, advances to slot 4 (evicting
    #   slot 0), adds 60 in slot 4 (re-exhausted), and makes a 2-slot jump to
    #   slot 6 (evicting slots 1 and 2).
    # Expectation: Usage stays exhausted through slot 3, drops to 40 at slot 4
    #   (59 fits, 60 re-exhausts), and drops to 60 at slot 6 (39 fits, 40
    #   re-exhausts).
    now = 0.0
    budget = RollingTokenBudget(
        100, slot_count=4, slot_seconds=60, clock=lambda: now
    )

    budget.record(60)
    now = 60.0
    budget.record(40)
    assert budget.is_exhausted()

    now = 239.9  # slot 3; slots 0..3 still active
    assert budget.is_exhausted()

    now = 240.0  # slot 4; slot 0 (60) expires, slot 1 (40) remains
    assert not budget.is_exhausted()
    budget.record(59)
    assert not budget.is_exhausted()
    budget.record(1)
    assert budget.is_exhausted()

    now = 360.0  # slot 6 (2-slot jump); slot 1 (40) and slot 2 (0) expire
    assert not budget.is_exhausted()
    budget.record(39)
    assert not budget.is_exhausted()
    budget.record(1)
    assert budget.is_exhausted()


def test_ring_buffer_wraps_cleanly_across_multiple_cycles() -> None:
    # Test: Multi-cycle ring wrap-around without stale slot leakage.
    # Situation: A 100-token, `3 * 10s` budget advances one slot at a time for
    #   10 slots (over 3 full cycles), recording 30 tokens per slot so the
    #   active 3-slot sum never exceeds 90.
    # Expectation: The budget never exhausts on its own across wrap-around, and
    #   after the final slot exactly 10 more tokens (not fewer) exhaust it.
    now = 0.0
    budget = RollingTokenBudget(
        100, slot_count=3, slot_seconds=10, clock=lambda: now
    )

    for slot in range(10):
        now = float(slot * 10)
        budget.record(30)
        assert not budget.is_exhausted()

    budget.record(9)
    assert not budget.is_exhausted()
    budget.record(1)
    assert budget.is_exhausted()


@pytest.mark.parametrize(
    "slot_jump",
    [
        pytest.param(4, id="exact-slot-count"),
        pytest.param(40, id="far-beyond-slot-count"),
    ],
)
def test_full_window_jump_clears_all_slots_and_rearms_thresholds(
    slot_jump: int,
) -> None:
    # Test: Full clear when advancing by at least `slot_count` slots.
    # Situation: A 100-token, `4 * 60s` budget records 60 in slot 0 and 40 in
    #   slot 1 (exhausted), then advances from slot 1 by `slot_jump` slots
    #   (either exactly `slot_count` or far beyond `slot_count`).
    # Expectation: All slots clear to zero (99 tokens stay below cap, 100
    #   exhausts) and both threshold events fire again.
    now = 0.0
    budget, events = _make_budget(100, clock=lambda: now)

    budget.record(60)
    now = 60.0
    budget.record(40)
    assert budget.is_exhausted()
    assert len(events) == 2

    now = float((1 + slot_jump) * 60)
    assert not budget.is_exhausted()

    budget.record(99)
    assert not budget.is_exhausted()
    budget.record(1)
    assert budget.is_exhausted()
    assert events == [
        (BudgetEventState.WARNING, 100, 100),
        (BudgetEventState.EXHAUSTED, 100, 100),
        (BudgetEventState.WARNING, 99, 100),
        (BudgetEventState.EXHAUSTED, 100, 100),
    ]


def test_same_slot_and_backward_clock_skew_do_not_reset_or_reemit() -> None:
    # Test: Same-slot accumulation and backward step under clock skew.
    # Situation: A 100-token, `4 * 60s` budget accumulates 30 and 50 tokens in
    #   slot 2 (triggering `warning`), then the clock steps backward to slot 0
    #   and records 20 tokens. Time later advances to slot 5 (slot 2 still
    #   active) and slot 6 (slot 2 expires).
    # Expectation: Same-slot writes accumulate normally; backward skew does not
    #   reset slot 2's tokens or re-emit `warning`, emits `exhausted` at 100,
    #   and attributes the 20 tokens to high-water slot 2 so they expire at
    #   slot 6 rather than slot 4.
    now = 120.0  # slot 2
    budget, events = _make_budget(100, clock=lambda: now)

    budget.record(30)
    now = 179.9  # same slot (slot 2)
    budget.record(50)
    assert events == [(BudgetEventState.WARNING, 80, 100)]

    now = 0.0  # backward step to slot 0
    budget.record(20)
    assert budget.is_exhausted()
    assert events == [
        (BudgetEventState.WARNING, 80, 100),
        (BudgetEventState.EXHAUSTED, 100, 100),
    ]

    # At slot 5, slot 0 would have expired, but high-water slot 2 is still live.
    now = 300.0  # slot 5
    assert budget.is_exhausted()

    now = 360.0  # slot 6; slot 2 expires
    assert not budget.is_exhausted()


def test_warning_and_exhausted_cooldowns_are_independent() -> None:
    # Test: Independent `slot_count`-slot cooldown per threshold state.
    # Situation: A 100-token, `4 * 60s` budget emits `warning` in slot 0 (80
    #   tokens) and `exhausted` in slot 1 (20 more). At slot 4, slot 0 ages out
    #   and 80 new tokens are recorded across two calls (60 then 20). At slot
    #   5, slot 1 ages out and 20 more tokens are recorded.
    # Expectation: At slot 4, `warning` re-arms and fires at 80 while
    #   `exhausted` stays suppressed (slot 1 is still active). At slot 5,
    #   `exhausted` re-arms and fires at 100 while `warning` stays suppressed.
    now = 0.0
    budget, events = _make_budget(100, clock=lambda: now)

    budget.record(80)  # slot 0 -> warning
    now = 60.0
    budget.record(20)  # slot 1 -> exhausted
    assert events == [
        (BudgetEventState.WARNING, 80, 100),
        (BudgetEventState.EXHAUSTED, 100, 100),
    ]
    events.clear()

    now = 240.0  # slot 4; slot 0 (80) expires, slot 1 (20) remains
    budget.record(60)  # total 80 -> warning re-arms
    budget.record(20)  # total 100 -> exhausted still in cooldown (4 - 1 < 4)
    assert events == [(BudgetEventState.WARNING, 80, 100)]
    events.clear()

    now = 300.0  # slot 5; slot 1 (20) expires, slot 4 (80) remains
    budget.record(20)  # total 100 -> exhausted re-arms; warning suppressed
    assert events == [(BudgetEventState.EXHAUSTED, 100, 100)]


def test_is_exhausted_stays_silent_across_elapsed_cooldown_boundary() -> None:
    # Test: `is_exhausted()` does not re-emit after cooldown elapses while
    #   continuously exhausted.
    # Situation: A 100-token, `4 * 60s` budget records 100 in slot 0 (emitting
    #   `warning` and `exhausted`) and 100 in slot 1 (suppressed concurrent
    #   overshoot), then advances to slot 4 where slot 0 expires and its 4-slot
    #   cooldown elapses while slot 1 keeps the budget exhausted.
    # Expectation: At slot 4, `is_exhausted()` returns `True` and `record(0)` is
    #   a no-op with zero new callbacks; a positive `record(1)` confirms both
    #   slot-0 cooldowns actually re-armed at slot 4.
    now = 0.0
    budget, events = _make_budget(100, clock=lambda: now)

    budget.record(100)  # slot 0 -> warning + exhausted
    now = 60.0
    budget.record(100)  # slot 1 -> total 200, suppressed (1 - 0 < 4)
    events.clear()

    now = 240.0  # slot 4; slot 0 (100) expires, slot 1 (100) remains
    assert budget.is_exhausted()
    budget.record(0)
    assert events == []

    # Proves slot-0 cooldowns actually elapsed at slot 4 (not still suppressed).
    budget.record(1)
    assert events == [
        (BudgetEventState.WARNING, 101, 100),
        (BudgetEventState.EXHAUSTED, 101, 100),
    ]


@pytest.mark.parametrize(
    ("emit_at", "suppressed_at", "rearmed_at"),
    [
        pytest.param(59.9, 239.9, 240.0, id="late-slot-emit"),
        pytest.param(0.1, 180.1, 240.0, id="early-slot-emit"),
    ],
)
def test_cooldown_rearms_at_exact_slot_expiration_boundary(
    emit_at: float,
    suppressed_at: float,
    rearmed_at: float,
) -> None:
    # Test: Slot-based cooldown lockstep with slot expiration.
    # Situation: A 100-token, `4 * 60s` (`240s`) budget reaches 80% in slot 0
    #   (near the end at `59.9s` or start at `0.1s`), records more in slot 3
    #   (`suppressed_at=180.1` confirms 3 full slot-widths inside slot 3 still
    #   suppress), then reaches 80% again at the start of slot 4 (`240.0s`).
    # Expectation: Slot 3 stays suppressed (`3 - 0 < 4`), and slot 4 re-arms
    #   immediately even when elapsed monotonic seconds (`240.0 - 59.9 = 180.1`)
    #   are less than `240s`.
    now = emit_at
    budget, events = _make_budget(100, clock=lambda: now)

    budget.record(80)
    assert events == [(BudgetEventState.WARNING, 80, 100)]

    now = suppressed_at  # slot 3
    budget.record(10)
    assert len(events) == 1

    now = rearmed_at  # slot 4; slot 0 (80) expired, slot 3 (10) remains
    budget.record(70)
    assert events == [
        (BudgetEventState.WARNING, 80, 100),
        (BudgetEventState.WARNING, 80, 100),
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
    #   `StructuredRecord` declaration order, `schema_version` 2, derived
    #   severity (`WARNING` or `ERROR`), and `window_seconds`.
    write_structured_record(
        DailyTokenBudgetRecord(
            state=state,
            used_tokens=used_tokens,
            limit_tokens=1000,
            window_seconds=86400,
        )
    )

    (message,) = structured_lines
    assert message == (
        f'{{"severity":"{expected_severity}",'
        f'"message":"daily token budget {state}",'
        '"event":"daily_token_budget","schema_version":2,'
        f'"state":"{state}","used_tokens":{used_tokens},'
        '"limit_tokens":1000,"window_seconds":86400}'
    )


def test_token_budget_facade_tracks_usage_emits_telemetry_and_resets(
    monkeypatch: pytest.MonkeyPatch,
    structured_lines: list[str],
) -> None:
    # Test: Process singleton accounting, telemetry, and reset via the facade.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is unset (recording tokens
    #   is a no-op), then set to 500, recorded across two calls up to the cap,
    #   re-initialized via `init_token_budgets()`, and cleared with
    #   `reset_token_budgets()`.
    # Expectation: Exhaustion reason is `None` while unset or below cap,
    #   becomes `DAILY_TOKEN_BUDGET_EXHAUSTED` once 500 tokens accumulate,
    #   emits `schema_version` 2 records with `window_seconds: 86400`, stays
    #   exhausted across a redundant `init_token_budgets()` call, and starts a
    #   fresh 500-token counter after `reset_token_budgets()`.
    assert get_exhausted_budget_reason() is None
    record_token_usage(500)
    assert get_exhausted_budget_reason() is None
    assert structured_lines == []

    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "500")
    get_settings.cache_clear()

    assert get_exhausted_budget_reason() is None
    record_token_usage(400)
    assert get_exhausted_budget_reason() is None
    assert _parse_budget_records(structured_lines) == [
        (2, BudgetEventState.WARNING, 400, 500, 86400)
    ]

    record_token_usage(100)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )
    assert _parse_budget_records(structured_lines) == [
        (2, BudgetEventState.WARNING, 400, 500, 86400),
        (2, BudgetEventState.EXHAUSTED, 500, 500, 86400),
    ]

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


def test_token_budget_facade_uses_rolling_1440_by_60s_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Daily facade rolling window length (`86400s`) and `60s` slot width.
    # Situation: With `time.monotonic` stubbed and a 100-token daily cap, 60
    #   tokens are recorded at `t=0.0` (slot 0) and 40 at `t=60.0` (slot 1).
    #   Time advances to `86399.9`, `86400.0` (where 60 more tokens are
    #   recorded), `86459.9`, and `86460.0`.
    # Expectation: Exhaustion holds through `86399.9`, slot 0 expires at
    #   `86400.0` while slot 1's 40 tokens remain counted (59 fits, 60
    #   re-exhausts), and slot 1 expires at `86460.0`.
    now = 0.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    get_settings.cache_clear()

    record_token_usage(60)
    now = 60.0
    record_token_usage(40)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    now = 86399.9
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    now = 86400.0  # slot 0 (60) expires; slot 1 (40) remains
    assert get_exhausted_budget_reason() is None
    record_token_usage(59)
    assert get_exhausted_budget_reason() is None
    record_token_usage(1)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    now = 86459.9
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    now = 86460.0  # slot 1 (40) expires; slot 1440 (60) remains
    assert get_exhausted_budget_reason() is None
    record_token_usage(39)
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
    # Expectation: One `INFO` log line reports the configured 500-token rolling
    #   24-hour limit, and 500 recorded tokens exhaust the cached startup
    #   singleton.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "500")
    get_settings.cache_clear()

    with caplog.at_level(logging.INFO, logger=token_budget.logger.name):
        init_token_budgets()

    (record,) = caplog.records
    assert record.levelname == "INFO"
    message = record.getMessage()
    assert "500 tokens per rolling 24-hour window" in message
    assert DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV in message
    # Raise the env var after startup so exhaustion at 500 proves eager init.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "1000")
    get_settings.cache_clear()
    record_token_usage(500)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

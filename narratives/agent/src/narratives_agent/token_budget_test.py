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
"""Tests for the per-instance rolling Gemini token budgets.

Verifies that `RollingTokenBudget`, `DailyTokenBudgetRecord`,
`HourlyTokenBudgetRecord`, and the module-level token-budget facade:
1. Reject non-positive `limit_tokens`, `slot_count`, and `slot_seconds`.
2. Accumulate token counts across turns and exhaust at the exact limit.
3. Ignore zero and negative token counts without altering existing usage.
4. Recover capacity gradually as slots age out, wrap cleanly across multiple
   ring cycles, and clear fully when advancing by at least `slot_count` slots.
5. Ignore same-slot ticks and backward clock skew without resetting counters,
   misplacing tokens into stale slots, or re-emitting suppressed events.
6. Honor an explicit `now=` monotonic timestamp on `__init__()`,
   `is_exhausted()`, and `record()` without invoking the instance clock.
7. Emit `warning` at 80% and `exhausted` at 100% (including when a single turn
   pushes usage past both), with independent `slot_count`-slot cooldowns that
   re-arm in lockstep with slot expiration.
8. Fix the four `StructuredRecord` header fields as `init=False` in declaration
   order on both `DailyTokenBudgetRecord` and `HourlyTokenBudgetRecord`, and
   serialize compact JSON with `schema_version` 2 (`86400s`) and
   `schema_version` 1 (`3600s`).
9. Snapshot `DAILY_TOKEN_BUDGET_PER_INSTANCE` (`1440 * 60s`) and
   `HOURLY_TOKEN_BUDGET_PER_INSTANCE` (`60 * 60s`) atomically via the facade,
   read `time.monotonic()` once per init/check/write (zero times when unset) so
   hourly usage never exceeds daily usage across slot boundaries, prefer
   `DAILY_TOKEN_BUDGET_EXHAUSTED` over `HOURLY_TOKEN_BUDGET_EXHAUSTED`, recover
   hourly capacity while retaining daily spend, emit all four threshold records
   when a single turn crosses both caps, log one startup `INFO` line for all
   four configurations, and emit a non-fatal startup `WARNING` when
   `hourly >= daily`.
"""

import dataclasses
import itertools
import json
import logging
import time
from collections.abc import Iterator

import pytest

from narratives_agent import token_budget
from narratives_agent.settings import (
    DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    get_settings,
)
from narratives_agent.telemetry import ErrorType, write_structured_record
from narratives_agent.token_budget import (
    BudgetEventState,
    DailyTokenBudgetRecord,
    HourlyTokenBudgetRecord,
    MonotonicClock,
    RollingTokenBudget,
    get_exhausted_budget_reason,
    init_token_budgets,
    record_token_usage,
    reset_token_budgets,
)

type _ThresholdEvent = tuple[BudgetEventState, int, int]
type _RecordEvent = tuple[str, int, BudgetEventState, int, int, int]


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
    """Decodes emitted token-budget JSON lines into field tuples."""
    events: list[_RecordEvent] = []
    for line in lines:
        payload = json.loads(line)
        events.append(
            (
                payload["event"],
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


def test_explicit_now_overrides_instance_clock_without_calling_it() -> None:
    # Test: Optional `now=` on `__init__()`, `record()`, and `is_exhausted()`.
    # Situation: A `4 * 60s` budget is initialized with `now=0.0` and a
    #   counting clock, then callers pass explicit `now=` values to `record()`
    #   and `is_exhausted()` across a full slot expiration boundary (`240.0`).
    # Expectation: The instance clock is never invoked, and explicit timestamps
    #   drive initialization, accumulation, and slot expiration.
    clock_calls = 0

    def counting_clock() -> float:
        nonlocal clock_calls
        clock_calls += 1
        return 0.0

    events: list[_ThresholdEvent] = []
    budget = RollingTokenBudget(
        100,
        slot_count=4,
        slot_seconds=60,
        clock=counting_clock,
        now=0.0,
        on_threshold=lambda state, used, limit: events.append(
            (state, used, limit)
        ),
    )
    assert clock_calls == 0

    budget.record(60, now=0.0)
    budget.record(40, now=60.0)
    assert budget.is_exhausted(now=239.9)
    assert not budget.is_exhausted(now=240.0)
    assert clock_calls == 0
    assert events == [
        (BudgetEventState.WARNING, 100, 100),
        (BudgetEventState.EXHAUSTED, 100, 100),
    ]


@pytest.mark.parametrize(
    "record_cls",
    [
        pytest.param(DailyTokenBudgetRecord, id="daily"),
        pytest.param(HourlyTokenBudgetRecord, id="hourly"),
    ],
)
def test_a_caller_cannot_set_the_first_four_budget_record_keys(
    record_cls: type[DailyTokenBudgetRecord] | type[HourlyTokenBudgetRecord],
) -> None:
    # Test: Declaration order and `init=False` header fields on budget records.
    # Situation: The test inspects `dataclasses.fields` for
    #   `DailyTokenBudgetRecord` and `HourlyTokenBudgetRecord`.
    # Expectation: All eight fields remain in `StructuredRecord` declaration
    #   order, and `severity`, `message`, `event`, and `schema_version` are the
    #   only fields with `init=False`.
    all_fields = dataclasses.fields(record_cls)
    assert [field.name for field in all_fields] == [
        "severity",
        "message",
        "event",
        "schema_version",
        "state",
        "used_tokens",
        "limit_tokens",
        "window_seconds",
    ]
    fixed = [field.name for field in all_fields if not field.init]
    assert fixed == ["severity", "message", "event", "schema_version"]


@pytest.mark.parametrize(
    ("record_cls", "label", "event", "schema_version", "window_seconds"),
    [
        pytest.param(
            DailyTokenBudgetRecord,
            "daily",
            "daily_token_budget",
            2,
            86400,
            id="daily",
        ),
        pytest.param(
            HourlyTokenBudgetRecord,
            "hourly",
            "hourly_token_budget",
            1,
            3600,
            id="hourly",
        ),
    ],
)
@pytest.mark.parametrize(
    ("state", "expected_severity", "used_tokens"),
    [
        pytest.param(BudgetEventState.WARNING, "WARNING", 800, id="warning"),
        pytest.param(BudgetEventState.EXHAUSTED, "ERROR", 1000, id="exhausted"),
    ],
)
def test_token_budget_record_emits_compact_structured_json(
    structured_lines: list[str],
    record_cls: type[DailyTokenBudgetRecord] | type[HourlyTokenBudgetRecord],
    label: str,
    event: str,
    schema_version: int,
    window_seconds: int,
    state: BudgetEventState,
    expected_severity: str,
    used_tokens: int,
) -> None:
    # Test: Structured token-budget schema, formatting, and severity.
    # Situation: `DailyTokenBudgetRecord` or `HourlyTokenBudgetRecord` is
    #   written for `warning` and `exhausted` via `write_structured_record`.
    # Expectation: One compact JSON line is emitted with keys in
    #   `StructuredRecord` declaration order, matching `schema_version`,
    #   derived severity (`WARNING` or `ERROR`), and `window_seconds`.
    write_structured_record(
        record_cls(
            state=state,
            used_tokens=used_tokens,
            limit_tokens=1000,
            window_seconds=window_seconds,
        )
    )

    (message,) = structured_lines
    assert message == (
        f'{{"severity":"{expected_severity}",'
        f'"message":"{label} token budget {state}",'
        f'"event":"{event}","schema_version":{schema_version},'
        f'"state":"{state}","used_tokens":{used_tokens},'
        f'"limit_tokens":1000,"window_seconds":{window_seconds}}}'
    )


def test_token_budget_facade_tracks_usage_emits_telemetry_and_resets(
    monkeypatch: pytest.MonkeyPatch,
    structured_lines: list[str],
) -> None:
    # Test: Process singleton accounting, telemetry, and reset via the facade.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is unset (recording tokens
    #   is a no-op), then set to 500 and reset, recorded across two calls up to
    #   the cap, re-initialized via `init_token_budgets()`, and cleared with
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
    reset_token_budgets()

    assert get_exhausted_budget_reason() is None
    record_token_usage(400)
    assert get_exhausted_budget_reason() is None
    assert _parse_budget_records(structured_lines) == [
        ("daily_token_budget", 2, BudgetEventState.WARNING, 400, 500, 86400)
    ]

    record_token_usage(100)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )
    assert _parse_budget_records(structured_lines) == [
        ("daily_token_budget", 2, BudgetEventState.WARNING, 400, 500, 86400),
        ("daily_token_budget", 2, BudgetEventState.EXHAUSTED, 500, 500, 86400),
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


@pytest.mark.parametrize(
    (
        "env_var",
        "window_seconds",
        "expected_reason",
        "expected_event",
        "expected_schema_version",
    ),
    [
        pytest.param(
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            86400,
            ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED,
            "daily_token_budget",
            2,
            id="daily-1440x60s",
        ),
        pytest.param(
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            3600,
            ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED,
            "hourly_token_budget",
            1,
            id="hourly-60x60s",
        ),
    ],
)
def test_token_budget_facade_uses_rolling_window(
    monkeypatch: pytest.MonkeyPatch,
    structured_lines: list[str],
    env_var: str,
    window_seconds: int,
    expected_reason: ErrorType,
    expected_event: str,
    expected_schema_version: int,
) -> None:
    # Test: Single-budget rolling window length (`86400s` / `3600s`), `60s`
    #   slot width, and threshold telemetry.
    # Situation: Only `env_var` is set (`"100"`) with `time.monotonic` stubbed.
    #   60 tokens are recorded at `t=0.0` (slot 0) and 40 at `t=60.0` (slot 1).
    #   Time advances to `window_seconds - 0.1`, `window_seconds` (where 60
    #   more tokens are recorded), `window_seconds + 59.9`, and
    #   `window_seconds + 60.0`.
    # Expectation: Exhaustion emits matching `warning` and `exhausted` records,
    #   holds through `window_seconds - 0.1`, expires slot 0 at
    #   `window_seconds` while keeping slot 1's 40 tokens, and expires slot 1
    #   at `window_seconds + 60.0`.
    now = 0.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setenv(env_var, "100")
    get_settings.cache_clear()

    record_token_usage(60)
    assert get_exhausted_budget_reason() is None
    now = 60.0
    record_token_usage(40)
    assert get_exhausted_budget_reason() is expected_reason
    assert _parse_budget_records(structured_lines) == [
        (
            expected_event,
            expected_schema_version,
            BudgetEventState.WARNING,
            100,
            100,
            window_seconds,
        ),
        (
            expected_event,
            expected_schema_version,
            BudgetEventState.EXHAUSTED,
            100,
            100,
            window_seconds,
        ),
    ]

    now = window_seconds - 0.1
    assert get_exhausted_budget_reason() is expected_reason

    now = float(window_seconds)  # slot 0 (60) expires; slot 1 (40) remains
    assert get_exhausted_budget_reason() is None
    record_token_usage(59)
    assert get_exhausted_budget_reason() is None
    record_token_usage(1)
    assert get_exhausted_budget_reason() is expected_reason

    now = window_seconds + 59.9
    assert get_exhausted_budget_reason() is expected_reason

    now = float(window_seconds + 60)  # slot 1 (40) expires; newer 60 remains
    assert get_exhausted_budget_reason() is None
    record_token_usage(39)
    assert get_exhausted_budget_reason() is None
    record_token_usage(1)
    assert get_exhausted_budget_reason() is expected_reason


def test_dual_budgets_share_single_clock_read_across_slot_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Shared `time.monotonic()` read across init, write, and check.
    # Situation: Both caps are set (`daily=200`, `hourly=100`). First
    #   `init_token_budgets()` runs at `t=0.0`; then `record_token_usage()` is
    #   called with non-positive counts and with `100` (clock steps `59.9` to
    #   `60.0` if read twice); then `get_exhausted_budget_reason()` runs at
    #   `3600.0` (stepping backward to `3599.9` if read twice).
    # Expectation: `init_token_budgets()` reads the clock once; non-positive
    #   writes make zero reads; `record_token_usage(100)` and
    #   `get_exhausted_budget_reason()` each read the clock once; hourly
    #   records into slot 0 alongside daily so at `3600.0` hourly expires while
    #   daily retains 100 (hourly usage never exceeds daily usage).
    ticks: Iterator[float] = itertools.repeat(0.0)
    calls = 0

    def stepping_clock() -> float:
        nonlocal calls
        calls += 1
        return next(ticks)

    monkeypatch.setattr(time, "monotonic", stepping_clock)
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "200")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    get_settings.cache_clear()

    init_token_budgets()
    assert calls == 1

    calls = 0
    record_token_usage(0)
    record_token_usage(-10)
    assert calls == 0

    ticks = iter([59.9, 60.0])
    record_token_usage(100)
    assert calls == 1

    # At `3600.0`, slot 0 (written at `59.9`) expires from the hourly window
    # while staying in the daily window. `3599.9` catches an unshared second
    # clock read by keeping hourly inside slot 59 (still exhausted).
    ticks = iter([3600.0, 3599.9])
    calls = 0
    assert get_exhausted_budget_reason() is None
    assert calls == 1

    # Confirm daily kept the 100 tokens while hourly dropped to 0 (hourly usage
    # never exceeds daily usage).
    ticks = itertools.repeat(3600.0)
    record_token_usage(99)
    assert get_exhausted_budget_reason() is None
    record_token_usage(1)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )


def test_facade_reads_clock_once_on_lazy_first_call_and_zero_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Clock-read count on lazy first facade calls and when unset.
    # Situation: With a counting `time.monotonic`, the facade runs while both
    #   caps are unset, then after enabling both caps without calling
    #   `init_token_budgets()`, first via `get_exhausted_budget_reason()` and
    #   again after reset via `record_token_usage()`.
    # Expectation: Zero clock reads occur when both caps are unset; each lazy
    #   first call constructs both budgets and completes its operation with a
    #   single clock read.
    calls = 0

    def counting_clock() -> float:
        nonlocal calls
        calls += 1
        return 0.0

    monkeypatch.setattr(time, "monotonic", counting_clock)
    init_token_budgets()
    assert get_exhausted_budget_reason() is None
    record_token_usage(50)
    assert calls == 0

    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "200")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    get_settings.cache_clear()
    reset_token_budgets()

    assert get_exhausted_budget_reason() is None
    assert calls == 1

    reset_token_budgets()
    calls = 0
    record_token_usage(100)
    assert calls == 1
    assert (
        get_exhausted_budget_reason() is ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED
    )


def test_single_turn_crossing_both_caps_emits_all_four_threshold_records(
    monkeypatch: pytest.MonkeyPatch,
    structured_lines: list[str],
) -> None:
    # Test: Simultaneous 80% and 100% emission across both budgets in one call.
    # Situation: `daily=200` and `hourly=100` are both enabled, and one turn
    #   records 250 tokens.
    # Expectation: All four records (`daily_token_budget` warning/exhausted and
    #   `hourly_token_budget` warning/exhausted) emit in order.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "200")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    get_settings.cache_clear()

    record_token_usage(250)

    assert _parse_budget_records(structured_lines) == [
        ("daily_token_budget", 2, BudgetEventState.WARNING, 250, 200, 86400),
        ("daily_token_budget", 2, BudgetEventState.EXHAUSTED, 250, 200, 86400),
        ("hourly_token_budget", 1, BudgetEventState.WARNING, 250, 100, 3600),
        ("hourly_token_budget", 1, BudgetEventState.EXHAUSTED, 250, 100, 3600),
    ]


def test_dual_budgets_prefer_daily_reason_and_recover_hourly_independently(
    monkeypatch: pytest.MonkeyPatch,
    structured_lines: list[str],
) -> None:
    # Test: Daily-before-hourly precedence, independent recovery, and reset.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is `"150"` and
    #   `HOURLY_TOKEN_BUDGET_PER_INSTANCE` is `"100"`. 100 tokens are recorded
    #   at `t=0.0`, time advances to `3600.0` (hourly clears while daily keeps
    #   100), 50 tokens are recorded (daily hits 150), and 50 more tokens are
    #   recorded (hourly also hits 100). Finally `reset_token_budgets()` runs.
    # Expectation: Hourly blocks alone at `t=0.0`, clears at `t=3600.0`, daily
    #   blocks at 150 and takes precedence over hourly when both are exhausted,
    #   both record types emit with their own schema version and window width,
    #   and `reset_token_budgets()` clears both windows.
    now = 0.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "150")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    get_settings.cache_clear()

    record_token_usage(100)
    assert (
        get_exhausted_budget_reason() is ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED
    )

    now = 3600.0  # hourly resets to 0; daily retains 100
    assert get_exhausted_budget_reason() is None

    record_token_usage(50)  # daily=150 (exhausted), hourly=50
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    record_token_usage(50)  # daily=200 (exhausted), hourly=100 (exhausted)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )
    assert _parse_budget_records(structured_lines) == [
        ("hourly_token_budget", 1, BudgetEventState.WARNING, 100, 100, 3600),
        ("hourly_token_budget", 1, BudgetEventState.EXHAUSTED, 100, 100, 3600),
        ("daily_token_budget", 2, BudgetEventState.WARNING, 150, 150, 86400),
        ("daily_token_budget", 2, BudgetEventState.EXHAUSTED, 150, 150, 86400),
        ("hourly_token_budget", 1, BudgetEventState.WARNING, 100, 100, 3600),
        ("hourly_token_budget", 1, BudgetEventState.EXHAUSTED, 100, 100, 3600),
    ]

    reset_token_budgets()
    assert get_exhausted_budget_reason() is None
    record_token_usage(99)
    assert get_exhausted_budget_reason() is None


@pytest.mark.parametrize(
    ("daily_raw", "hourly_raw"),
    [
        pytest.param(None, None, id="both-unset"),
        pytest.param("  ", "  ", id="both-blank"),
        pytest.param(None, "  ", id="unset-and-blank"),
    ],
)
def test_init_token_budgets_logs_info_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    daily_raw: str | None,
    hourly_raw: str | None,
) -> None:
    # Test: Startup `INFO` log and snapshot when both variables are disabled.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` and
    #   `HOURLY_TOKEN_BUDGET_PER_INSTANCE` are unset or blank when
    #   `init_token_budgets()` runs; later env vars are populated and the
    #   settings cache is cleared without calling `reset_token_budgets()`.
    # Expectation: One `INFO` log line names both variables as unset or blank
    #   and enforcement disabled, and the disabled snapshot stays in effect.
    if daily_raw is not None:
        monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, daily_raw)
    if hourly_raw is not None:
        monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, hourly_raw)
    get_settings.cache_clear()

    with caplog.at_level(logging.INFO, logger=token_budget.logger.name):
        init_token_budgets()

    (record,) = caplog.records
    assert record.levelname == "INFO"
    message = record.getMessage()
    assert DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV in message
    assert HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV in message
    assert "unset or blank" in message
    assert "disabled" in message

    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "10")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "10")
    get_settings.cache_clear()
    record_token_usage(500)
    assert get_exhausted_budget_reason() is None


@pytest.mark.parametrize(
    (
        "active_env",
        "blank_env",
        "limit_raw",
        "raised_raw",
        "window_text",
        "expected_reason",
    ),
    [
        pytest.param(
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            "500",
            "1000",
            "500 tokens per rolling 24-hour window",
            ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED,
            id="daily-only",
        ),
        pytest.param(
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            "100",
            "500",
            "100 tokens per rolling 1-hour window",
            ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED,
            id="hourly-only",
        ),
    ],
)
def test_init_token_budgets_initializes_and_logs_info_for_single_budget(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    active_env: str,
    blank_env: str,
    limit_raw: str,
    raised_raw: str,
    window_text: str,
    expected_reason: ErrorType,
) -> None:
    # Test: Startup snapshot and `INFO` log when only one cap is configured.
    # Situation: `active_env` is set to `limit_raw` while `blank_env` is blank.
    #   After `init_token_budgets()`, `active_env` is raised and `blank_env` is
    #   set to `"1"` with `get_settings.cache_clear()` (no reset).
    # Expectation: One `INFO` line reports `active_env` without naming
    #   `blank_env` (no `WARNING`), the unset window remains disabled, and
    #   `int(limit_raw)` tokens exhaust the cached startup singleton.
    monkeypatch.setenv(active_env, limit_raw)
    monkeypatch.setenv(blank_env, "  ")
    get_settings.cache_clear()

    with caplog.at_level(logging.INFO, logger=token_budget.logger.name):
        init_token_budgets()

    (record,) = caplog.records
    assert record.levelname == "INFO"
    message = record.getMessage()
    assert window_text in message
    assert active_env in message
    assert blank_env not in message

    # Mutate both env vars after startup without `reset_token_budgets()`.
    monkeypatch.setenv(active_env, raised_raw)
    monkeypatch.setenv(blank_env, "1")
    get_settings.cache_clear()
    record_token_usage(1)
    assert get_exhausted_budget_reason() is None
    record_token_usage(int(limit_raw) - 1)
    assert get_exhausted_budget_reason() is expected_reason


def test_init_token_budgets_logs_info_without_warning_when_hourly_below_daily(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Test: Startup initialization and `INFO` log when both caps are configured
    #   with `hourly < daily`.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is `"500"` and
    #   `HOURLY_TOKEN_BUDGET_PER_INSTANCE` is `"100"`. `init_token_budgets()`
    #   runs, then both env vars are raised without resetting singletons.
    # Expectation: Exactly one `INFO` log line names both limits and env vars
    #   with no `WARNING`, and both singletons keep their startup limits.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "500")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    get_settings.cache_clear()

    with caplog.at_level(logging.INFO, logger=token_budget.logger.name):
        init_token_budgets()

    (record,) = caplog.records
    assert record.levelname == "INFO"
    message = record.getMessage()
    assert "500 tokens per rolling 24-hour window" in message
    assert "100 tokens per rolling 1-hour window" in message
    assert DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV in message
    assert HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV in message

    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "2000")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "1000")
    get_settings.cache_clear()
    record_token_usage(100)
    assert (
        get_exhausted_budget_reason() is ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED
    )
    record_token_usage(400)
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )


@pytest.mark.parametrize(
    ("daily_raw", "hourly_raw", "turn_tokens", "expected_records"),
    [
        pytest.param(
            "500",
            "500",
            (400, 100),
            [
                (
                    "daily_token_budget",
                    2,
                    BudgetEventState.WARNING,
                    400,
                    500,
                    86400,
                ),
                (
                    "hourly_token_budget",
                    1,
                    BudgetEventState.WARNING,
                    400,
                    500,
                    3600,
                ),
                (
                    "daily_token_budget",
                    2,
                    BudgetEventState.EXHAUSTED,
                    500,
                    500,
                    86400,
                ),
                (
                    "hourly_token_budget",
                    1,
                    BudgetEventState.EXHAUSTED,
                    500,
                    500,
                    3600,
                ),
            ],
            id="equal",
        ),
        pytest.param(
            "500",
            "750",
            (500, 100, 150),
            [
                (
                    "daily_token_budget",
                    2,
                    BudgetEventState.WARNING,
                    500,
                    500,
                    86400,
                ),
                (
                    "daily_token_budget",
                    2,
                    BudgetEventState.EXHAUSTED,
                    500,
                    500,
                    86400,
                ),
                (
                    "hourly_token_budget",
                    1,
                    BudgetEventState.WARNING,
                    600,
                    750,
                    3600,
                ),
                (
                    "hourly_token_budget",
                    1,
                    BudgetEventState.EXHAUSTED,
                    750,
                    750,
                    3600,
                ),
            ],
            id="hourly-greater",
        ),
    ],
)
def test_init_token_budgets_warns_when_hourly_is_at_or_above_daily(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    structured_lines: list[str],
    daily_raw: str,
    hourly_raw: str,
    turn_tokens: tuple[int, ...],
    expected_records: list[_RecordEvent],
) -> None:
    # Test: Non-fatal startup `WARNING` and runtime semantics when
    #   `hourly >= daily`.
    # Situation: Both caps are configured with `hourly == daily` (`500`/`500`)
    #   or `hourly > daily` (`500`/`750`), `init_token_budgets()` runs, and
    #   turns (including in-flight overshoot past `daily`) cross both 80% and
    #   100% of `hourly`.
    # Expectation: Startup succeeds, logs one `INFO` summary and one `WARNING`
    #   naming both environment variables and their values and noting the
    #   hourly cap is shadowed by the daily cap; once `daily` is reached,
    #   `get_exhausted_budget_reason()` returns `DAILY_TOKEN_BUDGET_EXHAUSTED`
    #   (shadowing hourly refusal) while `hourly_token_budget` `warning` and
    #   `exhausted` records still emit with `schema_version=1` and
    #   `window_seconds=3600`.
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, daily_raw)
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, hourly_raw)
    get_settings.cache_clear()

    with caplog.at_level(logging.INFO, logger=token_budget.logger.name):
        init_token_budgets()

    info_record, warning_record = caplog.records
    assert info_record.levelname == "INFO"
    assert warning_record.levelname == "WARNING"
    warning_message = warning_record.getMessage()
    assert HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV in warning_message
    assert DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV in warning_message
    assert hourly_raw in warning_message
    assert daily_raw in warning_message
    assert "shadowed" in warning_message

    daily_limit = int(daily_raw)
    total_tokens = 0
    for tokens in turn_tokens:
        record_token_usage(tokens)
        total_tokens += tokens
        expected_reason = (
            ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
            if total_tokens >= daily_limit
            else None
        )
        assert get_exhausted_budget_reason() is expected_reason

    assert _parse_budget_records(structured_lines) == expected_records


def test_daily_lockout_check_still_advances_hourly_high_water_slot(
    monkeypatch: pytest.MonkeyPatch,
    structured_lines: list[str],
) -> None:
    # Test: Non-short-circuiting hourly slot advance during daily lockout.
    # Situation: `daily=200` and `hourly=100` are both exhausted at `t=0.0`
    #   (slot 0). `get_exhausted_budget_reason()` runs at `t=3600.0` (slot 60),
    #   where daily is still exhausted, then the clock skews backward to
    #   `t=3540.0` (slot 59) when an in-flight turn records 80 tokens.
    # Expectation: The check at `t=3600.0` returns
    #   `DAILY_TOKEN_BUDGET_EXHAUSTED` and still advances hourly to slot 60
    #   (expiring slot 0), so the backward-skewed write at `t=3540.0` clamps to
    #   slot 60 and emits `hourly_token_budget` `warning` for `80/100` (not
    #   suppressed inside slot 59 with stale `280/100`).
    now = 0.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "200")
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    get_settings.cache_clear()

    record_token_usage(200)
    structured_lines.clear()

    now = 3600.0
    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )

    now = 3540.0
    record_token_usage(80)
    assert _parse_budget_records(structured_lines) == [
        ("hourly_token_budget", 1, BudgetEventState.WARNING, 80, 100, 3600),
    ]

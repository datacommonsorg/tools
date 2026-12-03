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
"""In-memory per-instance rolling Gemini token budgets.

Tracks Gemini tokens consumed by one agent process over optional daily
(24-hour) and hourly (1-hour) monotonic rolling windows backed by fixed-size
ring buffers of 1-minute time slots, expiring old slots as time advances.
Shares a single `time.monotonic()` read across both windows per check and write
(checking daily before hourly) and emits `warning` (80%) and `exhausted` (100%)
structured telemetry events with independent per-window cooldowns.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import ClassVar

from narratives_agent.settings import (
    DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    get_settings,
)
from narratives_agent.telemetry import (
    ErrorType,
    Severity,
    StructuredRecord,
    write_structured_record,
)

logger = logging.getLogger(__name__)

# Percentage of the token budget at which the warning event fires.
WARNING_THRESHOLD_PERCENT = 80
_PERCENT_BASE = 100

_WINDOW_SLOT_SECONDS = 60
_DAILY_WINDOW_SLOT_COUNT = 1440
_DAILY_WINDOW_SECONDS = _DAILY_WINDOW_SLOT_COUNT * _WINDOW_SLOT_SECONDS
_HOURLY_WINDOW_SLOT_COUNT = 60
_HOURLY_WINDOW_SECONDS = _HOURLY_WINDOW_SLOT_COUNT * _WINDOW_SLOT_SECONDS

DAILY_TOKEN_BUDGET_EVENT = "daily_token_budget"
DAILY_TOKEN_BUDGET_SCHEMA_VERSION = 2
HOURLY_TOKEN_BUDGET_EVENT = "hourly_token_budget"
HOURLY_TOKEN_BUDGET_SCHEMA_VERSION = 1

type MonotonicClock = Callable[[], float]
# Called as (state, used_tokens, limit_tokens) when a threshold emits.
type ThresholdCallback = Callable[[BudgetEventState, int, int], None]


class BudgetEventState(StrEnum):
    """Threshold states reported by token budget telemetry records."""

    WARNING = "warning"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True, kw_only=True)
class _TokenBudgetRecord(StructuredRecord):
    """Shared fields, severity, and message derivation for budget records.

    Subclasses set `_label`, `event`, and `schema_version` while inheriting the
    `StructuredRecord` field declaration order (`severity`, `message`, `event`,
    `schema_version`, `state`, `used_tokens`, `limit_tokens`, `window_seconds`).
    """

    _label: ClassVar[str]

    severity: Severity = field(init=False)
    message: str = field(init=False)
    event: str = field(init=False)
    schema_version: int = field(init=False)
    state: BudgetEventState
    used_tokens: int
    limit_tokens: int
    window_seconds: int

    def __post_init__(self) -> None:
        """Sets `severity` and `message` from `state`."""
        is_exhausted = self.state == BudgetEventState.EXHAUSTED
        # A frozen dataclass rejects a plain assignment.
        object.__setattr__(
            self, "severity", "ERROR" if is_exhausted else "WARNING"
        )
        object.__setattr__(
            self, "message", f"{self._label} token budget {self.state}"
        )


@dataclass(frozen=True, kw_only=True)
class DailyTokenBudgetRecord(_TokenBudgetRecord):
    """Holds the `daily_token_budget` record for a budget threshold event.

    Callers cannot pass `severity`, `message`, `event`, or `schema_version`
    (`init=False`): `severity` and `message` are derived from `state`, while
    `event` and `schema_version` are fixed to `DAILY_TOKEN_BUDGET_EVENT` and
    `DAILY_TOKEN_BUDGET_SCHEMA_VERSION`.

    Attributes:
        state: Threshold state reached (`warning` or `exhausted`).
        used_tokens: Cumulative Gemini tokens recorded by this instance in the
            active rolling window.
        limit_tokens: Configured per-instance daily token cap.
        window_seconds: Configured rolling window duration in seconds
            (`86400`).
    """

    _label: ClassVar[str] = "daily"
    event: str = field(default=DAILY_TOKEN_BUDGET_EVENT, init=False)
    schema_version: int = field(
        default=DAILY_TOKEN_BUDGET_SCHEMA_VERSION, init=False
    )


@dataclass(frozen=True, kw_only=True)
class HourlyTokenBudgetRecord(_TokenBudgetRecord):
    """Holds the `hourly_token_budget` record for a budget threshold event.

    Callers cannot pass `severity`, `message`, `event`, or `schema_version`
    (`init=False`): `severity` and `message` are derived from `state`, while
    `event` and `schema_version` are fixed to `HOURLY_TOKEN_BUDGET_EVENT` and
    `HOURLY_TOKEN_BUDGET_SCHEMA_VERSION`.

    Attributes:
        state: Threshold state reached (`warning` or `exhausted`).
        used_tokens: Cumulative Gemini tokens recorded by this instance in the
            active rolling window.
        limit_tokens: Configured per-instance hourly token cap.
        window_seconds: Configured rolling window duration in seconds (`3600`).
    """

    _label: ClassVar[str] = "hourly"
    event: str = field(default=HOURLY_TOKEN_BUDGET_EVENT, init=False)
    schema_version: int = field(
        default=HOURLY_TOKEN_BUDGET_SCHEMA_VERSION, init=False
    )


class RollingTokenBudget:
    """Enforces a single-process Gemini token cap over a rolling ring buffer.

    The ring buffer holds the current partial slot plus `slot_count - 1` prior
    completed slots, covering `[window_seconds - slot_seconds, window_seconds)`
    where `window_seconds = slot_count * slot_seconds` (for example,
    `[23h59m, 24h00m)` for `1440 * 60s`). Intended for single-process asyncio
    servers (one Uvicorn worker per pod); counters and cooldowns live in
    process memory, so a pod restart resets both the rolling window and
    threshold cooldown timers to zero.

    Uses a monotonic clock by default and ignores backward clock skew without
    resetting counters. Warning (80%) and exhausted (100%) threshold callbacks
    are debounced independently using a `slot_count`-slot cooldown, so each
    state re-arms in lockstep with the expiration of the slot that emitted it.
    Callbacks fire only inside `record()` for positive token counts, never
    inside `is_exhausted()`, so continuous exhaustion across a cooldown
    boundary does not re-emit until capacity frees and a new turn records
    tokens.
    """

    def __init__(
        self,
        limit_tokens: int,
        *,
        slot_count: int,
        slot_seconds: int,
        clock: MonotonicClock = time.monotonic,
        now: float | None = None,
        on_threshold: ThresholdCallback | None = None,
    ) -> None:
        """Initializes an empty rolling token budget.

        Args:
            limit_tokens: Maximum total Gemini tokens allowed per window.
            slot_count: Number of slots in the ring buffer.
            slot_seconds: Width of each slot in seconds.
            clock: Zero-argument monotonic clock returning seconds as `float`.
            now: Optional initial monotonic timestamp in seconds. When `None`,
                reads from `clock`.
            on_threshold: Optional callback invoked as
                `(state, used_tokens, limit_tokens)` when usage is at or above
                a threshold outside its cooldown window. Must not raise.

        Raises:
            ValueError: Any of `limit_tokens`, `slot_count`, or `slot_seconds`
                is not positive.
        """
        if limit_tokens <= 0:
            raise ValueError("limit_tokens must be positive")
        if slot_count <= 0:
            raise ValueError("slot_count must be positive")
        if slot_seconds <= 0:
            raise ValueError("slot_seconds must be positive")
        self._limit_tokens = limit_tokens
        self._slot_count = slot_count
        self._slot_seconds = slot_seconds
        self._clock = clock
        self._on_threshold = on_threshold
        self._slots: list[int] = [0] * slot_count
        self._used_tokens = 0
        self._last_slot = int((clock() if now is None else now) // slot_seconds)
        self._last_warning_slot: int | None = None
        self._last_exhausted_slot: int | None = None

    @property
    def limit_tokens(self) -> int:
        """Returns the configured token cap for the rolling window."""
        return self._limit_tokens

    def _advance(self, now: float) -> int:
        """Expires aged-out slots and returns the active monotonic slot."""
        observed_slot = int(now // self._slot_seconds)
        elapsed_slots = observed_slot - self._last_slot
        # Clamp backward clock skew to the high-water slot without resetting.
        if elapsed_slots <= 0:
            return self._last_slot
        if elapsed_slots >= self._slot_count:
            self._slots = [0] * self._slot_count
            self._used_tokens = 0
        else:
            for step in range(1, elapsed_slots + 1):
                index = (self._last_slot + step) % self._slot_count
                self._used_tokens -= self._slots[index]
                self._slots[index] = 0
        self._last_slot = observed_slot
        return observed_slot

    def _is_cooldown_elapsed(
        self, last_emitted_slot: int | None, current_slot: int
    ) -> bool:
        """Returns whether a threshold state may emit in `current_slot`."""
        return (
            last_emitted_slot is None
            or current_slot - last_emitted_slot >= self._slot_count
        )

    def _emit_thresholds(self, current_slot: int) -> None:
        """Notifies `on_threshold` when usage is at or above a threshold."""
        if self._on_threshold is None:
            return
        if (
            self._is_cooldown_elapsed(self._last_warning_slot, current_slot)
            and self._used_tokens * _PERCENT_BASE
            >= self._limit_tokens * WARNING_THRESHOLD_PERCENT
        ):
            self._last_warning_slot = current_slot
            self._on_threshold(
                BudgetEventState.WARNING,
                self._used_tokens,
                self._limit_tokens,
            )
        if (
            self._is_cooldown_elapsed(self._last_exhausted_slot, current_slot)
            and self._used_tokens >= self._limit_tokens
        ):
            self._last_exhausted_slot = current_slot
            self._on_threshold(
                BudgetEventState.EXHAUSTED,
                self._used_tokens,
                self._limit_tokens,
            )

    def is_exhausted(self, *, now: float | None = None) -> bool:
        """Returns whether the active rolling window has reached its cap.

        Advances the ring buffer without invoking `on_threshold`.

        Args:
            now: Optional monotonic timestamp in seconds. When `None`, reads
                from the instance's `clock`.
        """
        self._advance(self._clock() if now is None else now)
        return self._used_tokens >= self._limit_tokens

    def record(self, tokens: int, *, now: float | None = None) -> None:
        """Adds `tokens` spent by one turn and emits debounced threshold events.

        Non-positive values are ignored. When cumulative window usage is at or
        above the warning (80%) or exhausted (100%) threshold after recording
        positive tokens, invokes `on_threshold` at most once per `slot_count`
        slots for each state independently. Threshold callbacks fire only here
        (not inside `is_exhausted()`), so continuous exhaustion across a
        cooldown boundary does not re-emit until capacity frees and a new turn
        records tokens.

        Args:
            tokens: Total Gemini tokens consumed by the turn.
            now: Optional monotonic timestamp in seconds. When `None`, reads
                from the instance's `clock`.
        """
        if tokens <= 0:
            return
        current_slot = self._advance(self._clock() if now is None else now)
        self._slots[current_slot % self._slot_count] += tokens
        self._used_tokens += tokens
        self._emit_thresholds(current_slot)


def _emit_daily_threshold(
    state: BudgetEventState, used_tokens: int, limit_tokens: int
) -> None:
    """Writes a structured `daily_token_budget` threshold record."""
    write_structured_record(
        DailyTokenBudgetRecord(
            state=state,
            used_tokens=used_tokens,
            limit_tokens=limit_tokens,
            window_seconds=_DAILY_WINDOW_SECONDS,
        )
    )


def _emit_hourly_threshold(
    state: BudgetEventState, used_tokens: int, limit_tokens: int
) -> None:
    """Writes a structured `hourly_token_budget` threshold record."""
    write_structured_record(
        HourlyTokenBudgetRecord(
            state=state,
            used_tokens=used_tokens,
            limit_tokens=limit_tokens,
            window_seconds=_HOURLY_WINDOW_SECONDS,
        )
    )


@dataclass
class _BudgetState:
    """Holds the process-wide daily and hourly token budget snapshot."""

    initialized: bool = False
    daily: RollingTokenBudget | None = None
    hourly: RollingTokenBudget | None = None


_STATE = _BudgetState()


def _get_token_budgets() -> tuple[
    RollingTokenBudget | None, RollingTokenBudget | None, float | None
]:
    """Returns cached `(daily, hourly, init_now)` per-instance token budgets.

    Snapshots `DAILY_TOKEN_BUDGET_PER_INSTANCE` and
    `HOURLY_TOKEN_BUDGET_PER_INSTANCE` once via `get_settings()` (until
    `reset_token_budgets()`), using a single `time.monotonic()` read across
    both windows when at least one cap is set so both start on the same slot.
    Returns that timestamp as `init_now` on the initializing call (and `None`
    otherwise, or when both caps are unset, avoiding any clock read).
    """
    if _STATE.initialized:
        return _STATE.daily, _STATE.hourly, None

    settings = get_settings()
    daily_limit = settings.daily_token_budget_per_instance
    hourly_limit = settings.hourly_token_budget_per_instance
    daily: RollingTokenBudget | None = None
    hourly: RollingTokenBudget | None = None
    init_now: float | None = None
    if daily_limit is not None or hourly_limit is not None:
        init_now = time.monotonic()
        # Facade calls pass explicit `now=`; pass `time.monotonic` defensively
        # so any future internal call omitting `now=` uses the current binding.
        if daily_limit is not None:
            daily = RollingTokenBudget(
                daily_limit,
                slot_count=_DAILY_WINDOW_SLOT_COUNT,
                slot_seconds=_WINDOW_SLOT_SECONDS,
                clock=time.monotonic,
                now=init_now,
                on_threshold=_emit_daily_threshold,
            )
        if hourly_limit is not None:
            hourly = RollingTokenBudget(
                hourly_limit,
                slot_count=_HOURLY_WINDOW_SLOT_COUNT,
                slot_seconds=_WINDOW_SLOT_SECONDS,
                clock=time.monotonic,
                now=init_now,
                on_threshold=_emit_hourly_threshold,
            )

    _STATE.daily = daily
    _STATE.hourly = hourly
    _STATE.initialized = True
    return daily, hourly, init_now


def _get_active_budgets_with_now() -> (
    tuple[RollingTokenBudget | None, RollingTokenBudget | None, float] | None
):
    """Returns `(daily, hourly, now)` when at least one cap is active.

    Reuses the initializing `time.monotonic()` reading on a cold lazy call so
    both windows share a single clock read per facade call, and returns `None`
    without reading the clock when both caps are unset.
    """
    daily, hourly, init_now = _get_token_budgets()
    if daily is None and hourly is None:
        return None
    now = time.monotonic() if init_now is None else init_now
    return daily, hourly, now


def init_token_budgets() -> None:
    """Initializes configured token budgets and logs their status at startup.

    Emits a non-fatal `WARNING` when both caps are configured and the hourly
    cap is greater than or equal to the daily cap.
    """
    daily, hourly, _ = _get_token_budgets()
    if daily is None and hourly is None:
        logger.info(
            "%s and %s are unset or blank; per-instance token-budget "
            "enforcement is disabled.",
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
        )
        return
    if daily is not None and hourly is not None:
        logger.info(
            "Per-instance Gemini token budgets enabled: %d tokens per rolling "
            "24-hour window (%s); %d tokens per rolling 1-hour window (%s).",
            daily.limit_tokens,
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            hourly.limit_tokens,
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
        )
        if hourly.limit_tokens >= daily.limit_tokens:
            logger.warning(
                "%s (%d) is greater than or equal to %s (%d); the hourly cap "
                "is shadowed by the daily cap for pre-turn refusal (hourly "
                "threshold telemetry still emits).",
                HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
                hourly.limit_tokens,
                DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
                daily.limit_tokens,
            )
        return
    if daily is not None:
        logger.info(
            "Per-instance daily Gemini token budget enabled: %d tokens per "
            "rolling 24-hour window (%s).",
            daily.limit_tokens,
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
        )
        return
    if hourly is not None:
        logger.info(
            "Per-instance hourly Gemini token budget enabled: %d tokens per "
            "rolling 1-hour window (%s).",
            hourly.limit_tokens,
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
        )


def get_exhausted_budget_reason() -> ErrorType | None:
    """Returns the error reason for an exhausted token budget, or `None`.

    Reads `time.monotonic()` once when at least one budget is configured and
    advances both active windows with that same timestamp so neither window's
    high-water slot lags behind the other and hourly usage never exceeds daily
    usage.

    Returns:
        `ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED` when the daily token cap is
        reached (checked before hourly),
        `ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED` when only the hourly token
        cap is reached, or `None` when token-budget enforcement is disabled or
        usage is below all configured caps.
    """
    active = _get_active_budgets_with_now()
    if active is None:
        return None
    daily, hourly, now = active
    daily_exhausted = daily is not None and daily.is_exhausted(now=now)
    hourly_exhausted = hourly is not None and hourly.is_exhausted(now=now)
    if daily_exhausted:
        return ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    if hourly_exhausted:
        return ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED
    return None


def record_token_usage(tokens: int) -> None:
    """Records `tokens` spent by one turn against all active token budgets.

    Does nothing when `tokens <= 0` or when no token budget is configured.
    Reads `time.monotonic()` once so daily and hourly windows record into
    aligned slots at the same instant.

    Args:
        tokens: Total Gemini tokens consumed by the turn.
    """
    if tokens <= 0:
        return
    active = _get_active_budgets_with_now()
    if active is None:
        return
    daily, hourly, now = active
    if daily is not None:
        daily.record(tokens, now=now)
    if hourly is not None:
        hourly.record(tokens, now=now)


def reset_token_budgets() -> None:
    """Clears cached token budgets (for testing)."""
    _STATE.initialized = False
    _STATE.daily = None
    _STATE.hourly = None


__all__ = [
    "DAILY_TOKEN_BUDGET_EVENT",
    "DAILY_TOKEN_BUDGET_SCHEMA_VERSION",
    "HOURLY_TOKEN_BUDGET_EVENT",
    "HOURLY_TOKEN_BUDGET_SCHEMA_VERSION",
    "WARNING_THRESHOLD_PERCENT",
    "BudgetEventState",
    "DailyTokenBudgetRecord",
    "HourlyTokenBudgetRecord",
    "MonotonicClock",
    "RollingTokenBudget",
    "ThresholdCallback",
    "get_exhausted_budget_reason",
    "init_token_budgets",
    "record_token_usage",
    "reset_token_budgets",
]

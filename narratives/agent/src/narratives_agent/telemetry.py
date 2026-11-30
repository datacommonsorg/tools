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
"""Content-free operational telemetry for the chat pipeline.

This module records what the Architecture document's telemetry contract
(section 4.5) allows and nothing else: per-phase spans and durations, token
counts, MCP tool-loop iteration counts, tool names, and the terminal state of
each turn. It never records prompts, responses, tool arguments, raw MCP
payloads, user identifiers, or client IP addresses. The identifiers that it
records are the turn ID and the conversation ID, which the server creates
from random bytes, and the Data Commons identifiers in the `chat_turn`
record. The server takes each of those from a fetched table that returned
rows.

This module writes two streams of output, each formatted as one JSON object
per line on stdout so Cloud Logging parses every line as a structured entry.
The first stream consists of OpenTelemetry spans from the FastAPI, httpx, and
google-genai instrumentations and from `TurnTelemetry`. Spans are serialized by
`format_span`, which keeps only allowlisted attribute keys so that an
instrumentation that records a URL, a client address, or message text cannot
leak it regardless of its own configuration. The second stream consists of
structured JSON records written to stdout: `chat_turn` and
`transcript_rejected` records (frozen dataclasses extending `StructuredRecord`
and serialized by `serialize_record_json`), and daily token budget threshold
transitions (`record_budget_event`).

Content capture on the google-genai instrumentation is also switched off at
its source by `configure_telemetry`, so message text is never collected in
the first place.
"""

import json
import logging
import os
import re
import sys
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, get_args

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.google_genai import (
    GoogleGenAiSdkInstrumentor,
)
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import StatusCode
from opentelemetry.util.genai.environment_variables import (
    OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT,
    OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK,
    OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT,
)
from opentelemetry.util.types import AnyValue

from narratives_agent.analytics.metrics import ScriptName
from narratives_agent.config_model import GeminiRole
from narratives_agent.gemini.schemas import QueryPattern
from narratives_agent.json_value import JsonObject, json_safe

SERVICE_NAME = "narratives-agent"

# `TurnPhase` lists the phases of a turn. The agent loop starts them in this
# order.
type TurnPhase = Literal[
    "classify", "discovery", "processing", "synthesis", "finalize", "follow_ups"
]
TURN_PHASES: tuple[TurnPhase, ...] = get_args(TurnPhase.__value__)

# `NESTED_PHASES` maps each phase that runs inside another phase to the phase
# around it. The time of a nested phase is also counted in the phase around
# it, so a sum of phase durations must leave the nested phases out.
NESTED_PHASES: Mapping[TurnPhase, TurnPhase] = MappingProxyType(
    {"processing": "discovery"}
)

# `ToolName` lists the names under which a turn counts a tool call: the three
# MCP discovery tools, the three fetch functions and the two terminal
# functions that the server runs itself, and `unknown` for a name that the
# server did not declare to the model. The discovery loop defines the tools
# and the functions, and this module cannot import it, so a test in
# `workflows/mcp_loop_test.py` compares this list with the loop's names.
type ToolName = Literal[
    "search_indicators",
    "search_child_indicators",
    "get_variable_metadata",
    "fetch_observations",
    "fetch_child_observations",
    "fetch_multi_entity_observations",
    "submit_specification",
    "report_unavailable",
    "unknown",
]
TOOL_NAMES: frozenset[ToolName] = frozenset(get_args(ToolName.__value__))

# `ToolActor` says who made a tool call. The value is `model` when the model
# asked for the call, and `server` when the server made the call on its own.
type ToolActor = Literal["model", "server"]

# `MAX_RECORD_LINE_BYTES` is the size that one structured line must stay
# under. Container runtimes split a stdout line at 16 KiB, and Cloud Logging
# cannot parse a split line as one JSON entry.
MAX_RECORD_LINE_BYTES = 14 * 1024

# Vertex AI traffic tier codes (such as `ON_DEMAND` or
# `PROVISIONED_THROUGHPUT`) are uppercase ASCII enum tokens bounded in length
# so untrusted upstream strings cannot enter structured logs.
MAX_TRAFFIC_TYPE_CHARS = 64
_TRAFFIC_TYPE_PATTERN = re.compile(
    rf"^[A-Z][A-Z0-9_]{{0,{MAX_TRAFFIC_TYPE_CHARS - 1}}}$"
)
_UNSPECIFIED_TRAFFIC_TYPE = "TRAFFIC_TYPE_UNSPECIFIED"


def normalize_traffic_type(value: str | None) -> str | None:
    """Normalizes and validates a Vertex AI traffic tier string.

    Args:
        value: The raw traffic tier string, or `None`.

    Returns:
        The stripped uppercase ASCII enum token when valid and specified, or
        `None` when `value` is `None`, contains non-ASCII characters, is empty,
        equals `TRAFFIC_TYPE_UNSPECIFIED`, exceeds `MAX_TRAFFIC_TYPE_CHARS`, or
        is not an uppercase ASCII identifier starting with a letter and
        containing only letters, digits, and underscores.
    """
    if value is None or not value.isascii():
        return None
    normalized = value.strip().upper()
    if (
        normalized == _UNSPECIFIED_TRAFFIC_TYPE
        or len(normalized) > MAX_TRAFFIC_TYPE_CHARS
        or _TRAFFIC_TYPE_PATTERN.fullmatch(normalized) is None
    ):
        return None
    return normalized


type Severity = Literal["INFO", "WARNING", "ERROR"]


class TerminalState(StrEnum):
    """Terminal states a chat turn can reach."""

    COMPLETE = "complete"
    ERROR = "error"
    REFUSED = "refused"
    CANCELED = "canceled"


class TitleOutcome(StrEnum):
    """Whether a turn's answer carried a title, and why not when it did not.

    `NOT_REQUESTED` covers every turn that never asked the synthesis model
    for a title: turns without data, clarifications, refusals, and turns that
    ended before the synthesis stream opened. `OMITTED` is a turn with data
    whose model wrote no usable title line. Read `EMITTED` and `OMITTED` only
    on turns that end `complete`: a synthesis that fails part-way records the
    outcome reached when it stopped.
    """

    EMITTED = "emitted"
    OMITTED = "omitted"
    NOT_REQUESTED = "not_requested"


class ErrorType(StrEnum):
    """Machine-readable reason codes for turns that end in an error frame."""

    CHAT_DISABLED = "chat_disabled"
    CLASSIFIER_UNAVAILABLE = "classifier_unavailable"
    CONFIG_MISSING = "config_missing"
    DAILY_TOKEN_BUDGET_EXHAUSTED = "daily_token_budget_exhausted"
    INTERNAL_ERROR = "internal_error"
    MCP_EMPTY_RESPONSE = "mcp_empty_response"
    MCP_MODEL_ERROR = "mcp_model_error"
    MCP_TIMEOUT = "mcp_timeout"
    MCP_TRANSPORT_ERROR = "mcp_transport_error"
    MCP_UNAVAILABLE = "mcp_unavailable"
    MODEL_ARMOR_UNAVAILABLE = "model_armor_unavailable"
    SYNTHESIS_EMPTY = "synthesis_empty"
    SYNTHESIS_ERROR = "synthesis_error"
    SYNTHESIS_STREAM_ERROR = "synthesis_stream_error"


class BudgetEventState(StrEnum):
    """Threshold states reported by `daily_token_budget` telemetry records."""

    WARNING = "warning"
    EXHAUSTED = "exhausted"


# `_ALLOWED_SPAN_ATTRIBUTES` lists the span attributes permitted to leave the
# process. `format_span` drops all other attributes, including URLs, query
# strings, client and peer addresses, user agents, and any message or tool
# content recorded by an instrumentation.
_ALLOWED_SPAN_ATTRIBUTES = frozenset(
    {
        "error.type",
        "gen_ai.operation.name",
        "gen_ai.provider.name",
        "gen_ai.request.model",
        "gen_ai.response.finish_reasons",
        "gen_ai.response.model",
        "gen_ai.system",
        "gen_ai.usage.cache_read.input_tokens",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "gen_ai.usage.reasoning.output_tokens",
        "http.method",
        "http.request.method",
        "http.response.status_code",
        "http.route",
        "http.status_code",
    }
)
# Attributes set directly by this module use this prefix and are content-free
# by construction.
_OWN_ATTRIBUTE_PREFIX = "narratives."

# Span timestamps are in nanoseconds; durations are reported in milliseconds.
_NANOSECONDS_PER_MILLISECOND = 1_000_000
_MILLISECONDS_PER_SECOND = 1000

_tracer = trace.get_tracer(__name__)
_logger = logging.getLogger(__name__)

# `_turn_logger` writes each structured record as a bare JSON line. A formatter
# that prepends a timestamp or level would make Cloud Logging treat the line as
# plain text, so this logger has its own handler and does not propagate to the
# root logger's formatter.
_turn_logger = logging.getLogger(f"{__name__}.turns")
_turn_logger.propagate = False

# `GoogleGenAiSdkInstrumentor` is a singleton whose constructor discards the
# state `uninstrument` needs, so the process constructs it exactly once.
_genai_instrumentor = GoogleGenAiSdkInstrumentor()

# `configure_telemetry` installs a global tracer provider and global
# instrumentation, which must happen once per process. The provider is kept
# here so that `flush_telemetry` can reach it at shutdown.
_configured: dict[str, TracerProvider] = {}

# `_FLUSH_TIMEOUT_MILLIS` limits how long shutdown waits for buffered spans to
# be written. Cloud Run allows 10 seconds between SIGTERM and SIGKILL, and the
# rest of shutdown also needs part of that time.
_FLUSH_TIMEOUT_MILLIS = 5000


def _filter_span_attributes(span: ReadableSpan) -> Mapping[str, AnyValue]:
    """Filters `span` attributes to the content-free allowlist.

    Args:
        span: The finished OpenTelemetry span to inspect.

    Returns:
        A mapping of allowlisted attribute keys to their values.
    """
    return {
        key: value
        for key, value in (span.attributes or {}).items()
        if key in _ALLOWED_SPAN_ATTRIBUTES
        or key.startswith(_OWN_ATTRIBUTE_PREFIX)
    }


def format_span(span: ReadableSpan) -> str:
    """Serializes `span` as one content-free JSON line.

    Span events are omitted entirely, because the google-genai
    instrumentation can attach message content to them.

    Args:
        span: The finished OpenTelemetry span to serialize.

    Returns:
        A newline-terminated JSON line with the span metadata and allowlisted
        attributes.
    """
    context = span.get_span_context()
    start = span.start_time or 0
    end = span.end_time or start
    record = {
        "severity": "ERROR"
        if span.status.status_code.name == "ERROR"
        else "INFO",
        "message": f"span {span.name}",
        "span_name": span.name,
        "trace_id": f"{context.trace_id:032x}" if context else "",
        "span_id": f"{context.span_id:016x}" if context else "",
        "parent_span_id": f"{span.parent.span_id:016x}" if span.parent else "",
        "duration_ms": round((end - start) / _NANOSECONDS_PER_MILLISECOND, 2),
        "status": span.status.status_code.name,
        "attributes": _filter_span_attributes(span),
    }
    return json.dumps(record, default=str) + "\n"


def _write_stdout_line(line: str) -> None:
    """Writes `line` to the current `sys.stdout`.

    `sys.stdout` is looked up on every write rather than bound once, because
    the span exporter runs on a background thread for the life of the
    process and the stream it was handed may since have been replaced (as a
    test runner does) or closed.

    Args:
        line: The text line to write and flush to stdout.
    """
    sys.stdout.write(line)
    sys.stdout.flush()


class _StdoutSpanExporter(SpanExporter):
    """Exports spans to stdout as content-free JSON lines."""

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Writes one `format_span` line per span.

        Args:
            spans: The finished spans to export.

        Returns:
            `SpanExportResult.SUCCESS` after writing every span.
        """
        for span in spans:
            _write_stdout_line(format_span(span))
        return SpanExportResult.SUCCESS


class _StdoutLineHandler(logging.Handler):
    """Writes each log record's bare message as one stdout line."""

    def emit(self, record: logging.LogRecord) -> None:
        """Writes the record's message followed by a newline.

        Args:
            record: The log record to write.
        """
        try:
            _write_stdout_line(record.getMessage() + "\n")
        # A logging handler must not propagate exceptions to the caller; this
        # mirrors `logging.StreamHandler.emit`.
        except Exception:
            self.handleError(record)


@dataclass(frozen=True, kw_only=True)
class StructuredRecord:
    """Holds the four keys that every structured record starts with.

    A structured record is one event that the server writes to stdout as a
    JSON line, such as the `chat_turn` record of a turn. Each event defines
    a frozen dataclass that extends this class and adds its own fields.
    Cloud Logging reads `severity` and `message` as the level and the text
    of the log entry.

    Attributes:
        severity: The Cloud Logging severity of the entry.
        message: A short description of the event, which the server composes
            from fixed text and codes.
        event: The name of the event, which identifies the record's schema.
        schema_version: The version of that schema.
    """

    severity: Severity
    message: str
    event: str
    schema_version: int


def serialize_record_json(value: object) -> str:
    """Returns a structured record, or a part of one, as compact JSON.

    This function is the only place that serializes a structured record, so
    a caller that measures a record or one of its parts with it gets the
    size that `write_structured_record` writes. The keys of a dataclass are
    its fields, in declaration order. The function writes a number that is
    not finite as `null`, because JSON cannot represent it.

    Args:
        value: The record, or a value that a field of a record holds.

    Returns:
        The JSON text, without whitespace between its tokens.

    Raises:
        TypeError: If `value` holds a value that JSON cannot represent.
    """
    return json.dumps(json_safe(value), separators=(",", ":"), allow_nan=False)


def write_structured_record(record: StructuredRecord) -> None:
    """Writes `record` to stdout as one line of compact JSON.

    The line is the text that `serialize_record_json` returns for `record`.
    When the line exceeds `MAX_RECORD_LINE_BYTES`, the function logs a
    warning on the module logger and still writes the line.

    Args:
        record: The record to write.

    Raises:
        TypeError: If a field of `record` holds a value that JSON cannot
            represent.
    """
    line = serialize_record_json(record)
    line_bytes = len(line.encode("utf-8"))
    if line_bytes > MAX_RECORD_LINE_BYTES:
        _logger.warning(
            "Structured record %s is %d bytes, over %d bytes",
            record.event,
            line_bytes,
            MAX_RECORD_LINE_BYTES,
        )
    _turn_logger.info(line)


def _disable_genai_content_capture() -> None:
    """Forces the google-genai instrumentation to record no message content.

    The variables are overwritten rather than defaulted, so a deployment
    cannot opt into content capture through its environment. A completion
    hook also enables content capture, so any configured hook is removed.
    """
    os.environ[OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT] = (
        "NO_CONTENT"
    )
    os.environ[OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT] = "false"
    os.environ.pop(OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK, None)


def configure_telemetry() -> None:
    """Installs the tracer provider and the httpx and google-genai hooks.

    This function is idempotent; only the first call has an effect.
    """
    if "provider" in _configured:
        return
    _disable_genai_content_capture()

    _turn_logger.addHandler(_StdoutLineHandler())
    _turn_logger.setLevel(logging.INFO)

    provider = TracerProvider(
        resource=Resource.create({"service.name": SERVICE_NAME})
    )
    provider.add_span_processor(BatchSpanProcessor(_StdoutSpanExporter()))
    trace.set_tracer_provider(provider)
    _configured["provider"] = provider
    # The httpx instrumentation covers the google-genai SDK's transport. The
    # MCP client uses `httpx2`, which it does not patch; its latency is
    # captured by the phase spans instead.
    HTTPXClientInstrumentor().instrument()
    _genai_instrumentor.instrument()


def flush_telemetry() -> None:
    """Writes any spans still waiting in the batch processor.

    The batch processor writes spans every few seconds, so the spans of the
    last turn before an instance shuts down may not have been written yet.
    The application calls this function at shutdown. It does nothing if
    `configure_telemetry` has not run.
    """
    provider = _configured.get("provider")
    if provider is not None:
        provider.force_flush(_FLUSH_TIMEOUT_MILLIS)


def instrument_app(
    app: FastAPI, tracer_provider: trace.TracerProvider | None = None
) -> None:
    """Adds one request span per HTTP request to `app`.

    This function must run before the application starts because it installs
    middleware. Per-message ASGI `send` and `receive` spans are excluded
    because a streamed chat turn sends one message per SSE frame and
    heartbeat, which would generate hundreds of redundant spans per turn.

    Args:
        app: The application to instrument.
        tracer_provider: The provider that receives the spans, or the global
            provider when `None`.
    """
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=tracer_provider,
        exclude_spans=["send", "receive"],
    )


@dataclass(frozen=True)
class TokenCounts:
    """Holds the token counts of one Gemini call.

    `prompt` already includes `cached_content`. `total` is forwarded verbatim
    from Gemini rather than computed by the server, and as reported by Gemini
    it equals `prompt + candidates + thoughts + tool_use_prompt`.

    Attributes:
        prompt: The input prompt token count, including cached tokens.
        candidates: The candidate output token count.
        thoughts: The reasoning thought token count.
        total: The total token count reported for the call.
        cached_content: The portion of `prompt` served from cache.
        tool_use_prompt: The token count for tool-use prompts.
    """

    prompt: int
    candidates: int
    thoughts: int
    total: int
    cached_content: int = 0
    tool_use_prompt: int = 0


@dataclass(frozen=True)
class TokenCallRecord:
    """Holds the token counts and attribution of one Gemini call.

    Attributes:
        role: The role that the call ran in.
        model: The model name that answered the call.
        round_number: 1-based discovery round number, or `None` for non-round
            calls.
        counts: The token counts reported for the call.
        traffic_type: The normalized Vertex AI request traffic tier (for
            example, `"ON_DEMAND"`), or `None` when unavailable or
            unspecified.
    """

    role: GeminiRole
    model: str
    round_number: int | None
    counts: TokenCounts
    traffic_type: str | None = None

    def __post_init__(self) -> None:
        """Normalizes `traffic_type` on direct construction."""
        # A frozen dataclass rejects a plain assignment.
        object.__setattr__(
            self, "traffic_type", normalize_traffic_type(self.traffic_type)
        )


@dataclass
class TokenUsage:
    """Accumulates Gemini token counts across all model calls in a turn.

    Attributes:
        prompt_token_count: Total input prompt tokens across the turn,
            including cached tokens.
        cached_content_token_count: Total prompt tokens served from cache
            across the turn.
        candidates_token_count: Total candidate output tokens across the turn.
        thoughts_token_count: Total reasoning thought tokens across the turn.
        tool_use_prompt_token_count: Total tool-use prompt tokens across the
            turn.
        total_token_count: Total tokens reported across the turn.
        interrupted_stream_calls: The number of streamed calls that stopped
            before their end and before any token counts had arrived. Gemini
            may bill such a call, and the totals do not include it.
        calls: The list of per-call token records for attributed calls.
    """

    prompt_token_count: int = 0
    cached_content_token_count: int = 0
    candidates_token_count: int = 0
    thoughts_token_count: int = 0
    tool_use_prompt_token_count: int = 0
    total_token_count: int = 0
    interrupted_stream_calls: int = 0
    calls: list[TokenCallRecord] = field(default_factory=list)

    def add(
        self,
        counts: TokenCounts | None,
        *,
        role: GeminiRole | None = None,
        model: str = "",
        round_number: int | None = None,
        traffic_type: str | None = None,
    ) -> None:
        """Adds one call's token counts to the totals.

        Does nothing when `counts` is `None`. When the call has a role and a
        model name, a `TokenCallRecord` is appended to `calls`.

        Args:
            counts: The token counts from one Gemini call, or `None` when the
                call did not report usage metadata.
            role: The role that the call ran in, or `None` for a call that
                only adds to the totals.
            model: Optional model name answering the call.
            round_number: Optional 1-based discovery round number.
            traffic_type: Optional Vertex AI request traffic tier, normalized
                before storage.
        """
        if counts is None:
            return
        self.prompt_token_count += counts.prompt
        self.cached_content_token_count += counts.cached_content
        self.candidates_token_count += counts.candidates
        self.thoughts_token_count += counts.thoughts
        self.tool_use_prompt_token_count += counts.tool_use_prompt
        self.total_token_count += counts.total
        if role is not None and model:
            self.calls.append(
                TokenCallRecord(
                    role=role,
                    model=model,
                    round_number=round_number,
                    counts=counts,
                    traffic_type=traffic_type,
                )
            )

    def record_interrupted_stream(self) -> None:
        """Counts one streamed call that stopped before its token counts."""
        self.interrupted_stream_calls += 1


def compute_elapsed_ms(start: float) -> float:
    """Computes the milliseconds elapsed since a `time.monotonic()` timestamp.

    Args:
        start: The monotonic start timestamp in seconds.

    Returns:
        The elapsed duration in milliseconds, rounded to two decimal places.
    """
    return round((time.monotonic() - start) * _MILLISECONDS_PER_SECOND, 2)


@dataclass
class TurnTelemetry:
    """Collects the operational record of one chat turn.

    `turn_id` is a server-minted correlation ID scoped to this turn. It is
    never accepted from the client and never reused across turns.

    Phase spans are parented to the turn span explicitly instead of being
    made current so that the span tree does not depend on which task or
    context executes a phase; attaching a context in one task and detaching
    it in another raises a ValueError.

    Attributes:
        turn_id: Server-minted correlation ID for the turn.
        tokens: Accumulated Gemini token counts for the turn.
        tool_calls: The number of MCP tool and server function calls, for
            each pair of a tool name and the actor that made the call.
        mcp_iterations: Number of discovery loop iterations executed.
        phase_durations_ms: Total duration in milliseconds for each phase name.
        pattern: The analytical pattern assigned during the classify phase, or
            `None` when the turn was refused or ended before classification.
        scripts: The analytical script names executed by the turn's
            specification, in step order.
        tables_fetched: Number of observation tables fetched during the turn.
        total_rows_fetched: Total observation rows across all fetched tables.
        processing_retries: Number of rejected `submit_specification` attempts
            that returned to discovery for a retry.
        charts_emitted: Number of resolved chart blocks emitted during the turn.
        charts_rejected: Number of chart blocks dropped by the block splitter or
            chart resolver during the turn.
        title_outcome: Whether the synthesis phase emitted an answer title,
            the model omitted one the turn asked for, or the turn asked for
            none.
    """

    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    tokens: TokenUsage = field(default_factory=TokenUsage)
    tool_calls: Counter[tuple[ToolName, ToolActor]] = field(
        default_factory=Counter
    )
    mcp_iterations: int = 0
    phase_durations_ms: dict[TurnPhase, float] = field(default_factory=dict)
    # The analytical pattern assigned during the classify phase, or `None` when
    # the turn was refused or ended before classification.
    pattern: QueryPattern | None = None
    # The scripts the turn's specification ran, in step order, and the counts
    # of its fetches, processing retries, and charts.
    scripts: list[ScriptName] = field(default_factory=list)
    tables_fetched: int = 0
    total_rows_fetched: int = 0
    processing_retries: int = 0
    charts_emitted: int = 0
    charts_rejected: int = 0
    title_outcome: TitleOutcome = TitleOutcome.NOT_REQUESTED
    _duration_ms: float | None = field(default=None, init=False, repr=False)
    _start: float = field(default_factory=time.monotonic)
    _span: trace.Span = field(
        default_factory=lambda: _tracer.start_span("narratives.turn")
    )
    _finished: bool = False

    @contextmanager
    def phase(self, name: TurnPhase) -> Iterator[None]:
        """Records a span and a duration for one pipeline phase.

        Args:
            name: The phase to time (for example, `"discovery"` or
                `"processing"`).

        Yields:
            `None` while the phase body runs inside the phase span.
        """
        start = time.monotonic()
        span = _tracer.start_span(
            f"narratives.phase.{name}",
            context=trace.set_span_in_context(self._span),
        )
        try:
            yield
        finally:
            # A retried specification enters `processing` more than once, so
            # repeated phases accumulate into the phase's total duration.
            self.phase_durations_ms[name] = round(
                self.phase_durations_ms.get(name, 0.0)
                + compute_elapsed_ms(start),
                2,
            )
            span.end()

    def record_tool_call(self, tool: ToolName, actor: ToolActor) -> None:
        """Counts one MCP tool or server function call.

        Args:
            tool: The name of the tool or function, or `unknown` for a name
                that the server did not declare to the model.
            actor: Whether the model asked for the call or the server made
                it on its own.
        """
        self.tool_calls[(tool, actor)] += 1

    def elapsed_ms(self) -> float:
        """Returns elapsed turn milliseconds, matching duration_ms after finish.

        Returns:
            The finished turn duration if finish() has recorded it, or the
            elapsed time since turn start otherwise.
        """
        if self._duration_ms is not None:
            return self._duration_ms
        return compute_elapsed_ms(self._start)

    def finish(
        self, state: TerminalState, error_type: str | None = None
    ) -> None:
        """Ends the turn span and records the turn's duration.

        Only the first call has an effect, so the terminal state on the span
        is the one that the turn reached first. The span has
        `narratives.pattern` only when the classify phase assigned a pattern
        and the turn was not refused.

        Args:
            state: The terminal state the turn reached.
            error_type: A short machine-readable reason for `error` and
                `refused` states, such as `mcp_timeout` or `off_domain`. It
                must not contain user content.
        """
        if self._finished:
            return
        self._finished = True
        self._duration_ms = compute_elapsed_ms(self._start)
        tokens: dict[str, int] = {
            "prompt_token_count": self.tokens.prompt_token_count,
            "cached_content_token_count": (
                self.tokens.cached_content_token_count
            ),
            "candidates_token_count": self.tokens.candidates_token_count,
            "thoughts_token_count": self.tokens.thoughts_token_count,
            "tool_use_prompt_token_count": (
                self.tokens.tool_use_prompt_token_count
            ),
            "total_token_count": self.tokens.total_token_count,
            "interrupted_stream_calls": self.tokens.interrupted_stream_calls,
        }
        # The span does not have the turn ID. The span shares a trace ID with
        # the HTTP request span, and a load balancer log can hold that trace
        # ID next to the client's address. With the turn ID on the span,
        # someone could join a `chat_turn` record to a client address.
        attributes: Mapping[str, AnyValue] = {
            "narratives.terminal_state": state,
            "narratives.mcp_iterations": self.mcp_iterations,
            "narratives.tool_call_count": sum(self.tool_calls.values()),
            "narratives.tool_names": sorted(
                {tool for tool, _ in self.tool_calls}
            ),
            "narratives.scripts": list(self.scripts),
            "narratives.tables_fetched": self.tables_fetched,
            "narratives.total_rows_fetched": self.total_rows_fetched,
            "narratives.processing_retries": self.processing_retries,
            "narratives.charts_emitted": self.charts_emitted,
            "narratives.charts_rejected": self.charts_rejected,
            "narratives.title_outcome": self.title_outcome,
            **{
                f"narratives.tokens.{key}": value
                for key, value in tokens.items()
            },
        }
        self._span.set_attributes(attributes)
        if self.pattern is not None and state != TerminalState.REFUSED:
            self._span.set_attribute("narratives.pattern", self.pattern)
        if error_type:
            self._span.set_attribute("error.type", error_type)
        # `format_span` derives severity from the span status, so an error
        # turn needs an ERROR status to be exported at the same severity as
        # its `chat_turn` record.
        if state == TerminalState.ERROR:
            self._span.set_status(StatusCode.ERROR)
        self._span.end()


def record_budget_event(
    state: BudgetEventState,
    *,
    used_tokens: int,
    limit_tokens: int,
    utc_day: str,
) -> None:
    """Emits a content-free JSON record for a daily token budget threshold.

    Args:
        state: Threshold state reached (`warning` or `exhausted`).
        used_tokens: Cumulative Gemini tokens recorded by this instance for
            `utc_day`.
        limit_tokens: Configured per-instance daily token cap.
        utc_day: ISO 8601 UTC calendar date (`YYYY-MM-DD`) of the counters.
    """
    severity = "ERROR" if state == BudgetEventState.EXHAUSTED else "WARNING"
    record: JsonObject = {
        "severity": severity,
        "message": f"daily token budget {state}",
        "event": "daily_token_budget",
        "state": state,
        "used_tokens": used_tokens,
        "limit_tokens": limit_tokens,
        "utc_day": utc_day,
    }
    _turn_logger.info(json.dumps(record))


__all__ = [
    "MAX_RECORD_LINE_BYTES",
    "MAX_TRAFFIC_TYPE_CHARS",
    "NESTED_PHASES",
    "SERVICE_NAME",
    "TOOL_NAMES",
    "TURN_PHASES",
    "BudgetEventState",
    "ErrorType",
    "Severity",
    "StructuredRecord",
    "TerminalState",
    "TitleOutcome",
    "TokenCallRecord",
    "TokenCounts",
    "TokenUsage",
    "ToolActor",
    "ToolName",
    "TurnPhase",
    "TurnTelemetry",
    "compute_elapsed_ms",
    "configure_telemetry",
    "flush_telemetry",
    "format_span",
    "instrument_app",
    "normalize_traffic_type",
    "record_budget_event",
    "serialize_record_json",
    "write_structured_record",
]

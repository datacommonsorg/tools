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
"""Tests for `run_turn` in the chat pipeline.

Verifies that:
1. A complete turn emits the answer as text and chart blocks, a `complete`
   terminal event carrying the idempotency key and the signed window, then
   the follow-ups, and is recorded as `complete`. The signed turn verifies
   on the next request, and an answer too long to sign is left unsigned.
2. The discovery phase runs the discovery loop, answers from its digest or
   from a default specification over the cache when the loop ends without
   one, streams the tool calls, the data status, and the digest's sources,
   passes the digest and the table inventory to synthesis, and records the
   scripts, fetch counts, and retries in telemetry.
3. A missing configuration, a failed discovery loop, an empty or slow tool
   list, and a failed, broken, stalled, or empty synthesis end the turn with
   one `error` terminal event carrying a fixed message and the
   machine-readable `reason`, and are recorded as `error` with that reason.
   Configuration and MCP failures end the turn before synthesis. When the MCP
   server is missing required tools, the discovery phase logs a warning and
   continues the turn.
4. An unexpected exception ends the turn as `internal_error`; a follow-up
   failure after the terminal event leaves the turn `complete`.
5. A chart block in the synthesis stream is resolved against the turn cache
   and emitted in place while its markdown fence is stripped from the signed
   text; a rejected chart block is dropped and, when no chart block is
   emitted for a turn with data, a default chart is appended. A chart block
   that the agent loop's own check rejects gets the reason for that check,
   and a default chart that cannot be drawn is not recorded as a rejection.
6. Cancellation mid-turn is recorded as `canceled`; cancellation after the
   terminal event stays `complete`.
7. Synthesis receives the verified window before the current query, an
   `error` terminal event carries no signing fields, and a failure while
   signing leaves the delivered turn complete and unsigned.
8. The classify phase runs first behind a `classify` status frame: a
   refusal ends the turn in one `refused` terminal frame without an `error`
   key and without any model call, a clarification is emitted as the one
   text block and signed with empty state slots, a classification carries
   its pattern directive into the discovery loop and synthesis and its
   pattern into telemetry, and a query that Model Armor or the classifier
   could not screen ends the turn in one `error` terminal frame before the
   discovery loop runs. A model call that Gemini blocks in the classify
   phase, the discovery loop, or synthesis ends the turn as `refused` with
   reason `safety_blocked`.
9. The serialized frames of a complete turn match the recorded wire
   sequence, byte for byte.
10. Chat disabled by `ENABLE_CHAT=false` or by `chat.enabled` ends the turn
    in one `chat_disabled` terminal frame carrying the effective unavailable
    message before any model call, even without a configuration, and
    `ENABLE_CHAT=true` overrides a configuration that disables chat.
11. Every phase of a turn reads one pinned date. The classify request opens
    its system instruction with the date line, and the synthesis request
    opens its final user message with the date line, while the signed turn
    and the follow-up request carry no date.
12. When `DAILY_TOKEN_BUDGET_PER_INSTANCE` or
    `HOURLY_TOKEN_BUDGET_PER_INSTANCE` is exhausted, `run_turn` ends the turn
    in one non-retryable `daily_token_budget_exhausted` or
    `hourly_token_budget_exhausted` terminal frame carrying the effective
    unavailable message without calling Gemini or MCP and without emitting a
    debug report (even when configuration is missing), with precedence
    `chat_disabled` > `daily_token_budget_exhausted` >
    `hourly_token_budget_exhausted`, and spent tokens from completed, failed,
    and canceled turns are recorded into the budget.
13. The server writes exactly one `chat_turn` record for every turn, whether
    the turn completes, is refused, fails, is canceled, or ends because chat
    is disabled. The record holds the transcript's conversation ID, the
    outcome, the stage of a refusal, and the index and signing of the turn.
    A failure to build or write the record does not change what the browser
    receives.
14. The `chat_turn` record does not contain any text from the conversation.
15. The agent loop records the diagnostic of a default specification whose
    last run failed, and the charts of the answer with the origin of each.
    The `chat_turn` record holds the origin and the steps of the turn's
    specification, the rejected specifications, and the charts as codes and
    verified identifiers.
16. The agent loop records the chart blocks that the server dropped,
    including on a turn that fails during synthesis, and the `chat_turn`
    record lists up to ten of them by position, kind, and reason code.
17. The `chat_turn` record counts the follow-up questions that the server
    sent, and it says whether the turn was canceled during the follow-up
    phase. A follow-up call that fails, times out, or does not return any
    questions is not a cancellation.
18. A synthesis stream that is cut off, by a cancellation of the turn or by
    the stream timeout, is counted in `tokens.interrupted_stream_calls` of
    the `chat_turn` record of that turn.
19. The `chat_turn` record counts the metadata requests that the server
    sends before a default specification runs as tool calls of the server.
20. When `telemetry.content` is `"included"`, a turn that loaded its
    configuration also writes one `chat_turn_content` record. That record
    holds only the text of the current turn that the server sent to the
    browser, and the `chat_turn` record and the spans still do not hold any
    text. A turn that ends before its configuration is loaded does not
    write the record.
"""

import asyncio
import json
import logging
import re
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Iterator,
    Sequence,
)
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from narratives_agent import config
from narratives_agent import telemetry as telemetry_module
from narratives_agent.analytics.digest import (
    AnalysisDigest,
    RefusedScriptResult,
)
from narratives_agent.analytics.provenance import (
    AlternativeSource,
    Provenance,
    Source,
)
from narratives_agent.analytics.ranking import rank_cohort
from narratives_agent.analytics.tables import ObservationRow, ObservationTable
from narratives_agent.analytics.timeseries import analyze_timeseries
from narratives_agent.config_model import (
    DEFAULT_UNAVAILABLE_MESSAGE,
    AgentConfig,
    ChatConfig,
    DebugConfig,
    GeminiRole,
    Prompts,
    TelemetryConfig,
)
from narratives_agent.gemini import client as gemini_client
from narratives_agent.gemini.client import (
    GeminiBlockedError,
    GeminiError,
    GeminiStreamError,
)
from narratives_agent.gemini.response import GeminiResponse, StreamChunk
from narratives_agent.gemini.schemas import QueryClassification
from narratives_agent.json_value import JsonObject, JsonValue
from narratives_agent.mcp import capabilities
from narratives_agent.mcp import client as mcp_client
from narratives_agent.settings import (
    DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    DEBUG_REPORT_ENV,
    ENABLE_CHAT_ENV,
    HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
    UNAVAILABLE_MESSAGE_ENV,
)
from narratives_agent.telemetry import (
    ErrorType,
    TerminalState,
    TitleOutcome,
    TokenCounts,
    TokenUsage,
    TurnTelemetry,
)
from narratives_agent.token_budget import (
    get_exhausted_budget_reason,
    record_token_usage,
)
from narratives_agent.workflows import chat_pipeline
from narratives_agent.workflows import classify as classify_module
from narratives_agent.workflows import follow_up as follow_up_module
from narratives_agent.workflows import transcript as transcript_module
from narratives_agent.workflows.blocks import BlockSplitter, ChartBlock
from narratives_agent.workflows.charts import (
    ChartRejection,
    ChartRejectionReason,
    LineChartSpecification,
    PlaceList,
    ResolvedBarChart,
    ResolvedChart,
    ResolvedLineChart,
)
from narratives_agent.workflows.classify import (
    Admitted,
    Clarification,
    RefusedReason,
    ScreeningUnavailableError,
    TurnRefusedError,
)
from narratives_agent.workflows.follow_up import FollowUpTopics
from narratives_agent.workflows.mcp_loop import (
    DiscoveryResult,
    McpLoopError,
    RejectedSubmission,
    StatusCallback,
    ThoughtCallback,
)
from narratives_agent.workflows.messages import (
    CLASSIFY_STATUS,
    INTERNAL_ERROR,
    MCP_TOOLS_TIMEOUT,
    MCP_UNAVAILABLE,
    NO_DATA_MESSAGE,
    REFUSED_MESSAGE,
    SAFETY_REFUSED_MESSAGE,
    SCREENING_UNAVAILABLE,
    SYNTHESIS_FAILED,
    SYNTHESIS_TRANSIENT_ERROR,
    TRUNCATED_MESSAGE,
)
from narratives_agent.workflows.pattern_guidance import build_pattern_directive
from narratives_agent.workflows.processing import (
    ProcessingDiagnostic,
    StepRefusalDiagnostic,
    TimeoutDiagnostic,
    execute_specification,
)
from narratives_agent.workflows.prompt_contracts import load_prompt_contract
from narratives_agent.workflows.specification import (
    AnalysisSpecification,
    UnavailableReport,
    list_step_inputs,
)
from narratives_agent.workflows.sse_frames import (
    BlockContentFrame,
    EventName,
    SseFrame,
    serialize_source,
)
from narratives_agent.workflows.transcript import (
    CURRENT_DATE_LABEL,
    MAX_RESPONSE_CHARS,
    MAX_VERBATIM_TURNS,
    ConversationStateSlots,
    QueryScope,
    SignedWindow,
    Transcript,
    TranscriptError,
    Turn,
    load_transcript,
)
from narratives_agent.workflows.turn_cache import CachedTable, TurnCache
from narratives_agent.workflows.turn_record import (
    ChartOrigin,
    TurnChart,
    TurnRecord,
)

_QUESTION = "What is the population of France?"
_IDEMPOTENCY_KEY = "test-idempotency-key"
_CONVERSATION_ID = "0123456789abcdef0123456789abcdef"
_ANSWER = "About 68 million."
# Default chart of the series summary over `t1`: a line chart over France.
_DEFAULT_CHART: JsonObject = {
    "viz_type": "line",
    "title": "Total Population",
    "variable_dcids": ["Count_Person"],
    "place_dcids": ["country/FRA"],
    "facet_ids": {"Count_Person": "f1"},
}
_FOLLOW_UPS = ["And Spain?"]
# Unavailable message of a configuration that disables chat.
_CLOSED = "Closed for maintenance."
# Unavailable message that `UNAVAILABLE_MESSAGE` sets in place of `_CLOSED`.
_CLOSED_OVERRIDE = "Chat is paused. Try again later."
_TRANSCRIPT = Transcript(
    turns=[],
    compacted_summary=None,
    conversation_id=_CONVERSATION_ID,
    current_query=_QUESTION,
    current_idempotency_key=_IDEMPOTENCY_KEY,
)
_INSEE = Source(name="INSEE", url="https://insee.fr/")
_INSEE_WIRE: JsonObject = {"name": "INSEE", "url": "https://insee.fr/"}
_TOOL_CALL: JsonObject = {
    "name": "fetch_observations",
    "arguments": {
        "variable_dcid": "Count_Person",
        "place_dcids": ["country/FRA"],
    },
    "result": json.dumps({"table_id": "t1", "row_count": 2}),
    "status": "success",
}
# Scopes of a complete turn: one for the fetched table, with the span of its
# dates, and one for the default chart, which carries no date.
_SCOPES: JsonObject = {
    "scopes": [
        {
            "places": {"country/FRA": "France"},
            "parent_place": None,
            "child_place_type": None,
            "variables": {"Count_Person": "Total Population"},
            "date_range": ["2022", "2023"],
        },
        {
            "places": {"country/FRA": "France"},
            "parent_place": None,
            "child_place_type": None,
            "variables": {"Count_Person": "Total Population"},
            "date_range": None,
        },
    ]
}
_CLASSIFICATION = QueryClassification.model_validate(
    {
        "serviceable": True,
        "pattern": "single_point",
        "geographic_shape": "single_place",
        "requires_computation": False,
    }
)
_CLARIFICATION_QUESTION = (
    "Do you mean Georgia the country or the U.S. state of Georgia?"
)
_SERIES_SPECIFICATION = AnalysisSpecification.model_validate(
    {
        "steps": [
            {"step_id": "s1", "script": "analyze_timeseries", "table": "t1"}
        ],
        "findings": ["France publishes an annual census estimate."],
    }
)


def _make_table(
    table_id: str = "t1",
    *,
    source: Source | None = _INSEE,
    places: Sequence[str] = ("country/FRA",),
) -> CachedTable:
    """Builds a cached population table with two years per place."""
    names = {place: place.rsplit("/", 1)[-1].title() for place in places}
    names["country/FRA"] = "France"
    return CachedTable(
        table_id=table_id,
        table=ObservationTable(
            variable_dcid="Count_Person",
            variable_name="Total Population",
            unit="Person",
            scaling_factor=None,
            provenance=Provenance(
                sources=(source,) if source is not None else ()
            ),
            rows=tuple(
                ObservationRow(place, names[place], date, value)
                for place in places
                for date, value in (("2022", 67.8e6), ("2023", 68.2e6))
            ),
            requested_places=tuple(places),
            place_names=names,
            facet_id="f1",
            source=source,
        ),
    )


@pytest.fixture(autouse=True)
def signing_secret(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Signs transcripts with a fixed secret resolved afresh per test."""
    monkeypatch.setenv(
        "TRANSCRIPT_HMAC_SECRET", "pipeline-test-secret-0123456789abcdef"
    )
    transcript_module.reset_signing_key()
    yield
    transcript_module.reset_signing_key()


@dataclass(frozen=True)
class _Request:
    """Carries the transcript fields of a chat request."""

    message: str
    idempotency_key: str
    turns: Sequence[Turn] = ()
    compacted_summary: str | None = None
    conversation_id: JsonValue = None


class _RecordingTelemetry(TurnTelemetry):
    """Subclasses `TurnTelemetry` to record the terminal state of the turn."""

    finished: list[tuple[TerminalState, str | None]]

    def finish(
        self, state: TerminalState, error_type: str | None = None
    ) -> None:
        self.finished.append((state, error_type))
        super().finish(state, error_type)


@dataclass
class _Turn:
    """Holds the stubbed collaborators of one turn and their recorded state."""

    events: list[tuple[EventName, JsonObject]] = field(default_factory=list)
    finished: list[tuple[TerminalState, str | None]] = field(
        default_factory=list
    )
    telemetry: TurnTelemetry | None = None
    synthesis_calls: int = 0
    synthesis_messages: list[list[JsonObject]] = field(default_factory=list)
    synthesis_instructions: list[str] = field(default_factory=list)
    synthesis_roles: list[GeminiRole | None] = field(default_factory=list)
    answer: str = _ANSWER
    follow_up_topics: list[FollowUpTopics] = field(default_factory=list)
    loop_classifications: list[QueryClassification | None] = field(
        default_factory=list
    )
    synthesis_release: asyncio.Event = field(default_factory=asyncio.Event)
    follow_ups_release: asyncio.Event = field(default_factory=asyncio.Event)

    def emit(self, frame: SseFrame) -> None:
        """Records the frame as the event name and payload the route sends."""
        self.events.append((frame.event, frame.payload()))

    def list_event_names(self) -> list[EventName]:
        """Returns the names of the events emitted so far, in order."""
        return [event for event, _ in self.events]

    def list_content_payloads(self, key: str) -> list[JsonValue]:
        """Returns the payloads of the `content` events carrying `key`."""
        return [
            data[key]
            for event, data in self.events
            if event == "content" and key in data
        ]

    def list_blocks(self) -> list[JsonObject]:
        """Returns the `block` payloads streamed, in order."""
        return [
            dict(block)
            for block in self.list_content_payloads("block")
            if isinstance(block, dict)
        ]

    def list_texts(self) -> list[str]:
        """Returns the markdown of the text blocks streamed, in order."""
        return [
            str(block["markdown"])
            for block in self.list_blocks()
            if block["type"] == "text"
        ]

    def list_charts(self) -> list[JsonObject]:
        """Returns the charts of the chart blocks streamed, in order."""
        return [
            dict(chart)
            for block in self.list_blocks()
            if block["type"] == "chart"
            and isinstance(chart := block.get("chart"), dict)
        ]

    def list_synthesis_parts(self) -> list[str]:
        """Returns the text parts of the final user message of synthesis."""
        (messages,) = self.synthesis_messages
        parts = messages[-1]["parts"]
        assert isinstance(parts, list)
        texts: list[str] = []
        for part in parts:
            assert isinstance(part, dict)
            text = part["text"]
            assert isinstance(text, str)
            texts.append(text)
        return texts

    def get_synthesis_context(self) -> str:
        """Returns the request text of the final user message of synthesis."""
        return self.list_synthesis_parts()[-1]


async def _run_accepted_loop(cache: TurnCache, **_: object) -> DiscoveryResult:
    """Plays a loop that fetched a table and accepted a series specification."""
    cache.store_fetched(_make_table())
    digest = await execute_specification(_SERIES_SPECIFICATION, cache)
    assert isinstance(digest, AnalysisDigest)
    return DiscoveryResult(
        tool_calls=[dict(_TOOL_CALL)],
        specification=_SERIES_SPECIFICATION,
        digest=digest,
    )


def _use_config(
    monkeypatch: pytest.MonkeyPatch, loaded: AgentConfig | None
) -> None:
    """Makes every configuration read of the turn return `loaded`.

    `run_turn` reads the configuration through `chat_pipeline.load_config`
    and resolves chat availability and the debug report mode through
    `config.get_chat_config` and `config.get_debug_report_mode`, which call
    `config.load_config`, so both names are replaced; replacing one would
    let the other read the developer's local configuration.
    """
    monkeypatch.setattr(chat_pipeline, "load_config", lambda: loaded)
    monkeypatch.setattr(config, "load_config", lambda: loaded)


@pytest.fixture
def turn(monkeypatch: pytest.MonkeyPatch) -> _Turn:
    """Stubs every external call of a turn so each stage succeeds at once."""
    stub = _Turn()
    stub.synthesis_release.set()
    stub.follow_ups_release.set()

    def create_telemetry() -> _RecordingTelemetry:
        recording = _RecordingTelemetry()
        recording.finished = stub.finished
        stub.telemetry = recording
        return recording

    async def get_tools() -> list[mcp_client.McpTool]:
        return [
            mcp_client.McpTool(
                name=name,
                description="",
                input_schema={"type": "object", "properties": {}},
            )
            for name in sorted(capabilities.REQUIRED_TOOLS)
        ]

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(_CLASSIFICATION)

    async def describe_no_variables(
        name: str, arguments: JsonObject
    ) -> JsonObject:
        # The metadata backfill before a default specification is the only
        # MCP tool call outside the stubbed loop; it describes nothing.
        _ = (name, arguments)
        return {"content": []}

    async def run_discovery(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        classification: QueryClassification | None = None,
        **_: object,
    ) -> DiscoveryResult:
        stub.loop_classifications.append(classification)
        return await _run_accepted_loop(cache)

    async def stream_answer() -> AsyncGenerator[StreamChunk]:
        await stub.synthesis_release.wait()
        yield StreamChunk("text", stub.answer)

    async def start_synthesis(
        *,
        messages: Sequence[JsonObject],
        system_instruction: str,
        token_role: GeminiRole | None = None,
        **_: object,
    ) -> AsyncGenerator[StreamChunk]:
        stub.synthesis_calls += 1
        stub.synthesis_messages.append(list(messages))
        stub.synthesis_instructions.append(system_instruction)
        stub.synthesis_roles.append(token_role)
        return stream_answer()

    async def generate_follow_ups(
        question: str,
        topics: FollowUpTopics,
        config: AgentConfig,
        usage: TokenUsage,
    ) -> list[str]:
        stub.follow_up_topics.append(topics)
        await stub.follow_ups_release.wait()
        return list(_FOLLOW_UPS) if topics.unused or topics.reported else []

    monkeypatch.setattr(chat_pipeline, "TurnTelemetry", create_telemetry)
    _use_config(
        monkeypatch,
        AgentConfig(
            prompts=Prompts(discovery="Gather data.", synthesis="Write prose.")
        ),
    )
    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    monkeypatch.setattr(mcp_client, "ensure_session_scope", lambda: None)
    monkeypatch.setattr(mcp_client, "async_get_tools", get_tools)
    monkeypatch.setattr(mcp_client, "async_call_tool", describe_no_variables)
    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_discovery)
    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)
    monkeypatch.setattr(
        chat_pipeline, "generate_follow_up_questions", generate_follow_ups
    )
    return stub


def _install_loop(
    monkeypatch: pytest.MonkeyPatch,
    outcome: DiscoveryResult | BaseException,
    *tables: CachedTable,
) -> None:
    """Replaces the discovery loop with one that caches `tables` and ends
    with `outcome`, returning it or raising it."""

    async def run_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        **_: object,
    ) -> DiscoveryResult:
        for table in tables:
            cache.store_fetched(table)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_loop)


async def _start_and_wait_for(
    turn: _Turn, name: EventName
) -> asyncio.Task[None]:
    """Starts the turn and waits until it emits an event with the given name."""
    task = asyncio.create_task(chat_pipeline.run_turn(_TRANSCRIPT, turn.emit))
    async with asyncio.timeout(1):
        while name not in turn.list_event_names():
            await asyncio.sleep(0)
    return task


@pytest.mark.asyncio
async def test_complete_turn_emits_the_answer_then_the_follow_ups(
    turn: _Turn,
) -> None:
    # Test: The event sequence of a turn in which every phase succeeds.
    # Situation: Discovery, synthesis, and follow-ups all succeed, and the
    #   answer carries no chart block of its own.
    # Expectation: The answer is emitted as one text block and then the
    #   default chart as a chart block, followed by one `complete` terminal
    #   event with the request's idempotency key, the signed turn, the
    #   state slots built from the fetched table and the chart, and a
    #   one-turn window, and last the follow-ups; telemetry counts the one
    #   chart, and the turn is recorded as `complete`.
    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.synthesis_roles == [GeminiRole.SYNTHESIS]
    assert turn.list_blocks() == [
        {"index": 0, "type": "text", "markdown": _ANSWER},
        {
            "index": 1,
            "type": "chart",
            "chart": _DEFAULT_CHART,
            "standalone": True,
        },
    ]
    content = [data for event, data in turn.events if event == "content"]
    assert content[-1] == {"block": turn.list_blocks()[1]}
    event, terminal = turn.events[-2]
    assert event == "terminal"
    signature = terminal["hmac"]
    assert isinstance(signature, str)
    assert re.fullmatch(r"[0-9a-f]{64}", signature)
    assert terminal == {
        "state": TerminalState.COMPLETE,
        "idempotency_key": _IDEMPOTENCY_KEY,
        "turn_index": 0,
        "hmac": signature,
        "state_slots": _SCOPES,
        "compacted_summary": None,
        "conversation_id": _CONVERSATION_ID,
        "window": [
            {
                "turn_index": 0,
                "idempotency_key": _IDEMPOTENCY_KEY,
                "hmac": signature,
            }
        ],
    }
    assert turn.events[-1] == (
        "follow_ups",
        {"follow_up_questions": _FOLLOW_UPS},
    )
    assert turn.list_event_names().count("terminal") == 1
    assert turn.telemetry is not None
    assert turn.telemetry.charts_emitted == 1
    assert turn.telemetry.charts_rejected == 0
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_the_discovery_phase_streams_its_results(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The events and telemetry of the discovery phase.
    # Situation: The loop streams one thought and a processing status while
    #   it runs, fetches one table, and has a series specification
    #   accepted.
    # Expectation: The phase opens with a `discovery` status, relays the
    #   thought with phase `discovery` and the processing status, streams
    #   the tool call, a data status with data and no truncation, and the
    #   table's source as the one numbered source; synthesis receives the
    #   digest and the table inventory, prefixed with the numbered source,
    #   and not the model's finding; and telemetry records the script, the
    #   fetch counts, no retries, and the discovery phase.
    async def run_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        thought_callback: ThoughtCallback,
        status_callback: StatusCallback,
        **_: object,
    ) -> DiscoveryResult:
        thought_callback("Looking up France.", 1)
        status_callback("processing", "Analyzing data...")
        return await _run_accepted_loop(cache)

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_loop)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    statuses = [data for event, data in turn.events if event == "status"]
    assert statuses[1] == {
        "phase": "discovery",
        "message": "Querying data tools...",
    }
    assert statuses[2] == {
        "phase": "processing",
        "message": "Analyzing data...",
    }
    assert (
        "thought",
        {"thought": "Looking up France.", "phase": "discovery", "round": 1},
    ) in turn.events
    assert turn.list_content_payloads("tool_call") == [_TOOL_CALL]
    assert turn.list_content_payloads("data_status") == [
        {"has_data": True, "truncated": False, "message": None}
    ]
    assert turn.list_content_payloads("sources") == [[_INSEE_WIRE]]
    context = turn.get_synthesis_context()
    assert "[1] INSEE - https://insee.fr/" in context
    assert "Step s1: analyze_timeseries on Total Population" in context
    assert "France publishes an annual census estimate." not in context
    assert "- t1: Total Population (Count_Person); unit: Person" in context
    assert turn.telemetry is not None
    assert turn.telemetry.scripts == ["analyze_timeseries"]
    assert turn.telemetry.tables_fetched == 1
    assert turn.telemetry.total_rows_fetched == 2
    assert turn.telemetry.processing_retries == 0
    assert "discovery" in turn.telemetry.phase_durations_ms
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_digest_without_sources_cites_data_commons(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The fallback source.
    # Situation: The accepted specification's table reports no source.
    # Expectation: The one source streamed and numbered for synthesis is
    #   the Data Commons fallback.
    async def run_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        **_: object,
    ) -> DiscoveryResult:
        cache.store_fetched(_make_table(source=None))
        digest = await execute_specification(_SERIES_SPECIFICATION, cache)
        assert isinstance(digest, AnalysisDigest)
        return DiscoveryResult(
            specification=_SERIES_SPECIFICATION, digest=digest
        )

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_loop)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_content_payloads("sources") == [
        [serialize_source(chat_pipeline._FALLBACK_SOURCE)]
    ]
    assert "[1] Data Commons - https://datacommons.org/" in (
        turn.get_synthesis_context()
    )


@pytest.mark.asyncio
async def test_an_unavailable_report_answers_without_data(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The no-data path through the pipeline.
    # Situation: The loop ends with a `report_unavailable` note and no
    #   table.
    # Expectation: The data status reports no data with the no-data
    #   message, no sources are streamed, synthesis receives the note as
    #   missing data, no chart block is emitted and no default chart is
    #   appended, the follow-ups are grounded in the note alone, the turn
    #   completes with empty state slots, and telemetry records no scripts.
    report = UnavailableReport(
        searched_indicators=["Count_Person_Martian"],
        searched_places=["country/FRA"],
        reason="Data Commons has no Martian population series.",
        related_available=["Count_Person"],
    )
    _install_loop(monkeypatch, DiscoveryResult(unavailable=report))

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_content_payloads("data_status") == [
        {
            "has_data": False,
            "truncated": False,
            "message": NO_DATA_MESSAGE,
        }
    ]
    assert turn.list_content_payloads("sources") == []
    assert turn.list_charts() == []
    context = turn.get_synthesis_context()
    assert "MISSING DATA:" in context
    assert "- " + report.format_note() in context
    assert "NUMBERED SOURCES" not in context
    assert turn.follow_up_topics == [
        FollowUpTopics(unused=(report.format_note(),))
    ]
    _, terminal = turn.events[-2]
    assert terminal["state_slots"] == {"scopes": []}
    assert turn.telemetry is not None
    assert turn.telemetry.scripts == []
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_truncated_loop_falls_back_to_the_default_specification(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The fallback when the loop ends at a bound with a table cached.
    # Situation: The loop returns truncated, without a specification, after
    #   caching one table; the classification is a single-point lookup.
    # Expectation: A series summary over the table answers the turn: the
    #   browser is told the processing phase ran, the data status has data
    #   and is truncated, the table's source is streamed, the state slots
    #   cover the table, and telemetry records the script and the
    #   processing phase.
    _install_loop(monkeypatch, DiscoveryResult(truncated=True), _make_table())

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert [data["phase"] for event, data in turn.events if event == "status"][
        :3
    ] == ["classify", "discovery", "processing"]
    assert turn.list_content_payloads("data_status") == [
        {"has_data": True, "truncated": True, "message": None}
    ]
    assert turn.list_content_payloads("sources") == [[_INSEE_WIRE]]
    assert "Step s1: analyze_timeseries" in turn.get_synthesis_context()
    _, terminal = turn.events[-2]
    assert terminal["state_slots"] == _SCOPES
    assert turn.telemetry is not None
    assert turn.telemetry.scripts == ["analyze_timeseries"]
    assert "processing" in turn.telemetry.phase_durations_ms
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_truncated_loop_without_tables_reports_no_data(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The fallback when the loop ends at a bound with nothing cached.
    # Situation: The loop returns truncated with an empty cache.
    # Expectation: The data status reports no data with the truncation
    #   message, synthesis receives the no-observations note, no follow-up
    #   topics or `follow_ups` frame are emitted, and the turn completes
    #   without a chart block.
    _install_loop(monkeypatch, DiscoveryResult(truncated=True))

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_content_payloads("data_status") == [
        {
            "has_data": False,
            "truncated": True,
            "message": TRUNCATED_MESSAGE,
        }
    ]
    assert chat_pipeline._NO_OBSERVATIONS_NOTE in turn.get_synthesis_context()
    assert turn.list_charts() == []
    assert turn.follow_up_topics == [FollowUpTopics()]
    assert "follow_ups" not in turn.list_event_names()
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_exhausted_retries_fall_back_and_note_the_failure(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The fallback after the retry budget is spent.
    # Situation: The loop returns without a digest after two retries, with
    #   the last diagnostic and one table cached.
    # Expectation: The default specification answers the turn, the
    #   diagnostic's message is carried to synthesis as a missing-data
    #   note after the results, and telemetry records the two retries.
    diagnostic = StepRefusalDiagnostic(
        refusal_reason="insufficient_coverage",
        message="Only 1 of 4 places have a value.",
        step_id="s1",
        script="rank_cohort",
        input_table_ids=("t1",),
        coverage=None,
        alternative_sources=(),
        completed_results=(),
    )
    _install_loop(
        monkeypatch,
        DiscoveryResult(processing_retries=2, last_diagnostic=diagnostic),
        _make_table(),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_content_payloads("data_status") == [
        {"has_data": True, "truncated": False, "message": None}
    ]
    context = turn.get_synthesis_context()
    assert "Step s1: analyze_timeseries" in context
    assert (
        "- An analysis step failed: Only 1 of 4 places have a value." in context
    )
    assert turn.telemetry is not None
    assert turn.telemetry.processing_retries == 2
    assert turn.finished == [(TerminalState.COMPLETE, None)]


def _make_state_cohort(
    table_id: str, variable_dcid: str, places: str
) -> CachedTable:
    """Builds a 2023 table across the named states of one cohort."""
    dcids = [f"geoId/{place}" for place in places.split()]
    return CachedTable(
        table_id=table_id,
        table=ObservationTable(
            variable_dcid=variable_dcid,
            variable_name=variable_dcid,
            unit=None,
            scaling_factor=None,
            provenance=Provenance(sources=(_INSEE,)),
            rows=tuple(
                ObservationRow(dcid, dcid, "2023", float(index + 1))
                for index, dcid in enumerate(dcids)
            ),
            requested_places=tuple(dcids),
            place_names={dcid: dcid for dcid in dcids},
            parent_place_dcid="country/USA",
            child_place_type="State",
        ),
    )


@pytest.mark.asyncio
async def test_a_refused_default_relation_keeps_the_per_table_results(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The correlation fallback when its relation refuses.
    # Situation: A correlation turn ends at a bound with two state cohort
    #   tables of different variables that share two of their five states,
    #   enough to pair them but below the coverage `relate_cohorts` needs,
    #   so the default's relation step refuses.
    # Expectation: The default runs again without the relation, both
    #   per-table rankings reach synthesis, and the relation's refusal is
    #   carried as a missing-data note.
    correlation = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": "correlation",
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(correlation)

    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        _make_state_cohort("t1", "Median_Income", "01 02 03 04 05"),
        _make_state_cohort("t2", "Percent_Diabetes", "04 05 06 07 08"),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    context = turn.get_synthesis_context()
    assert "Step s1: rank_cohort on Median_Income" in context
    assert "Step s2: rank_cohort on Percent_Diabetes" in context
    assert "- An analysis step failed: Only 2 of the 5 places" in context
    assert "relate_cohorts" not in context
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_refused_default_step_keeps_the_other_tables_results(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The ranking fallback when one table's step refuses.
    # Situation: A top-N turn ends at a bound with two state cohort tables;
    #   the first requests four states but has a value for one, so its
    #   `rank_cohort` step refuses, and the second covers its states.
    # Expectation: The default runs again without the first table, the
    #   second table's ranking reaches synthesis, and the first table's
    #   refusal is carried as a missing-data note.
    ranking = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": "top_n_ranking",
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(ranking)

    sparse = _make_state_cohort("t1", "Median_Income", "01 02 03 04")
    sparse = replace(
        sparse, table=replace(sparse.table, rows=sparse.table.rows[:1])
    )
    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        sparse,
        _make_state_cohort("t2", "Percent_Diabetes", "04 05 06"),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    context = turn.get_synthesis_context()
    assert "Step s1: rank_cohort on Percent_Diabetes" in context
    assert "rank_cohort on Median_Income" not in context
    assert "- An analysis step failed: " in context
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_default_whose_every_table_refuses_notes_each_failure(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The ranking fallback when every table's step refuses.
    # Situation: A top-N turn ends at a bound with two state cohort tables,
    #   each requesting four states with a value for one, so both
    #   `rank_cohort` steps refuse.
    # Expectation: The default runs again without the first table, then no
    #   table remains; the turn completes without a ranking, carrying one
    #   step-failure note for the first table and one default-failure note
    #   for the second.
    ranking = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": "top_n_ranking",
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(ranking)

    def make_sparse_cohort(table_id: str, variable_dcid: str) -> CachedTable:
        entry = _make_state_cohort(table_id, variable_dcid, "01 02 03 04")
        return replace(
            entry, table=replace(entry.table, rows=entry.table.rows[:1])
        )

    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        make_sparse_cohort("t1", "Median_Income"),
        make_sparse_cohort("t2", "Percent_Diabetes"),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    context = turn.get_synthesis_context()
    assert "Step s1: rank_cohort" not in context
    assert context.count("- An analysis step failed: ") == 1
    assert context.count("- The default analysis also failed: ") == 1
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_default_requests_metadata_once_before_its_first_run(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The metadata backfill of the default specification.
    # Situation: A top-N turn ends at a bound with two state cohort tables
    #   served from facet `f1` without metadata; the first has a value for
    #   one of four states, so its ranking refuses and the default runs
    #   again without it; the server describes `f1` of the second table's
    #   variable as a World Bank dataset.
    # Expectation: The server requests metadata for both tables before the
    #   first run and not before the retry, the streamed source of the
    #   second table names the World Bank, and no tool-call frame is
    #   emitted for the requests. The telemetry counts the two requests as
    #   `get_variable_metadata` calls that the server made.
    ranking = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": "top_n_ranking",
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(ranking)

    log: list[str] = []
    payload: JsonObject = {
        "provenances": {
            "dc/base/WB": {
                "properties": {"source": "World Bank", "url": "https://wb/"}
            }
        },
        "variables": {
            "Percent_Diabetes": {
                "facets": [{"id": "f1", "provenanceId": "dc/base/WB"}]
            }
        },
    }

    async def describe_diabetes(name: str, arguments: JsonObject) -> JsonObject:
        log.append(f"metadata:{arguments['variable_dcids']}")
        return {"content": [{"type": "text", "text": json.dumps(payload)}]}

    async def log_execution(
        specification: AnalysisSpecification, cache: TurnCache
    ) -> AnalysisDigest | ProcessingDiagnostic:
        log.append("execute")
        return await execute_specification(specification, cache)

    def make_faceted_cohort(
        table_id: str, variable_dcid: str, places: str, row_count: int
    ) -> CachedTable:
        entry = _make_state_cohort(table_id, variable_dcid, places)
        return replace(
            entry,
            table=replace(
                entry.table,
                rows=entry.table.rows[:row_count],
                facet_id="f1",
                source=_INSEE,
            ),
        )

    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    monkeypatch.setattr(mcp_client, "async_call_tool", describe_diabetes)
    monkeypatch.setattr(chat_pipeline, "execute_specification", log_execution)
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        make_faceted_cohort("t1", "Median_Income", "01 02 03 04", 1),
        make_faceted_cohort("t2", "Percent_Diabetes", "04 05 06", 3),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert log == [
        "metadata:['Median_Income']",
        "metadata:['Percent_Diabetes']",
        "execute",
        "execute",
    ]
    (sources,) = turn.list_content_payloads("sources")
    assert isinstance(sources, list)
    providers = [
        source.get("provider") for source in sources if isinstance(source, dict)
    ]
    assert providers == ["World Bank"]
    assert turn.list_content_payloads("tool_call") == []
    assert turn.telemetry is not None
    assert turn.telemetry.tool_calls == {("get_variable_metadata", "server"): 2}
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_run_discovery_phase_records_the_specification_and_its_origin(
    turn: _Turn,
) -> None:
    # Test: Recording of the answering specification in `run_discovery_phase`.
    # Situation: The loop fetches one table and has a series specification
    #   accepted.
    # Expectation: The turn's record holds that specification with the
    #   origin `model`.
    ctx = chat_pipeline.TurnContext(
        transcript=_TRANSCRIPT,
        config=AgentConfig(),
        record=TurnRecord(telemetry=TurnTelemetry("test-turn-id")),
        emit=turn.emit,
        classification=_CLASSIFICATION,
    )

    await chat_pipeline.run_discovery_phase(ctx)

    assert ctx.record.specification == _SERIES_SPECIFICATION
    assert ctx.record.specification_origin == "model"


@pytest.mark.asyncio
async def test_run_discovery_phase_records_the_results_it_returns(
    turn: _Turn,
) -> None:
    # Test: Agreement between the turn's record and the result that
    #   `run_discovery_phase` returns.
    # Situation: The loop fetches one table and has a series specification
    #   accepted.
    # Expectation: The record holds the same digest and specification
    #   objects as the returned result, and its used table IDs are the IDs
    #   of the result's tables.
    ctx = chat_pipeline.TurnContext(
        transcript=_TRANSCRIPT,
        config=AgentConfig(),
        record=TurnRecord(telemetry=TurnTelemetry("test-turn-id")),
        emit=turn.emit,
        classification=_CLASSIFICATION,
    )

    result = await chat_pipeline.run_discovery_phase(ctx)

    assert ctx.record.digest is result.digest
    assert ctx.record.specification is result.spec
    result_table_ids = {table.table_id for table in result.tables}
    assert result_table_ids == {"t1"}
    assert ctx.record.used_table_ids == result_table_ids


def _make_sparse_state_cohort(table_id: str, variable_dcid: str) -> CachedTable:
    """Builds a cohort table of four states that has a value for one."""
    entry = _make_state_cohort(table_id, variable_dcid, "01 02 03 04")
    return replace(entry, table=replace(entry.table, rows=entry.table.rows[:1]))


def _classify_as(
    monkeypatch: pytest.MonkeyPatch, pattern: str
) -> QueryClassification:
    """Makes the classify phase admit the query with `pattern` across a cohort.

    Returns:
        The classification that the classify phase returns.
    """
    classification = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": pattern,
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(classification)

    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    return classification


@pytest.mark.asyncio
async def test_run_discovery_phase_records_the_diagnostic_of_the_last_run(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Recording of the diagnostic of the turn's specification in
    #   `run_discovery_phase`.
    # Situation: A top-N turn ends at a bound with two state cohort tables,
    #   each with a value for one of four states. The first run of the
    #   default specification stops at a refused step over `t1`. Its retry
    #   over `t2` alone stops at a refused step too, so the server does not
    #   have another table to retry with.
    # Expectation: The turn's record holds the specification of the last
    #   run, which ranks `t2` alone, with the origin `default`. Its
    #   specification diagnostic is the diagnostic of that last run, which
    #   is also the last of the two diagnostics of the default runs.
    ranking = _classify_as(monkeypatch, "top_n_ranking")
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        _make_sparse_state_cohort("t1", "Median_Income"),
        _make_sparse_state_cohort("t2", "Percent_Diabetes"),
    )
    ctx = chat_pipeline.TurnContext(
        transcript=_TRANSCRIPT,
        config=AgentConfig(),
        record=TurnRecord(telemetry=TurnTelemetry("test-turn-id")),
        emit=turn.emit,
        classification=ranking,
    )

    await chat_pipeline.run_discovery_phase(ctx)

    record = ctx.record
    assert record.specification_origin == "default"
    assert record.specification is not None
    assert [
        (step.script, list_step_inputs(step))
        for step in record.specification.steps
    ] == [("rank_cohort", (("table", "t2"),))]
    first, last = record.default_diagnostics
    assert isinstance(first, StepRefusalDiagnostic)
    assert first.input_table_ids == ("t1",)
    assert isinstance(last, StepRefusalDiagnostic)
    assert last.input_table_ids == ("t2",)
    assert record.specification_diagnostic is last


def test_tables_used_skips_a_stale_derived_table() -> None:
    # Test: The tables a specification used.
    # Situation: The cache holds `t1`, `t2`, and a derived `s1` left by an
    #   earlier run; the accepted specification's `s1` is a result-only
    #   step over `t2`.
    # Expectation: Only `t2` is reported, so the stale `s1` reaches neither
    #   the inventory nor the state slots.
    cache = TurnCache()
    cache.store_fetched(_make_table("t1"))
    cache.store_fetched(_make_table("t2"))
    cache.store_derived(_make_table("s1"))
    specification = AnalysisSpecification.model_validate(
        {"steps": [{"step_id": "s1", "script": "rank_cohort", "table": "t2"}]}
    )

    tables = chat_pipeline._collect_tables_used(specification, cache)

    assert [table.table_id for table in tables] == ["t2"]


@pytest.mark.asyncio
async def test_the_signed_turn_verifies_on_the_next_request(
    turn: _Turn,
) -> None:
    # Test: The terminal event carries everything the next request needs.
    # Situation: A completed turn is rebuilt as the browser stores it from the
    #   query, the streamed answer, and the terminal event.
    # Expectation: The next request carrying that turn verifies.
    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)
    _, terminal = turn.events[-2]
    stored = Turn.model_validate(
        {
            "turn_index": terminal["turn_index"],
            "idempotency_key": terminal["idempotency_key"],
            "user_query": _QUESTION,
            "model_response": _ANSWER,
            "state_slots": terminal["state_slots"],
            "hmac": terminal["hmac"],
        }
    )

    conversation_id = terminal["conversation_id"]
    loaded = load_transcript(
        _Request(
            "And Spain?", "key-2", [stored], conversation_id=conversation_id
        )
    )

    assert loaded.turns == [stored]


@pytest.mark.asyncio
async def test_synthesis_receives_the_window_before_the_query(
    turn: _Turn,
) -> None:
    # Test: Multi-turn context reaches synthesis.
    # Situation: A transcript holds one earlier turn.
    # Expectation: Synthesis receives the earlier query and full answer as
    #   alternating messages, then the current query with the data results.
    earlier = Turn(
        turn_index=0,
        idempotency_key="key-0",
        user_query="Population of Spain?",
        model_response="About 48 million.",
        state_slots=ConversationStateSlots(),
        hmac="0" * 64,
    )
    follow_up = Transcript(
        turns=[earlier],
        compacted_summary=None,
        conversation_id=_CONVERSATION_ID,
        current_query=_QUESTION,
        current_idempotency_key=_IDEMPOTENCY_KEY,
    )

    await chat_pipeline.run_turn(follow_up, turn.emit)

    (messages,) = turn.synthesis_messages
    assert [message["role"] for message in messages] == [
        "user",
        "model",
        "user",
    ]
    assert messages[1]["parts"] == [{"text": "About 48 million."}]
    assert f"User Query: {_QUESTION}" in turn.get_synthesis_context()
    _, terminal = turn.events[-2]
    window = terminal["window"]
    assert isinstance(window, list)
    assert [
        entry["turn_index"] for entry in window if isinstance(entry, dict)
    ] == [0, 1]


@pytest.mark.asyncio
async def test_a_signing_failure_completes_the_turn_unsigned(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: A signing failure after the answer is delivered leaves the turn
    #   complete and unsigned.
    # Situation: Signing raises once the answer's blocks have been emitted.
    # Expectation: The turn still ends `complete`, without signing fields,
    #   and is recorded as `complete`.
    async def fail_finalize(*args: object, **_: object) -> None:
        raise RuntimeError("signing failed")

    monkeypatch.setattr(chat_pipeline, "finalize_turn", fail_finalize)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    _, terminal = turn.events[-2]
    assert terminal == {
        "state": TerminalState.COMPLETE,
        "idempotency_key": _IDEMPOTENCY_KEY,
    }
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_an_answer_too_long_to_sign_completes_unsigned(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: An answer longer than `MAX_RESPONSE_CHARS` completes unsigned.
    # Situation: Synthesis streams more than `MAX_RESPONSE_CHARS` characters.
    # Expectation: The turn completes, and its terminal event carries no
    #   signing fields, so the browser leaves the turn out of later context.
    async def stream_long_answer() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", "x" * (MAX_RESPONSE_CHARS + 1))

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_long_answer()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    _, terminal = turn.events[-2]
    assert terminal == {
        "state": TerminalState.COMPLETE,
        "idempotency_key": _IDEMPOTENCY_KEY,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("is_retryable", [True, False])
async def test_failed_discovery_loop_ends_the_turn_before_synthesis(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, is_retryable: bool
) -> None:
    # Test: Fail-closed handling of a discovery loop failure.
    # Situation: The loop raises `McpLoopError` of type `mcp_timeout` with the
    #   given `is_retryable` flag.
    # Expectation: The turn ends in one `error` terminal event with the
    #   loop's message and `is_retryable` flag, never calls synthesis, and is
    #   recorded as `error` with `mcp_timeout`.
    _install_loop(
        monkeypatch,
        McpLoopError(
            ErrorType.MCP_TIMEOUT,
            "The data request took too long.",
            is_retryable=is_retryable,
        ),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    event, terminal = turn.events[-1]
    assert event == "terminal"
    assert terminal["state"] == TerminalState.ERROR
    assert terminal["error"] == "The data request took too long."
    assert terminal["reason"] == ErrorType.MCP_TIMEOUT
    assert terminal["is_retryable"] is is_retryable
    assert terminal["idempotency_key"] == _IDEMPOTENCY_KEY
    assert "hmac" not in terminal
    assert "window" not in terminal
    assert turn.list_event_names().count("terminal") == 1
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.ERROR, ErrorType.MCP_TIMEOUT)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_retryable", "expected_message"),
    [(True, SYNTHESIS_TRANSIENT_ERROR), (False, SYNTHESIS_FAILED)],
)
async def test_failed_synthesis_reports_a_fixed_message(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    is_retryable: bool,
    expected_message: str,
) -> None:
    # Test: The user-facing message of a failed synthesis request.
    # Situation: The synthesis request fails with upstream error text and
    #   the given `is_retryable` classification.
    # Expectation: The turn ends in an `error` terminal event whose message
    #   is the fixed transient or non-transient synthesis message rather than
    #   the upstream text, carries the same `is_retryable` flag, and is recorded
    #   as `error` with `synthesis_error`.
    upstream = "HTTP 500: upstream detail"

    async def fail_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        raise GeminiError(upstream, is_retryable=is_retryable)

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", fail_synthesis)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    event, terminal = turn.events[-1]
    assert event == "terminal"
    error_message = terminal["error"]
    assert isinstance(error_message, str)
    assert error_message == expected_message
    assert terminal["reason"] == ErrorType.SYNTHESIS_ERROR
    assert terminal["is_retryable"] is is_retryable
    assert upstream not in error_message
    assert turn.finished == [(TerminalState.ERROR, ErrorType.SYNTHESIS_ERROR)]


@pytest.mark.asyncio
async def test_a_chart_block_is_resolved_and_streamed_in_place(
    turn: _Turn,
) -> None:
    # Test: A chart block the model writes.
    # Situation: The answer holds a paragraph, a chart block over `t1`
    #   naming the one place the table has, and a closing paragraph.
    # Expectation: The blocks are streamed in order with the chart resolved
    #   to the wire shape, the signed answer is the two paragraphs joined by
    #   a blank line with the block stripped, no default chart is added,
    #   the chart contributes a state slot, the follow-ups are grounded in
    #   the variable and the chart's title, and telemetry counts one chart.
    turn.answer = (
        "France is growing.\n\n"
        '```chart\n{"kind": "line", "tables": ["t1"], '
        '"places": ["country/FRA"], "title": "Population of France"}\n```\n\n'
        "It reached 68 million in 2023."
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    chart = {**_DEFAULT_CHART, "title": "Population of France"}
    assert turn.list_blocks() == [
        {"index": 0, "type": "text", "markdown": "France is growing."},
        {"index": 1, "type": "chart", "chart": chart},
        {
            "index": 2,
            "type": "text",
            "markdown": "It reached 68 million in 2023.",
        },
    ]
    _, terminal = turn.events[-2]
    assert terminal["state_slots"] == _SCOPES
    stored = Turn.model_validate(
        {
            "turn_index": 0,
            "idempotency_key": _IDEMPOTENCY_KEY,
            "user_query": _QUESTION,
            "model_response": (
                "France is growing.\n\nIt reached 68 million in 2023."
            ),
            "state_slots": terminal["state_slots"],
            "hmac": terminal["hmac"],
        }
    )
    conversation_id = terminal["conversation_id"]
    next_request = _Request(
        "And Spain?", "key-2", [stored], conversation_id=conversation_id
    )
    assert load_transcript(next_request).turns == [stored]
    assert turn.follow_up_topics == [
        FollowUpTopics(
            reported=("Total Population in France", "Population of France")
        )
    ]
    assert turn.telemetry is not None
    assert turn.telemetry.charts_emitted == 1
    assert turn.telemetry.charts_rejected == 0


@pytest.mark.asyncio
async def test_a_rejected_chart_block_gives_way_to_the_default_chart(
    turn: _Turn,
) -> None:
    # Test: The default-chart floor after a rejected block.
    # Situation: The answer's one chart block names a table the turn never
    #   fetched.
    # Expectation: The block is dropped without a trace in the text, the
    #   default chart is appended after the prose, and telemetry counts one
    #   rejected and one emitted chart.
    turn.answer = (
        "France is growing.\n\n"
        '```chart\n{"kind": "line", "tables": ["t9"], "title": "Ghost"}\n```'
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_texts() == ["France is growing."]
    assert turn.list_charts() == [_DEFAULT_CHART]
    assert turn.telemetry is not None
    assert turn.telemetry.charts_emitted == 1
    assert turn.telemetry.charts_rejected == 1
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_chart_block_naming_an_unused_cached_table_is_rejected(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Rejecting a chart block that names a cached table outside the
    #   table inventory.
    # Situation: The loop caches an unused `t1` for Germany and `t2` for
    #   France, accepts a series specification over `t2` alone, and
    #   synthesis emits a chart block naming `t1`.
    # Expectation: The `t1` chart block is dropped, the default chart for
    #   `t2` is appended in its place, and telemetry counts one rejected
    #   and one emitted chart.
    unused = _make_table("t1", places=("country/DEU",))
    unused = replace(unused, table=replace(unused.table, facet_id="f_unused"))
    accepted = _make_table("t2", places=("country/FRA",))
    spec = AnalysisSpecification.model_validate(
        {
            "steps": [
                {"step_id": "s1", "script": "analyze_timeseries", "table": "t2"}
            ]
        }
    )

    async def run_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        **_: object,
    ) -> DiscoveryResult:
        cache.store_fetched(unused)
        cache.store_fetched(accepted)
        digest = await execute_specification(spec, cache)
        assert isinstance(digest, AnalysisDigest)
        return DiscoveryResult(specification=spec, digest=digest)

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_loop)
    turn.answer = (
        "France is growing.\n\n"
        '```chart\n{"kind": "line", "tables": ["t1"], '
        '"places": ["country/DEU"], "title": "Germany"}\n```'
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_texts() == ["France is growing."]
    assert turn.list_charts() == [_DEFAULT_CHART]
    assert turn.telemetry is not None
    assert turn.telemetry.charts_emitted == 1
    assert turn.telemetry.charts_rejected == 1
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_chart_block_on_a_no_data_turn_is_rejected(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Rejecting a chart block when the turn has no computed data.
    # Situation: A top-N turn ends at a bound with one state cohort table
    #   requesting four states with two dates for only one state, so its
    #   default `rank_cohort` step refuses (`has_data=False`) while `t1`
    #   stays cached, and synthesis emits a `line` chart block over `t1`.
    # Expectation: `data_status` reports `has_data=False`, no chart block is
    #   emitted, and telemetry counts zero emitted and one rejected chart.
    ranking = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": "top_n_ranking",
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(ranking)

    sparse = _make_state_cohort("t1", "Median_Income", "01 02 03 04")
    sparse = replace(
        sparse,
        table=replace(
            sparse.table,
            rows=(
                ObservationRow("geoId/01", "geoId/01", "2022", 1.0),
                ObservationRow("geoId/01", "geoId/01", "2023", 2.0),
            ),
        ),
    )
    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    _install_loop(monkeypatch, DiscoveryResult(truncated=True), sparse)
    turn.answer = (
        "State income data is sparse.\n\n"
        '```chart\n{"kind": "line", "tables": ["t1"], '
        '"places": ["geoId/01"], "title": "Sparse state"}\n```'
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_content_payloads("data_status") == [
        {"has_data": False, "truncated": True, "message": TRUNCATED_MESSAGE}
    ]
    assert turn.list_texts() == ["State income data is sparse."]
    assert turn.list_charts() == []
    assert turn.telemetry is not None
    assert turn.telemetry.charts_emitted == 0
    assert turn.telemetry.charts_rejected == 1
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
async def test_a_stalled_synthesis_stream_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The per-chunk idle timeout of the synthesis stream.
    # Situation: The timeout is shortened to 10 ms, and the stream yields
    #   one paragraph and then never yields again.
    # Expectation: The first paragraph is emitted as a text block, and the
    #   turn ends in an `error` terminal event with reason
    #   `synthesis_stream_error` rather than waiting on the stream.
    async def stream_stalled() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", "First paragraph.\n\n")
        await asyncio.Event().wait()

    async def start_stalled_synthesis(
        **_: object,
    ) -> AsyncGenerator[StreamChunk]:
        return stream_stalled()

    monkeypatch.setattr(chat_pipeline, "SYNTHESIS_CHUNK_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", start_stalled_synthesis
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_texts() == ["First paragraph."]
    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.SYNTHESIS_STREAM_ERROR
    assert terminal["error"] == SYNTHESIS_TRANSIENT_ERROR
    assert terminal["is_retryable"] is True
    assert turn.finished == [
        (TerminalState.ERROR, ErrorType.SYNTHESIS_STREAM_ERROR)
    ]


@pytest.mark.asyncio
async def test_a_synthesis_stream_stalled_on_open_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The first-chunk timeout when opening the synthesis stream.
    # Situation: `SYNTHESIS_CHUNK_TIMEOUT_SECONDS` is shortened to 10 ms,
    #   and `async_gemini_stream` stalls awaiting the first chunk.
    # Expectation: No block is emitted, and the turn ends in a retryable
    #   `error` terminal event with reason `synthesis_stream_error` and
    #   `SYNTHESIS_TRANSIENT_ERROR` rather than waiting for the HTTP timeout.
    async def hang_on_first_chunk(
        **_: object,
    ) -> AsyncGenerator[StreamChunk]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(chat_pipeline, "SYNTHESIS_CHUNK_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", hang_on_first_chunk
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_blocks() == []
    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.SYNTHESIS_STREAM_ERROR
    assert terminal["error"] == SYNTHESIS_TRANSIENT_ERROR
    assert terminal["is_retryable"] is True
    assert turn.finished == [
        (TerminalState.ERROR, ErrorType.SYNTHESIS_STREAM_ERROR)
    ]


@pytest.mark.asyncio
async def test_cancel_mid_turn_is_recorded_as_canceled(turn: _Turn) -> None:
    # Test: Cancellation while synthesis is streaming.
    # Situation: Synthesis is held open, and the turn is canceled once it
    #   has started.
    # Expectation: `CancelledError` is raised to the caller without a
    #   terminal event, and the turn is recorded as `canceled`.
    turn.synthesis_release.clear()
    task = await _start_and_wait_for(turn, "status")
    async with asyncio.timeout(1):
        while turn.synthesis_calls == 0:
            await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert "terminal" not in turn.list_event_names()
    assert turn.finished == [(TerminalState.CANCELED, None)]


@pytest.mark.asyncio
async def test_cancel_after_the_terminal_event_stays_complete(
    turn: _Turn,
) -> None:
    # Test: Cancellation while follow-ups are generated.
    # Situation: Follow-up generation is held open, and the turn is canceled
    #   after the terminal event has been emitted.
    # Expectation: The turn is recorded as `complete` because the answer was
    #   already delivered.
    turn.follow_ups_release.clear()
    task = await _start_and_wait_for(turn, "terminal")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert turn.finished == [(TerminalState.COMPLETE, None)]


def _get_only_terminal(turn: _Turn) -> JsonObject:
    """Returns the turn's single terminal payload and asserts it came last."""
    assert turn.list_event_names().count("terminal") == 1
    event, terminal = turn.events[-1]
    assert event == "terminal"
    return terminal


@pytest.mark.asyncio
async def test_missing_config_ends_the_turn_before_classify(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Fail-closed handling when the agent configuration is missing.
    # Situation: `load_config` returns `None`.
    # Expectation: The turn ends immediately in one `error` terminal event with
    #   reason `config_missing`, without calling classify, discovery, or
    #   synthesis.
    _use_config(monkeypatch, None)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert turn.list_event_names() == ["terminal"]
    assert terminal["state"] == TerminalState.ERROR
    assert terminal["reason"] == ErrorType.CONFIG_MISSING
    assert terminal["is_retryable"] is False
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.ERROR, ErrorType.CONFIG_MISSING)]


@pytest.mark.asyncio
async def test_no_mcp_tools_fails_the_turn_before_synthesis(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Fail-closed handling when no MCP tools are available.
    # Situation: MCP is enabled, but `async_get_tools` returns an empty list.
    # Expectation: The turn ends in a retryable `error` terminal event with
    #   reason `mcp_unavailable` and the high-traffic message, without calling
    #   synthesis.
    async def return_no_tools() -> list[mcp_client.McpTool]:
        return []

    monkeypatch.setattr(mcp_client, "async_get_tools", return_no_tools)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.MCP_UNAVAILABLE
    assert terminal["error"] == MCP_UNAVAILABLE
    assert terminal["is_retryable"] is True
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.ERROR, ErrorType.MCP_UNAVAILABLE)]


@pytest.mark.asyncio
async def test_a_slow_tool_list_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The timeout for fetching the MCP tool list.
    # Situation: `_MCP_TOOLS_TIMEOUT_SECONDS` is shortened to 10 ms and
    #   `async_get_tools` never returns.
    # Expectation: The turn ends in a retryable `error` terminal event with
    #   reason `mcp_timeout` and the transient tool-list message, without
    #   calling synthesis.
    async def hang_tools() -> list[mcp_client.McpTool]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(chat_pipeline, "_MCP_TOOLS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(mcp_client, "async_get_tools", hang_tools)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.MCP_TIMEOUT
    assert terminal["error"] == MCP_TOOLS_TIMEOUT
    assert terminal["is_retryable"] is True
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.ERROR, ErrorType.MCP_TIMEOUT)]


@pytest.mark.asyncio
async def test_a_tool_list_missing_required_tools_logs_one_warning(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Test: Missing required tools log a warning during discovery.
    # Situation: `async_get_tools` returns only `get_observations` and
    #   `search_indicators`, leaving four required tools missing.
    # Expectation: The discovery phase logs one warning naming the four
    #   missing tools, and the turn still completes.
    async def return_partial_tools() -> list[mcp_client.McpTool]:
        return [
            mcp_client.McpTool(
                name=name,
                description="",
                input_schema={"type": "object", "properties": {}},
            )
            for name in ("get_observations", "search_indicators")
        ]

    monkeypatch.setattr(mcp_client, "async_get_tools", return_partial_tools)

    with caplog.at_level(logging.WARNING, logger=capabilities.logger.name):
        await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    (warning,) = [
        record
        for record in caplog.records
        if record.name == capabilities.logger.name
    ]
    assert warning.levelno == logging.WARNING
    assert warning.getMessage().endswith(
        "missing required tools: get_child_observations, "
        "get_multi_entity_observations, get_variable_metadata, "
        "search_child_indicators"
    )
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.parametrize(
    ("raw_stream", "expected_charts_emitted"),
    [
        (" \n", 0),
        (
            '```chart\n{"kind": "line", "tables": ["t1"], '
            '"title": "Total Population"}\n```\n',
            1,
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_empty_synthesis_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    raw_stream: str,
    expected_charts_emitted: int,
) -> None:
    # Test: Fail-closed handling of synthesis output without prose text.
    # Situation: The synthesis stream finishes after yielding either only
    #   whitespace or only a chart block with no accompanying prose.
    # Expectation: The turn ends in a retryable `error` terminal event with
    #   reason `synthesis_empty` and the transient synthesis message, no text
    #   block or default chart is appended, and telemetry records
    #   `charts_emitted`.
    async def stream_blank() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", raw_stream)

    async def start_blank_synthesis(
        **_: object,
    ) -> AsyncGenerator[StreamChunk]:
        return stream_blank()

    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", start_blank_synthesis
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.SYNTHESIS_EMPTY
    assert terminal["error"] == SYNTHESIS_TRANSIENT_ERROR
    assert terminal["is_retryable"] is True
    assert turn.list_texts() == []
    assert len(turn.list_charts()) == expected_charts_emitted
    assert turn.telemetry is not None
    assert turn.telemetry.charts_emitted == expected_charts_emitted
    assert turn.finished == [(TerminalState.ERROR, ErrorType.SYNTHESIS_EMPTY)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_retryable", "expected_message"),
    [(True, SYNTHESIS_TRANSIENT_ERROR), (False, SYNTHESIS_FAILED)],
)
async def test_a_broken_synthesis_stream_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    is_retryable: bool,
    expected_message: str,
) -> None:
    # Test: Fail-closed handling of a synthesis stream that fails mid-stream.
    # Situation: The synthesis stream yields one paragraph and part of the
    #   next, then raises `GeminiStreamError` with upstream error text and the
    #   given `is_retryable` classification.
    # Expectation: The completed paragraph is emitted as a text block, the
    #   partial paragraph is not, and the turn ends in an `error` terminal
    #   event with reason `synthesis_stream_error`, the matching fixed
    #   message rather than the upstream text, and the same `is_retryable` flag.
    upstream = "HTTP 503: upstream detail"

    async def stream_broken() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", "First paragraph.\n\nAbout ")
        raise GeminiStreamError(upstream, is_retryable=is_retryable)

    async def start_broken_synthesis(
        **_: object,
    ) -> AsyncGenerator[StreamChunk]:
        return stream_broken()

    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", start_broken_synthesis
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_texts() == ["First paragraph."]
    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.SYNTHESIS_STREAM_ERROR
    assert terminal["error"] == expected_message
    assert terminal["is_retryable"] is is_retryable
    assert upstream not in str(terminal["error"])
    assert turn.finished == [
        (TerminalState.ERROR, ErrorType.SYNTHESIS_STREAM_ERROR)
    ]


@pytest.mark.asyncio
async def test_an_unexpected_exception_ends_the_turn_as_internal_error(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Catch-all handling for unexpected exceptions inside a phase.
    # Situation: Rendering the synthesis message raises an unexpected
    #   `RuntimeError` containing internal details.
    # Expectation: The turn ends in a retryable `error` terminal event with
    #   reason `internal_error` and the fixed internal-error message, because
    #   an unknown cause defaults to retryable.
    detail = "internal detail"

    def fail_render(*args: object) -> str:
        raise RuntimeError(detail)

    monkeypatch.setattr(chat_pipeline, "render_synthesis_message", fail_render)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.INTERNAL_ERROR
    assert terminal["error"] == INTERNAL_ERROR
    assert terminal["is_retryable"] is True
    assert turn.finished == [(TerminalState.ERROR, ErrorType.INTERNAL_ERROR)]


@pytest.mark.asyncio
async def test_a_follow_up_failure_leaves_the_turn_complete(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Test: Best-effort handling of follow-up question generation.
    # Situation: `generate_follow_up_questions` raises a `RuntimeError`
    #   after the terminal event has been emitted.
    # Expectation: The single terminal event is `complete`, no follow-ups are
    #   emitted, the turn is recorded as `complete`, and the failure is
    #   logged as one warning naming the exception type, without a traceback
    #   or the exception text.
    async def fail_follow_ups(
        question: str,
        topics: FollowUpTopics,
        config: AgentConfig,
        usage: TokenUsage,
    ) -> list[str]:
        raise RuntimeError("follow-up model failed")

    monkeypatch.setattr(
        chat_pipeline, "generate_follow_up_questions", fail_follow_ups
    )

    with caplog.at_level(logging.WARNING, logger=chat_pipeline.__name__):
        await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert _get_only_terminal(turn)["state"] == TerminalState.COMPLETE
    assert "follow_ups" not in turn.list_event_names()
    assert turn.finished == [(TerminalState.COMPLETE, None)]
    (record,) = [
        record
        for record in caplog.records
        if record.getMessage().startswith("Follow-up generation failed")
    ]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "Follow-up generation failed: RuntimeError"
    assert record.exc_info is None


def test_collect_follow_up_topics_leaves_processing_diagnostics_out() -> None:
    # Test: The missing-data notes that become follow-up topics.
    # Situation: A digest with no results carries a data-gap note, a
    #   step-failure diagnostic, a default-analysis diagnostic, and the
    #   generic no-observations fallback note, and no chart was shown.
    # Expectation: The turn reported nothing, so the data-gap note is the
    #   only topic, in the list of indicators the answer did not use.
    digest = AnalysisDigest(
        results=(),
        sources=(),
        missing_notes=(
            "No county breakdown of median income exists.",
            "An analysis step failed: the cohort has one place.",
            "The default analysis also failed: the table has no dates.",
            chat_pipeline._NO_OBSERVATIONS_NOTE,
        ),
    )
    discovery = chat_pipeline.DiscoveryPhaseResult(
        digest=digest,
        spec=None,
        has_data=False,
        tool_calls=[],
        sources=[],
        tables=(),
    )

    topics = chat_pipeline.collect_follow_up_topics(discovery, [])

    assert topics == FollowUpTopics(
        unused=("No county breakdown of median income exists.",)
    )


def test_collect_follow_up_topics_formats_scopes_and_deduplicates() -> None:
    # Test: Scope formatting, refused-step filtering, and deduplication in
    #   `collect_follow_up_topics`.
    # Situation: A digest holds an `OkScriptResult` over a four-place table,
    #   an `OkScriptResult` over a state cohort table, and a
    #   `RefusedScriptResult`, alongside two resolved charts and two data-gap
    #   notes that repeat earlier topics.
    # Expectation: Named places are capped at three, cohort tables use
    #   `" by State"`, refused steps are skipped, duplicate topics across
    #   results and chart titles are dropped in order, and the missing notes
    #   are left out because the turn reported data.
    multi_place = _make_table(
        "t1",
        places=(
            "country/FRA",
            "country/ESP",
            "country/ITA",
            "country/DEU",
        ),
    )
    cohort = _make_state_cohort("t2", "Median_Income", "01 02 03 04")
    refused = RefusedScriptResult(
        step_id="s3",
        script="rank_cohort",
        variables=("Count_Unemployment",),
        variable_names={"Count_Unemployment": "Unemployment"},
        provenance=Provenance(),
        variable_provenance={"Count_Unemployment": Provenance()},
        refusal_reason="no_observations",
    )
    digest = AnalysisDigest.from_results(
        (
            analyze_timeseries(multi_place.table, step_id="s1"),
            rank_cohort(cohort.table, step_id="s2"),
            refused,
        ),
        missing_notes=("Population Trend", "No county breakdown exists."),
    )
    discovery = chat_pipeline.DiscoveryPhaseResult(
        digest=digest,
        spec=None,
        has_data=True,
        tool_calls=[],
        sources=[],
        tables=(multi_place, cohort),
    )
    charts = [
        ResolvedLineChart(
            title="Median_Income by State",
            variable_dcids=("Median_Income",),
            scope=PlaceList(("geoId/01",)),
        ),
        ResolvedLineChart(
            title="Population Trend",
            variable_dcids=("Count_Person",),
            scope=PlaceList(("country/FRA",)),
        ),
    ]

    topics = chat_pipeline.collect_follow_up_topics(discovery, charts)

    assert topics == FollowUpTopics(
        reported=(
            "Total Population in Deu, Esp, France",
            "Median_Income by State",
            "Population Trend",
        )
    )


def test_collect_follow_up_topics_separates_unused_and_reported() -> None:
    # Test: The two follow-up topic lists.
    # Situation: The specification's `related` list names two indicators
    #   the answer did not use, a blank entry, and one that repeats a
    #   variable the digest computed figures for; the digest also carries a
    #   data-gap note.
    # Expectation: The two unused indicators form the first list, in order,
    #   without the blank entry; the computed variable appears only in the
    #   list of reported indicators; and the data-gap note is left out
    #   because the turn reported data.
    table = _make_table("t1")
    digest = AnalysisDigest.from_results(
        (analyze_timeseries(table.table, step_id="s1"),),
        missing_notes=("No antenatal care data exists for France.",),
    )
    (computed_topic,) = chat_pipeline.collect_follow_up_topics(
        chat_pipeline.DiscoveryPhaseResult(
            digest=digest, has_data=True, tables=(table,)
        ),
        [],
    ).reported
    spec = AnalysisSpecification.model_validate(
        {
            "steps": [
                {"step_id": "s1", "script": "analyze_timeseries", "table": "t1"}
            ],
            "related": [
                "maternal mortality",
                "  ",
                "births attended by skilled health staff",
                computed_topic,
            ],
        }
    )
    discovery = chat_pipeline.DiscoveryPhaseResult(
        digest=digest,
        spec=spec,
        has_data=True,
        tables=(table,),
    )

    topics = chat_pipeline.collect_follow_up_topics(discovery, [])

    assert topics == FollowUpTopics(
        unused=(
            "maternal mortality",
            "births attended by skilled health staff",
        ),
        reported=(computed_topic,),
    )


@pytest.mark.asyncio
async def test_the_classify_phase_opens_the_stream_and_guides_the_turn(
    turn: _Turn,
) -> None:
    # Test: The classified outcome of the classify phase.
    # Situation: The classifier admits the query as a single-point lookup
    #   and every later phase succeeds.
    # Expectation: The stream opens with a `classify` status frame followed
    #   by the `discovery` one, the classification reaches the discovery
    #   loop, the synthesis system instruction opens with the prompt,
    #   carries the synthesis contract, and ends with the synthesis half of
    #   the pattern's directive, and telemetry records the pattern and the
    #   classify phase duration.
    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[0] == (
        "status",
        {"phase": "classify", "message": CLASSIFY_STATUS},
    )
    statuses = [
        data["phase"] for event, data in turn.events if event == "status"
    ]
    assert statuses[:2] == ["classify", "discovery"]
    assert turn.loop_classifications == [_CLASSIFICATION]
    (instruction,) = turn.synthesis_instructions
    assert instruction.startswith(
        f"Write prose.\n\n{load_prompt_contract('synthesis')}"
    )
    assert instruction.endswith(
        build_pattern_directive(_CLASSIFICATION, "synthesis")
    )
    assert turn.telemetry is not None
    assert turn.telemetry.pattern == "single_point"
    assert "classify" in turn.telemetry.phase_durations_ms
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        (RefusedReason.ADVERSARIAL, REFUSED_MESSAGE),
        (
            RefusedReason.OFF_DOMAIN,
            'The topic "brand-specific coffee prices" falls outside the '
            "public statistics Data Commons is built to explore. Try asking "
            "about statistics on population, the economy, health, climate, "
            "or society for any country, state, or city.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_refusal_ends_the_turn_in_one_refused_frame(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    reason: RefusedReason,
    message: str,
) -> None:
    # Test: The refused outcome of the classify phase.
    # Situation: The classify phase refuses the query as adversarial or as
    #   off-domain.
    # Expectation: The stream is the `classify` status frame and one
    #   `refused` terminal frame carrying the idempotency key, the reason,
    #   and the message, with no `error` key and no signing fields; no
    #   discovery loop or synthesis runs; the turn is recorded as `refused`
    #   with the reason and without a pattern.
    async def refuse_classify(*args: object, **_: object) -> Admitted:
        raise TurnRefusedError(reason, message)

    monkeypatch.setattr(chat_pipeline, "classify_query", refuse_classify)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_event_names() == ["status", "terminal"]
    assert turn.events[1][1] == {
        "state": TerminalState.REFUSED,
        "idempotency_key": _IDEMPOTENCY_KEY,
        "reason": reason,
        "message": message,
    }
    assert turn.loop_classifications == []
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.REFUSED, reason)]
    assert turn.telemetry is not None
    assert turn.telemetry.pattern is None


@pytest.mark.asyncio
async def test_a_clarification_is_streamed_and_signed_with_empty_slots(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The clarification outcome of the classify phase.
    # Situation: The classifier asks which Georgia the user means.
    # Expectation: The question is emitted as the one text block, the turn
    #   ends in a signed `complete` frame with empty state slots, a
    #   one-turn window, and the transcript's conversation ID, no data,
    #   sources, charts, or follow-ups are emitted, no discovery loop or
    #   synthesis runs, the pattern is recorded, and the next request
    #   carrying the turn verifies.
    async def clarify_classify(*args: object, **_: object) -> Clarification:
        return Clarification(_CLARIFICATION_QUESTION, _CLASSIFICATION)

    monkeypatch.setattr(chat_pipeline, "classify_query", clarify_classify)
    question = "What is the population of Georgia?"
    transcript = Transcript(
        turns=[],
        compacted_summary=None,
        conversation_id=_CONVERSATION_ID,
        current_query=question,
        current_idempotency_key=_IDEMPOTENCY_KEY,
    )

    await chat_pipeline.run_turn(transcript, turn.emit)

    assert turn.list_event_names() == ["status", "content", "terminal"]
    assert turn.events[1][1] == {
        "block": {
            "index": 0,
            "type": "text",
            "markdown": _CLARIFICATION_QUESTION,
        }
    }
    terminal = turn.events[2][1]
    assert terminal["state"] == TerminalState.COMPLETE
    assert terminal["turn_index"] == 0
    assert terminal["state_slots"] == {"scopes": []}
    assert terminal["window"] == [
        {
            "turn_index": 0,
            "idempotency_key": _IDEMPOTENCY_KEY,
            "hmac": terminal["hmac"],
        }
    ]
    assert turn.loop_classifications == []
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.COMPLETE, None)]
    assert turn.telemetry is not None
    assert turn.telemetry.pattern == "single_point"
    stored = Turn.model_validate(
        {
            "turn_index": terminal["turn_index"],
            "idempotency_key": terminal["idempotency_key"],
            "user_query": question,
            "model_response": _CLARIFICATION_QUESTION,
            "state_slots": terminal["state_slots"],
            "hmac": terminal["hmac"],
        }
    )
    conversation_id = terminal["conversation_id"]
    assert conversation_id == _CONVERSATION_ID
    loaded = load_transcript(
        _Request(
            "The country", "key-2", [stored], conversation_id=conversation_id
        )
    )
    assert loaded.turns == [stored]


@pytest.mark.parametrize(
    ("error_type", "is_retryable", "environment_message", "expected_message"),
    [
        pytest.param(
            ErrorType.MODEL_ARMOR_UNAVAILABLE,
            True,
            None,
            SCREENING_UNAVAILABLE,
            id="model-armor-retryable",
        ),
        pytest.param(
            ErrorType.MODEL_ARMOR_UNAVAILABLE,
            False,
            None,
            _CLOSED,
            id="model-armor-permanent-with-configured-message",
        ),
        pytest.param(
            ErrorType.CLASSIFIER_UNAVAILABLE,
            True,
            _CLOSED_OVERRIDE,
            SCREENING_UNAVAILABLE,
            id="classifier-retryable-with-environment-override",
        ),
        pytest.param(
            ErrorType.CLASSIFIER_UNAVAILABLE,
            False,
            None,
            _CLOSED,
            id="classifier-permanent-with-configured-message",
        ),
        pytest.param(
            ErrorType.CLASSIFIER_UNAVAILABLE,
            False,
            _CLOSED_OVERRIDE,
            _CLOSED_OVERRIDE,
            id="classifier-permanent-with-environment-override",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_query_that_cannot_be_screened_ends_the_turn_in_an_error(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    error_type: ErrorType,
    is_retryable: bool,
    environment_message: str | None,
    expected_message: str,
) -> None:
    # Test: The error outcome of the classify phase.
    # Situation: The configuration sets `chat.unavailable_message`, with or
    #   without an `UNAVAILABLE_MESSAGE` override, and the classify phase
    #   raises `ScreeningUnavailableError` with `model_armor_unavailable` or
    #   `classifier_unavailable`, marked retryable or permanent.
    # Expectation: The stream is the `classify` status frame and one `error`
    #   terminal frame carrying the idempotency key, the error type as
    #   `reason`, and the retry flag. A retryable failure carries
    #   `SCREENING_UNAVAILABLE`, and a permanent failure carries the
    #   effective unavailable message. The MCP tool list, the discovery
    #   loop, synthesis, and the follow-up call do not run, and the turn is
    #   recorded as `error` with the error type and without a pattern.
    async def fail_screening(*args: object, **_: object) -> Admitted:
        raise ScreeningUnavailableError(
            error_type, "The query was not screened", is_retryable=is_retryable
        )

    async def fail_tools() -> list[mcp_client.McpTool]:
        pytest.fail("async_get_tools should not run after a failed screening")

    _use_config(
        monkeypatch,
        AgentConfig(chat=ChatConfig(unavailable_message=_CLOSED)),
    )
    if environment_message is not None:
        monkeypatch.setenv(UNAVAILABLE_MESSAGE_ENV, environment_message)
    monkeypatch.setattr(chat_pipeline, "classify_query", fail_screening)
    monkeypatch.setattr(mcp_client, "async_get_tools", fail_tools)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_event_names() == ["status", "terminal"]
    assert turn.events[1][1] == {
        "state": TerminalState.ERROR,
        "idempotency_key": _IDEMPOTENCY_KEY,
        "error": expected_message,
        "reason": error_type,
        "is_retryable": is_retryable,
    }
    assert turn.loop_classifications == []
    assert turn.synthesis_calls == 0
    assert turn.follow_up_topics == []
    assert turn.finished == [(TerminalState.ERROR, error_type)]
    assert turn.telemetry is not None
    assert turn.telemetry.pattern is None


@pytest.mark.parametrize(
    "phase_call", ["classify_query", "execute_discovery_loop"]
)
@pytest.mark.asyncio
async def test_a_blocked_call_before_synthesis_refuses_the_turn(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, phase_call: str
) -> None:
    # Test: Central handling of a blocked model call in `run_turn`.
    # Situation: `classify_query` or `execute_discovery_loop` raises
    #   `GeminiBlockedError("PROHIBITED_CONTENT")`.
    # Expectation: The turn ends in a `refused` terminal frame with reason
    #   `safety_blocked` and the fixed message, synthesis never runs, and
    #   the turn is recorded as `refused` with `safety_blocked`.
    async def raise_blocked(*args: object, **_: object) -> None:
        raise GeminiBlockedError("PROHIBITED_CONTENT")

    monkeypatch.setattr(chat_pipeline, phase_call, raise_blocked)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert terminal["state"] == TerminalState.REFUSED
    assert terminal["reason"] == RefusedReason.SAFETY_BLOCKED
    assert terminal["message"] == SAFETY_REFUSED_MESSAGE
    assert "error" not in terminal
    assert turn.synthesis_calls == 0
    assert turn.finished == [
        (TerminalState.REFUSED, RefusedReason.SAFETY_BLOCKED)
    ]


@pytest.mark.asyncio
async def test_a_blocked_synthesis_prompt_refuses_the_turn(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Mapping of a blocked prompt in synthesis.
    # Situation: The synthesis request is blocked before any text streams.
    # Expectation: No block is emitted, the turn ends in a `refused`
    #   terminal frame with reason `safety_blocked`, and it is recorded as
    #   `refused` with `safety_blocked`.
    async def raise_blocked_synthesis(
        **_: object,
    ) -> AsyncGenerator[StreamChunk]:
        raise GeminiBlockedError("SAFETY")

    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", raise_blocked_synthesis
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_blocks() == []
    terminal = _get_only_terminal(turn)
    assert terminal["state"] == TerminalState.REFUSED
    assert terminal["reason"] == RefusedReason.SAFETY_BLOCKED
    assert turn.finished == [
        (TerminalState.REFUSED, RefusedReason.SAFETY_BLOCKED)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunk",
    [
        pytest.param(
            StreamChunk("thought", "Reviewing data."),
            id="after_thought",
        ),
        pytest.param(
            StreamChunk("text", "Unfinished first paragraph"),
            id="after_buffered_text_before_block",
        ),
    ],
)
async def test_a_synthesis_stream_blocked_before_any_block_refuses_the_turn(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, chunk: StreamChunk
) -> None:
    # Test: Mid-stream safety block in `run_synthesis_phase` before any answer
    #   block has been emitted.
    # Situation: The synthesis stream yields either a thought chunk or partial
    #   paragraph text that has not yet completed a block, and then raises
    #   `GeminiBlockedError("SAFETY")`.
    # Expectation: No `content {block}` frame is emitted, the turn ends in a
    #   `refused` terminal frame with `reason="safety_blocked"`, and telemetry
    #   records `("refused", "safety_blocked")`.
    async def stream_blocked() -> AsyncGenerator[StreamChunk]:
        yield chunk
        raise GeminiBlockedError("SAFETY")

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_blocked()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    if chunk.kind == "thought":
        assert (
            "thought",
            {"thought": "Reviewing data.", "phase": "synthesis"},
        ) in turn.events
    assert turn.list_blocks() == []
    terminal = _get_only_terminal(turn)
    assert terminal["state"] == TerminalState.REFUSED
    assert terminal["reason"] == RefusedReason.SAFETY_BLOCKED
    assert terminal["message"] == SAFETY_REFUSED_MESSAGE
    assert turn.finished == [
        (TerminalState.REFUSED, RefusedReason.SAFETY_BLOCKED)
    ]


@pytest.mark.asyncio
async def test_a_synthesis_stream_blocked_after_text_fails_as_stream_error(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Mid-stream safety block in `run_synthesis_phase` after answer text.
    # Situation: The synthesis stream yields one paragraph and part of the next,
    #   then raises `GeminiBlockedError("SAFETY")`.
    # Expectation: The completed paragraph is emitted as a text block, and the
    #   turn ends in a non-retryable `error` terminal frame with
    #   `reason="synthesis_stream_error"` and `SYNTHESIS_FAILED` rather than
    #   `refused`.
    async def stream_blocked_after_text() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", "First paragraph.\n\nAbout ")
        raise GeminiBlockedError("SAFETY")

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_blocked_after_text()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_texts() == ["First paragraph."]
    terminal = _get_only_terminal(turn)
    assert terminal["state"] == TerminalState.ERROR
    assert terminal["reason"] == ErrorType.SYNTHESIS_STREAM_ERROR
    assert terminal["error"] == SYNTHESIS_FAILED
    assert terminal["is_retryable"] is False
    assert turn.finished == [
        (TerminalState.ERROR, ErrorType.SYNTHESIS_STREAM_ERROR)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unavailable_message", "expected_message"),
    [
        pytest.param(None, DEFAULT_UNAVAILABLE_MESSAGE, id="default message"),
        pytest.param(
            " Back at noon. ", "Back at noon.", id="environment message"
        ),
    ],
)
async def test_run_turn_aborts_immediately_when_chat_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    unavailable_message: str | None,
    expected_message: str,
) -> None:
    # Test: `ENABLE_CHAT` off switch in `run_turn`.
    # Situation: `ENABLE_CHAT` is set to `"false"`, and `UNAVAILABLE_MESSAGE`
    #   is unset or set to a padded message.
    # Expectation: `run_turn` emits only a single non-retryable `error`
    #   terminal frame with `reason="chat_disabled"` and the default or
    #   stripped environment message, makes no classifier, MCP, or synthesis
    #   calls, and records `("refused", "chat_disabled")` in telemetry so
    #   disabled turns are logged at INFO rather than ERROR.
    monkeypatch.setenv(ENABLE_CHAT_ENV, "false")
    if unavailable_message is not None:
        monkeypatch.setenv(UNAVAILABLE_MESSAGE_ENV, unavailable_message)

    async def fail_classify(*args: object, **_: object) -> Admitted:
        pytest.fail("classify_query should not run when chat is disabled")

    async def fail_tools() -> list[mcp_client.McpTool]:
        pytest.fail("async_get_tools should not run when chat is disabled")

    monkeypatch.setattr(chat_pipeline, "classify_query", fail_classify)
    monkeypatch.setattr(mcp_client, "async_get_tools", fail_tools)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events == [
        (
            "terminal",
            {
                "state": TerminalState.ERROR,
                "idempotency_key": _IDEMPOTENCY_KEY,
                "error": expected_message,
                "reason": ErrorType.CHAT_DISABLED,
                "is_retryable": False,
            },
        )
    ]
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.REFUSED, ErrorType.CHAT_DISABLED)]


@pytest.mark.asyncio
async def test_enable_chat_false_refuses_the_turn_without_a_config(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Precedence of the `ENABLE_CHAT` off switch over a missing
    #   configuration.
    # Situation: `ENABLE_CHAT` is `"false"` and `load_config` returns `None`.
    # Expectation: The turn ends with reason `chat_disabled`, the default
    #   message, and `is_retryable` false rather than `config_missing`.
    monkeypatch.setenv(ENABLE_CHAT_ENV, "false")
    _use_config(monkeypatch, None)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.CHAT_DISABLED
    assert terminal["error"] == DEFAULT_UNAVAILABLE_MESSAGE
    assert terminal["is_retryable"] is False
    assert turn.finished == [(TerminalState.REFUSED, ErrorType.CHAT_DISABLED)]


@pytest.mark.asyncio
async def test_config_chat_disabled_refuses_the_turn_with_its_message(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: `chat.enabled` set to `False` in the configuration.
    # Situation: `ENABLE_CHAT` is unset, and the loaded configuration
    #   disables chat with a custom `unavailable_message`.
    # Expectation: The turn ends in one non-retryable `error` terminal frame
    #   carrying the configured message and reason `chat_disabled`, without a
    #   classifier or synthesis call.
    _use_config(
        monkeypatch,
        AgentConfig(
            chat=ChatConfig(enabled=False, unavailable_message=_CLOSED)
        ),
    )

    async def fail_classify(*args: object, **_: object) -> Admitted:
        pytest.fail("classify_query should not run when chat is disabled")

    monkeypatch.setattr(chat_pipeline, "classify_query", fail_classify)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_event_names() == ["terminal"]
    terminal = _get_only_terminal(turn)
    assert terminal["error"] == _CLOSED
    assert terminal["reason"] == ErrorType.CHAT_DISABLED
    assert terminal["is_retryable"] is False
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.REFUSED, ErrorType.CHAT_DISABLED)]


@pytest.mark.asyncio
async def test_enable_chat_true_overrides_a_disabled_config(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: `ENABLE_CHAT=true` overriding `chat.enabled` set to `False`.
    # Situation: The loaded configuration disables chat, and `ENABLE_CHAT` is
    #   `"true"`.
    # Expectation: The turn runs to a `complete` terminal frame.
    monkeypatch.setenv(ENABLE_CHAT_ENV, "true")
    _use_config(
        monkeypatch,
        AgentConfig(
            prompts=Prompts(discovery="Gather data.", synthesis="Write prose."),
            chat=ChatConfig(enabled=False, unavailable_message=_CLOSED),
        ),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminals = [data for event, data in turn.events if event == "terminal"]
    assert [terminal["state"] for terminal in terminals] == [
        TerminalState.COMPLETE
    ]
    assert turn.synthesis_calls == 1
    assert turn.finished == [(TerminalState.COMPLETE, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("budget_env", "expected_reason"),
    [
        pytest.param(
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED,
            id="daily",
        ),
        pytest.param(
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED,
            id="hourly",
        ),
    ],
)
@pytest.mark.parametrize(
    ("unavailable_message", "expected_message"),
    [
        pytest.param(None, DEFAULT_UNAVAILABLE_MESSAGE, id="default message"),
        pytest.param(
            " Back at noon. ", "Back at noon.", id="environment message"
        ),
    ],
)
async def test_run_turn_aborts_immediately_when_token_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    budget_env: str,
    expected_reason: ErrorType,
    unavailable_message: str | None,
    expected_message: str,
) -> None:
    # Test: Pre-turn daily and hourly token budget lockout in `run_turn`.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` or
    #   `HOURLY_TOKEN_BUDGET_PER_INSTANCE` is configured and exhausted, config
    #   is missing, `DEBUG_REPORT` is `"on"`, and `UNAVAILABLE_MESSAGE` is
    #   unset or padded.
    # Expectation: `run_turn` emits only a single non-retryable `error`
    #   terminal frame with the matching exhaustion reason and effective
    #   unavailable message, omits `debug_report`, makes no classifier, MCP, or
    #   synthesis calls, and records `("refused", expected_reason)`.
    monkeypatch.setenv(budget_env, "100")
    monkeypatch.setenv(DEBUG_REPORT_ENV, "on")
    if unavailable_message is not None:
        monkeypatch.setenv(UNAVAILABLE_MESSAGE_ENV, unavailable_message)
    _use_config(monkeypatch, None)
    record_token_usage(100)

    async def fail_classify(*args: object, **_: object) -> Admitted:
        pytest.fail("classify_query should not run when budget is exhausted")

    async def fail_tools() -> list[mcp_client.McpTool]:
        pytest.fail("async_get_tools should not run when budget is exhausted")

    monkeypatch.setattr(chat_pipeline, "classify_query", fail_classify)
    monkeypatch.setattr(mcp_client, "async_get_tools", fail_tools)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit, request_debug=True)

    assert turn.events == [
        (
            "terminal",
            {
                "state": TerminalState.ERROR,
                "idempotency_key": _IDEMPOTENCY_KEY,
                "error": expected_message,
                "reason": expected_reason,
                "is_retryable": False,
            },
        )
    ]
    assert turn.synthesis_calls == 0
    assert turn.finished == [(TerminalState.REFUSED, expected_reason)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disable_chat", "daily_limit", "hourly_limit", "expected_reason"),
    [
        pytest.param(
            True,
            "100",
            "100",
            ErrorType.CHAT_DISABLED,
            id="chat-disabled-over-both",
        ),
        pytest.param(
            False,
            "100",
            "100",
            ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED,
            id="daily-over-hourly",
        ),
        pytest.param(
            False,
            "200",
            "100",
            ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED,
            id="hourly-alone",
        ),
    ],
)
async def test_pre_turn_refusal_precedence_orders_chat_daily_then_hourly(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    disable_chat: bool,
    daily_limit: str,
    hourly_limit: str,
    expected_reason: ErrorType,
) -> None:
    # Test: Precedence among `chat_disabled`, daily budget, and hourly budget.
    # Situation: 100 tokens are recorded against configured daily and hourly
    #   caps, with `ENABLE_CHAT=false` or enabled.
    # Expectation: `run_turn` reports `chat_disabled` >
    #   `daily_token_budget_exhausted` > `hourly_token_budget_exhausted`.
    if disable_chat:
        monkeypatch.setenv(ENABLE_CHAT_ENV, "false")
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, daily_limit)
    monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, hourly_limit)
    record_token_usage(100)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == expected_reason
    assert turn.finished == [(TerminalState.REFUSED, expected_reason)]


@pytest.mark.asyncio
async def test_completed_turn_records_tokens_and_refuses_next_turn_at_cap(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: End-to-end token accumulation and cap enforcement across turns.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is 100, and the first turn
    #   spends 100 total tokens during classification before completing.
    # Expectation: The first turn completes and records its 100 tokens; the
    #   next turn short-circuits with `daily_token_budget_exhausted` before
    #   calling `classify_query` or synthesis, even if config is missing.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
    classify_calls = 0

    async def classify_with_tokens(
        transcript: Transcript,
        loaded_config: AgentConfig,
        telemetry: TurnTelemetry,
    ) -> Admitted:
        nonlocal classify_calls
        classify_calls += 1
        _ = (transcript, loaded_config)
        telemetry.tokens.add(
            TokenCounts(prompt=60, candidates=30, thoughts=10, total=100),
            role=GeminiRole.CLASSIFY,
            model="gemini-3.5-flash-lite",
        )
        return Admitted(_CLASSIFICATION)

    monkeypatch.setattr(chat_pipeline, "classify_query", classify_with_tokens)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)
    assert turn.finished == [(TerminalState.COMPLETE, None)]
    assert classify_calls == 1
    assert turn.synthesis_calls == 1

    turn.events.clear()
    turn.finished.clear()
    _use_config(monkeypatch, None)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)
    terminal = _get_only_terminal(turn)
    assert terminal["reason"] == ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    assert terminal["error"] == DEFAULT_UNAVAILABLE_MESSAGE
    assert terminal["is_retryable"] is False
    assert classify_calls == 1
    assert turn.synthesis_calls == 1
    assert turn.finished == [
        (TerminalState.REFUSED, ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED)
    ]


@pytest.mark.asyncio
async def test_failed_turn_still_records_spent_tokens_in_budget(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Token accounting when a turn fails mid-flight.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is 50; classification spends
    #   50 tokens and the discovery phase then fails with `McpLoopError`.
    # Expectation: The turn ends in `error`, and the 50 spent tokens are still
    #   recorded so the daily budget is exhausted.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "50")

    async def classify_with_tokens(
        transcript: Transcript,
        loaded_config: AgentConfig,
        telemetry: TurnTelemetry,
    ) -> Admitted:
        _ = (transcript, loaded_config)
        telemetry.tokens.add(
            TokenCounts(prompt=30, candidates=20, thoughts=0, total=50)
        )
        return Admitted(_CLASSIFICATION)

    monkeypatch.setattr(chat_pipeline, "classify_query", classify_with_tokens)
    _install_loop(
        monkeypatch,
        McpLoopError(
            ErrorType.MCP_UNAVAILABLE, MCP_UNAVAILABLE, is_retryable=True
        ),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )
    assert turn.finished == [(TerminalState.ERROR, ErrorType.MCP_UNAVAILABLE)]


@pytest.mark.asyncio
async def test_canceled_turn_still_records_spent_tokens_in_budget(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Token accounting when a turn is canceled mid-flight.
    # Situation: `DAILY_TOKEN_BUDGET_PER_INSTANCE` is 50; classification spends
    #   50 tokens and the turn is canceled while awaiting synthesis.
    # Expectation: `asyncio.CancelledError` propagates, and the 50 spent tokens
    #   are still recorded so the daily budget is exhausted.
    monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "50")
    synthesis_started = asyncio.Event()

    async def classify_with_tokens(
        transcript: Transcript,
        loaded_config: AgentConfig,
        telemetry: TurnTelemetry,
    ) -> Admitted:
        _ = (transcript, loaded_config)
        telemetry.tokens.add(
            TokenCounts(prompt=30, candidates=20, thoughts=0, total=50)
        )
        return Admitted(_CLASSIFICATION)

    async def stalled_stream() -> AsyncGenerator[StreamChunk]:
        synthesis_started.set()
        await asyncio.Event().wait()
        yield StreamChunk("text", "")

    async def wait_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stalled_stream()

    monkeypatch.setattr(chat_pipeline, "classify_query", classify_with_tokens)
    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", wait_synthesis)

    task = asyncio.create_task(chat_pipeline.run_turn(_TRANSCRIPT, turn.emit))
    async with asyncio.timeout(1):
        await synthesis_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert (
        get_exhausted_budget_reason() is ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED
    )
    assert turn.finished == [(TerminalState.CANCELED, None)]


# The serialized frames of a complete turn whose stubs also report a thought
# from discovery and from synthesis. The HMAC is deterministic because the
# `signing_secret` fixture fixes the signing key.
_WIRE_HMAC = "7c5d9d083f1a8c2f44ba055611be041b5a8cf0525c314fc7d7a6c813e0019eba"
_WIRE_FRAMES: list[tuple[EventName, str]] = [
    (
        "status",
        '{"phase": "classify", "message": "Understanding the question..."}',
    ),
    ("status", '{"phase": "discovery", "message": "Querying data tools..."}'),
    (
        "thought",
        '{"thought": "Looking up France.", "phase": "discovery", "round": 1}',
    ),
    (
        "content",
        '{"tool_call": {"name": "fetch_observations", "arguments": '
        '{"variable_dcid": "Count_Person", "place_dcids": ["country/FRA"]}, '
        '"result": "{\\"table_id\\": \\"t1\\", \\"row_count\\": 2}", '
        '"status": "success"}}',
    ),
    (
        "content",
        '{"data_status": {"has_data": true, "truncated": false, '
        '"message": null}}',
    ),
    ("content", '{"sources": [{"name": "INSEE", "url": "https://insee.fr/"}]}'),
    ("status", '{"phase": "synthesis", "message": "Generating response..."}'),
    ("thought", '{"thought": "Writing the answer.", "phase": "synthesis"}'),
    (
        "content",
        '{"block": {"index": 0, "type": "text", '
        '"markdown": "About 68 million."}}',
    ),
    (
        "content",
        '{"block": {"index": 1, "type": "chart", "chart": '
        '{"viz_type": "line", "title": "Total Population", '
        '"variable_dcids": ["Count_Person"], '
        '"place_dcids": ["country/FRA"], '
        '"facet_ids": {"Count_Person": "f1"}}, "standalone": true}}',
    ),
    (
        "terminal",
        '{"state": "complete", "idempotency_key": "test-idempotency-key", '
        f'"turn_index": 0, "hmac": "{_WIRE_HMAC}", "state_slots": '
        '{"scopes": [{"places": {"country/FRA": "France"}, '
        '"parent_place": null, "child_place_type": null, "variables": '
        '{"Count_Person": "Total Population"}, "date_range": '
        '["2022", "2023"]}, {"places": {"country/FRA": "France"}, '
        '"parent_place": null, "child_place_type": null, "variables": '
        '{"Count_Person": "Total Population"}, "date_range": null}]}, '
        f'"compacted_summary": null, "conversation_id": "{_CONVERSATION_ID}", '
        '"window": '
        '[{"turn_index": 0, "idempotency_key": "test-idempotency-key", '
        f'"hmac": "{_WIRE_HMAC}"}}]}}',
    ),
    ("follow_ups", '{"follow_up_questions": ["And Spain?"]}'),
]


@pytest.mark.asyncio
async def test_a_complete_turn_serializes_to_the_recorded_frames(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Wire equivalence of a complete turn.
    # Situation: Every phase succeeds, and the discovery loop and synthesis
    #   each report one thought, so the turn emits every frame type of a
    #   complete turn.
    # Expectation: The event names and the JSON `data` strings, serialized
    #   as the chat route serializes them, equal the recorded sequence.
    async def run_discovery(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        thought_callback: ThoughtCallback,
        **_: object,
    ) -> DiscoveryResult:
        thought_callback("Looking up France.", 1)
        return await _run_accepted_loop(cache)

    async def stream_answer() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("thought", "Writing the answer.")
        yield StreamChunk("text", _ANSWER)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_answer()

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_discovery)
    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    serialized = [(event, json.dumps(data)) for event, data in turn.events]
    assert serialized == _WIRE_FRAMES


@pytest.mark.asyncio
async def test_every_phase_of_a_turn_reads_one_pinned_date(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The date the phases of one turn read.
    # Situation: The current date advances on every read, and the first and
    #   last phases of a turn (classification and follow-ups) each read
    #   `get_current_date`.
    # Expectation: Both phases read the date pinned when the turn started,
    #   and a read after the turn sees the date advance again.
    readings = iter(f"date {index}" for index in range(10))
    monkeypatch.setattr(config, "_format_current_date", lambda: next(readings))
    seen: list[str] = []

    async def classify(*args: object, **_: object) -> Admitted:
        seen.append(config.get_current_date())
        await asyncio.sleep(0)
        seen.append(config.get_current_date())
        return Admitted(_CLASSIFICATION)

    async def run_follow_ups(*args: object, **_: object) -> None:
        seen.append(config.get_current_date())

    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    monkeypatch.setattr(chat_pipeline, "run_followups", run_follow_ups)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.finished == [(TerminalState.COMPLETE, None)]
    assert seen == ["date 0", "date 0", "date 0"]
    assert config.get_current_date() == "date 1"


@pytest.mark.asyncio
async def test_synthesis_opens_the_current_request_with_the_pinned_date(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The current date in the synthesis request.
    # Situation: The turn starts on 2031-02-03, and the transcript holds one
    #   earlier turn.
    # Expectation: The final user message of the synthesis request has two
    #   text parts: the date line of the pinned date, and then the request
    #   text with the user query. Neither the earlier messages nor the
    #   system instruction contain the date.
    monkeypatch.setattr(config, "_format_current_date", lambda: "2031-02-03")
    earlier = Turn(
        turn_index=0,
        idempotency_key="key-0",
        user_query="Population of Spain?",
        model_response="About 48 million.",
        state_slots=ConversationStateSlots(),
        hmac="0" * 64,
    )
    follow_up_transcript = replace(_TRANSCRIPT, turns=[earlier])

    await chat_pipeline.run_turn(follow_up_transcript, turn.emit)

    date_part, request_part = turn.list_synthesis_parts()
    assert date_part == f"{CURRENT_DATE_LABEL} 2031-02-03\n\n"
    assert request_part.startswith(f"User Query: {_QUESTION}")
    (messages,) = turn.synthesis_messages
    (instruction,) = turn.synthesis_instructions
    assert "2031-02-03" not in f"{messages[:-1]!r}{instruction}"


@pytest.mark.asyncio
async def test_classification_opens_its_system_instruction_with_the_pinned_date(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The current date in the classify request of a turn.
    # Situation: The turn starts on 2031-02-03, the `classify` prompt is
    #   configured, and classification runs with only its model call and its
    #   Model Armor screening replaced.
    # Expectation: The turn makes one classify request. Its system
    #   instruction is the `**Current Date**` line of the pinned date
    #   followed by the configured prompt, and its one message holds the
    #   query alone.
    monkeypatch.setattr(config, "_format_current_date", lambda: "2031-02-03")
    _use_config(
        monkeypatch,
        AgentConfig(
            prompts=Prompts(
                classify="Classify the request.",
                discovery="Gather data.",
                synthesis="Write prose.",
            )
        ),
    )
    requests: list[dict[str, Any]] = []

    async def record_request(**kwargs: Any) -> GeminiResponse:
        requests.append(kwargs)
        return GeminiResponse(text=_CLASSIFICATION.model_dump_json())

    async def pass_screening(query: str) -> str | None:
        return None

    monkeypatch.setattr(classify_module, "async_gemini_request", record_request)
    monkeypatch.setattr(classify_module, "screen_user_prompt", pass_screening)
    monkeypatch.setattr(
        chat_pipeline, "classify_query", classify_module.classify_query
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    (request,) = requests
    assert request["system_instruction"] == (
        "**Current Date**: 2031-02-03\n\nClassify the request."
    )
    assert request["messages"] == [
        {"role": "user", "parts": [{"text": _QUESTION}]}
    ]


@pytest.mark.parametrize("is_clarification", [False, True])
@pytest.mark.asyncio
async def test_the_signed_turn_carries_the_query_without_the_date(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, is_clarification: bool
) -> None:
    # Test: The signed fields of a turn that runs under a pinned date.
    # Situation: The turn starts on 2031-02-03 and either completes through
    #   discovery and synthesis or ends with a clarification question.
    # Expectation: The signed turn's `user_query` equals the transcript's
    #   `current_query`, and no signed field of the window contains the
    #   date.
    monkeypatch.setattr(config, "_format_current_date", lambda: "2031-02-03")
    if is_clarification:

        async def clarify(*args: object, **_: object) -> Clarification:
            return Clarification(_CLARIFICATION_QUESTION, _CLASSIFICATION)

        monkeypatch.setattr(chat_pipeline, "classify_query", clarify)
    windows: list[SignedWindow | None] = []
    finalize_turn = transcript_module.finalize_turn

    async def record_window(*args: Any, **kwargs: Any) -> SignedWindow | None:
        window = await finalize_turn(*args, **kwargs)
        windows.append(window)
        return window

    monkeypatch.setattr(chat_pipeline, "finalize_turn", record_window)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    (window,) = windows
    assert window is not None
    assert window.turn.user_query == _TRANSCRIPT.current_query
    signed = [
        signed_turn.model_dump(mode="json") for signed_turn in window.turns
    ]
    assert "2031-02-03" not in json.dumps([signed, window.compacted_summary])


@pytest.mark.asyncio
async def test_the_follow_up_request_carries_no_date(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The follow-up request of a turn that runs under a pinned date.
    # Situation: The turn starts on 2031-02-03, the `follow_up` prompt is
    #   configured, and follow-up generation runs with only its model call
    #   replaced.
    # Expectation: The turn makes one follow-up request, and neither its
    #   messages nor its system instruction contain the date label or the
    #   date.
    monkeypatch.setattr(config, "_format_current_date", lambda: "2031-02-03")
    _use_config(
        monkeypatch,
        AgentConfig(
            prompts=Prompts(
                discovery="Gather data.",
                synthesis="Write prose.",
                follow_up="Suggest questions.",
            )
        ),
    )
    requests: list[dict[str, Any]] = []

    async def record_request(**kwargs: Any) -> GeminiResponse:
        requests.append(kwargs)
        return GeminiResponse(text=json.dumps({"questions": _FOLLOW_UPS}))

    monkeypatch.setattr(
        follow_up_module, "async_gemini_request", record_request
    )
    monkeypatch.setattr(
        chat_pipeline,
        "generate_follow_up_questions",
        follow_up_module.generate_follow_up_questions,
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    (request,) = requests
    request_text = f"{request['messages']!r}{request['system_instruction']}"
    assert CURRENT_DATE_LABEL not in request_text
    assert "2031-02-03" not in request_text


@pytest.mark.asyncio
async def test_a_correlation_over_named_places_is_written_as_a_comparison(
    turn: _Turn, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test: The synthesis directive of a correlation question whose tables
    #   cover named places.
    # Situation: The classifier labels the query `correlation`, and the
    #   specification reads a table of named places with no cohort.
    # Expectation: The synthesis system instruction ends with the
    #   named-place directive, which asks for no `scatter` chart, because a
    #   scatter needs a cohort and its block would be dropped.
    classification = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": "correlation",
            "geographic_shape": "multi_entity",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(classification)

    monkeypatch.setattr(chat_pipeline, "classify_query", classify)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    (instruction,) = turn.synthesis_instructions
    assert instruction.endswith(
        build_pattern_directive(
            classification, "synthesis", has_cohort_table=False
        )
    )
    assert "`scatter`" not in instruction.rpartition("### Analytical")[2]


def _make_table_context(
    turn: _Turn, table: CachedTable
) -> chat_pipeline.TurnContext:
    """Builds a turn context whose record's cache holds `table`."""
    record = TurnRecord(telemetry=TurnTelemetry("test-turn-id"))
    record.cache.store_fetched(table)
    return chat_pipeline.TurnContext(
        transcript=_TRANSCRIPT,
        config=AgentConfig(),
        record=record,
        emit=turn.emit,
    )


@pytest.mark.asyncio
async def test_run_synthesis_phase_records_prompt_and_raw_output(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Recording of rendered prompt and raw output in
    #   `run_synthesis_phase`.
    # Situation: Synthesis streams text followed by a chart block and a second
    #   text block.
    # Expectation: `rendered_prompt` and `raw_output` are populated on both
    #   SynthesisPhaseResult and the turn's record, and `raw_output` preserves
    #   the fenced chart block that is stripped from `result.text`.
    table = _make_table("t1")
    ctx = _make_table_context(turn, table)
    discovery = chat_pipeline.DiscoveryPhaseResult(
        digest=AnalysisDigest(results=()),
        spec=_SERIES_SPECIFICATION,
        tables=(table,),
        sources=[_INSEE],
    )
    raw_synthesis_text = (
        "Here is the introduction.\n\n"
        "```chart\n"
        '{"viz_type": "line", "title": "Total Population", "tables": ["t1"]}\n'
        "```\n\n"
        "Here is the conclusion."
    )

    async def stream_chunks() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("thought", "Analyzing population trend.")
        yield StreamChunk("text", raw_synthesis_text)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_chunks()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    result = await chat_pipeline.run_synthesis_phase(ctx, discovery)

    expected_signed_text = (
        "Here is the introduction.\n\nHere is the conclusion."
    )
    assert result.text == expected_signed_text
    assert result.raw_output == raw_synthesis_text
    assert "```chart" in result.raw_output
    assert "```chart" not in result.text
    assert result.rendered_prompt != ""
    assert "What is the population of France?" in result.rendered_prompt

    assert ctx.record.synthesis_raw_output == result.raw_output
    assert ctx.record.synthesis_prompt == result.rendered_prompt


def _make_synthesis_context(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, text: str
) -> tuple[chat_pipeline.TurnContext, list[str]]:
    """Builds a turn context whose synthesis streams `text` as one chunk.

    Returns:
        The context and the list that collects each synthesis system
        instruction.
    """
    instructions: list[str] = []

    async def stream_chunks() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", text)

    async def start_synthesis(
        *, system_instruction: str, **_: object
    ) -> AsyncGenerator[StreamChunk]:
        instructions.append(system_instruction)
        return stream_chunks()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)
    ctx = chat_pipeline.TurnContext(
        transcript=_TRANSCRIPT,
        config=AgentConfig(),
        record=TurnRecord(telemetry=TurnTelemetry("test-turn-id")),
        emit=turn.emit,
    )
    return ctx, instructions


@pytest.mark.asyncio
async def test_a_data_answer_streams_its_title_before_the_first_block(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The answer title on a turn with data.
    # Situation: The digest has data and synthesis opens with a `# ` title
    #   line followed by two paragraphs.
    # Expectation: The system instruction carries the `synthesis_title`
    #   addendum; one `title` content frame is emitted before the first
    #   block; the title is left out of the signed text but kept in the raw
    #   output; and telemetry records the title as emitted.
    raw = (
        "# Population of France\n\n"
        "France has about 68 million people.\n\n"
        "It grew last year."
    )
    ctx, instructions = _make_synthesis_context(monkeypatch, turn, raw)
    discovery = chat_pipeline.DiscoveryPhaseResult(has_data=True)

    result = await chat_pipeline.run_synthesis_phase(ctx, discovery)

    (instruction,) = instructions
    assert load_prompt_contract("synthesis_title") in instruction
    assert load_prompt_contract("synthesis_no_title") not in instruction
    content = [data for event, data in turn.events if event == "content"]
    assert content[0] == {"title": "Population of France"}
    assert all("title" not in data for data in content[1:])
    assert result.text == (
        "France has about 68 million people.\n\nIt grew last year."
    )
    assert result.raw_output == raw
    assert ctx.telemetry.title_outcome is TitleOutcome.EMITTED


@pytest.mark.asyncio
async def test_a_data_answer_without_a_title_line_records_it_as_omitted(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: A turn with data whose model writes no title line.
    # Situation: The digest has data and synthesis opens directly with its
    #   headline paragraph.
    # Expectation: No `title` content frame is emitted, the headline stays in
    #   the signed text, and telemetry records the title as omitted.
    ctx, _ = _make_synthesis_context(
        monkeypatch, turn, "France has about 68 million people."
    )
    discovery = chat_pipeline.DiscoveryPhaseResult(has_data=True)

    result = await chat_pipeline.run_synthesis_phase(ctx, discovery)

    assert turn.list_content_payloads("title") == []
    assert result.text == "France has about 68 million people."
    assert ctx.telemetry.title_outcome is TitleOutcome.OMITTED


@pytest.mark.asyncio
async def test_a_title_with_no_answer_text_ends_the_synthesis_empty(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: A synthesis stream that holds only the title line.
    # Situation: The digest has data and synthesis writes `# <title>` and a
    #   blank line, then ends.
    # Expectation: The title frame has already been sent, the phase aborts
    #   with `SYNTHESIS_EMPTY` and no text block, and telemetry records the
    #   title as emitted; the UI shows no answer for a turn without text.
    ctx, _ = _make_synthesis_context(
        monkeypatch, turn, "# Population of France\n\n"
    )
    discovery = chat_pipeline.DiscoveryPhaseResult(has_data=True)

    with pytest.raises(chat_pipeline.TurnAbortedError) as exc_info:
        await chat_pipeline.run_synthesis_phase(ctx, discovery)

    assert exc_info.value.error_type == ErrorType.SYNTHESIS_EMPTY
    assert turn.list_content_payloads("title") == ["Population of France"]
    assert turn.list_blocks() == []
    assert ctx.telemetry.title_outcome is TitleOutcome.EMITTED


@pytest.mark.asyncio
async def test_an_answer_without_data_gets_no_title(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The answer title on a turn without data.
    # Situation: The digest has no data, yet synthesis opens with a title
    #   line anyway.
    # Expectation: The system instruction carries the `synthesis_no_title`
    #   addendum; no `title` content frame is emitted; the title line is kept
    #   out of the answer; and telemetry records that no title was requested.
    ctx, instructions = _make_synthesis_context(
        monkeypatch,
        turn,
        "# Immigration data for Germany\n\n"
        "Immigration statistics for Germany are not available.",
    )
    discovery = chat_pipeline.DiscoveryPhaseResult(has_data=False)

    result = await chat_pipeline.run_synthesis_phase(ctx, discovery)

    (instruction,) = instructions
    assert load_prompt_contract("synthesis_no_title") in instruction
    assert load_prompt_contract("synthesis_title") not in instruction
    assert turn.list_content_payloads("title") == []
    assert result.text == (
        "Immigration statistics for Germany are not available."
    )
    assert ctx.telemetry.title_outcome is TitleOutcome.NOT_REQUESTED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_data", "missing_notes", "should_keep_gaps"),
    [
        (True, (), False),
        (False, ("Female literacy rate is unavailable.",), False),
        (True, ("Female literacy rate",), True),
    ],
    ids=[
        "data_without_missing_notes",
        "no_data_with_unavailable_note",
        "partial_data_with_missing_notes",
    ],
)
async def test_run_synthesis_phase_gates_data_gaps_on_missing_notes(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    has_data: bool,
    missing_notes: tuple[str, ...],
    should_keep_gaps: bool,
) -> None:
    # Test: Server-side gating of Data gaps blocks in `run_synthesis_phase`.
    # Situation: Synthesis streams an answer ending with a `**Data gaps**`
    #   block under three discovery outcomes: data with empty `missing_notes`,
    #   no data with an unavailable note, and partial data with `missing_notes`.
    # Expectation: Only the partial-data turn emits a `data_gaps` block and
    #   retains it in the signed answer text; both other turns drop the
    #   ungrounded Data gaps block while preserving the answer prose and
    #   keeping raw output intact.
    raw = (
        "Total fertility rate ranged from 1.44 to 6.03.\n\n"
        "**Data gaps**\\\n"
        "These measures are not available in Data Commons:\n"
        "- Female literacy rate"
    )
    ctx, _ = _make_synthesis_context(monkeypatch, turn, raw)
    discovery = chat_pipeline.DiscoveryPhaseResult(
        digest=AnalysisDigest(
            results=(), sources=(), missing_notes=missing_notes
        ),
        has_data=has_data,
    )

    result = await chat_pipeline.run_synthesis_phase(ctx, discovery)

    blocks = turn.list_blocks()
    gap_blocks = [block for block in blocks if "data_gaps" in block]
    if should_keep_gaps:
        assert len(gap_blocks) == 1
        assert gap_blocks[0]["data_gaps"] == {
            "intro": "These measures are not available in Data Commons:",
            "items": ["Female literacy rate"],
        }
        assert "Female literacy rate" in result.text
    else:
        assert gap_blocks == []
        assert result.text == "Total fertility rate ranged from 1.44 to 6.03."
    assert result.raw_output == raw


@pytest.mark.asyncio
async def test_run_synthesis_phase_records_on_abort_and_stream_failure(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The turn's record on `SYNTHESIS_EMPTY` and on a stream error.
    # Situation:
    #   1. Synthesis stream emits only an invalid chart fence and no prose.
    #   2. Synthesis stream open fails with a GeminiError before yielding.
    # Expectation:
    #   1. On SYNTHESIS_EMPTY, the record retains the rendered prompt and
    #      the raw output with the rejected fence.
    #   2. On open failure, the record retains the rendered prompt and its
    #      raw output is None.
    table = _make_table("t1")
    discovery = chat_pipeline.DiscoveryPhaseResult(
        digest=AnalysisDigest(results=()),
        spec=_SERIES_SPECIFICATION,
        tables=(table,),
        sources=[_INSEE],
    )

    # 1. SYNTHESIS_EMPTY: rejected chart fence only, no prose
    rejected_chart_text = '```chart\n{"viz_type": "unknown"}\n```'

    async def stream_empty_prose() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", rejected_chart_text)

    async def start_empty_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_empty_prose()

    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", start_empty_synthesis
    )

    ctx_empty = _make_table_context(turn, table)
    with pytest.raises(chat_pipeline.TurnAbortedError) as exc_info:
        await chat_pipeline.run_synthesis_phase(ctx_empty, discovery)
    assert exc_info.value.error_type == ErrorType.SYNTHESIS_EMPTY
    record_empty = ctx_empty.record
    assert record_empty.synthesis_raw_output == rejected_chart_text
    assert record_empty.synthesis_prompt is not None
    assert "What is the population of France?" in record_empty.synthesis_prompt

    # 2. SYNTHESIS_ERROR: async_gemini_stream fails to open
    async def start_failing_synthesis(
        **_: object,
    ) -> AsyncGenerator[StreamChunk]:
        raise GeminiError("Upstream model unreachable", is_retryable=True)

    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", start_failing_synthesis
    )

    ctx_error = _make_table_context(turn, table)
    with pytest.raises(chat_pipeline.TurnAbortedError) as exc_info_err:
        await chat_pipeline.run_synthesis_phase(ctx_error, discovery)
    assert exc_info_err.value.error_type == ErrorType.SYNTHESIS_ERROR
    record_error = ctx_error.record
    assert record_error.synthesis_raw_output is None
    assert record_error.synthesis_prompt is not None
    assert "What is the population of France?" in record_error.synthesis_prompt


# The line chart of `t1` for France as the `chat_turn` record holds it when
# the server supplies it as the default chart.
_LOGGED_FRANCE_CHART: JsonObject = {
    "index": 0,
    "kind": "line",
    "origin": "default",
    "variables": [{"variable_dcid": "Count_Person", "facet_id": "f1"}],
    "parent_place_dcid": None,
    "child_place_type": None,
    "place_dcids": ["country/FRA"],
    "per_capita": False,
}


def _log_step(
    step_index: int,
    script: str,
    status: str = "ok",
    refusal_reason: str | None = None,
) -> JsonObject:
    """Returns one item of `script_steps` as the `chat_turn` record holds it."""
    return {
        "step_index": step_index,
        "step_id": f"s{step_index + 1}",
        "script": script,
        "status": status,
        "refusal_reason": refusal_reason,
    }


_MODEL_CHART_ANSWER = (
    "France is growing.\n\n"
    '```chart\n{"kind": "line", "tables": ["t1"], '
    '"places": ["country/FRA"], "title": "Population of France"}\n```\n'
)


def _make_series_discovery(
    ctx: chat_pipeline.TurnContext,
) -> chat_pipeline.DiscoveryPhaseResult:
    """Stores `t1` in the cache of `ctx` and returns its series analysis."""
    table = _make_table("t1")
    ctx.cache.store_fetched(table)
    return chat_pipeline.DiscoveryPhaseResult(
        digest=AnalysisDigest.from_results(
            (analyze_timeseries(table.table, step_id="s1"),)
        ),
        spec=_SERIES_SPECIFICATION,
        has_data=True,
        tables=(table,),
        sources=[_INSEE],
    )


@pytest.mark.parametrize(
    ("answer", "origin"),
    [
        pytest.param(_MODEL_CHART_ANSWER, "model", id="chart block"),
        pytest.param("France is growing.", "default", id="default chart"),
    ],
)
@pytest.mark.asyncio
async def test_run_synthesis_phase_records_each_chart_with_its_origin(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    answer: str,
    origin: ChartOrigin,
) -> None:
    # Test: Recording of the emitted charts and their origins in
    #   `run_synthesis_phase`.
    # Situation: The digest has data from a series analysis of `t1`. The
    #   answer holds a line chart block over `t1`, or it does not hold a
    #   chart block, in which case the server appends its default chart.
    # Expectation: The turn's record holds the one chart that the phase
    #   returns. Its origin is `model` for the chart block and `default`
    #   for the chart that the server appended.
    ctx, _ = _make_synthesis_context(monkeypatch, turn, answer)
    discovery = _make_series_discovery(ctx)

    result = await chat_pipeline.run_synthesis_phase(ctx, discovery)

    (chart,) = result.charts
    assert isinstance(chart, ResolvedLineChart)
    assert ctx.record.charts == (TurnChart(chart=chart, origin=origin),)


@pytest.mark.asyncio
async def test_run_synthesis_phase_records_the_charts_of_a_broken_stream(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The charts and the answer text on the turn's record when the
    #   synthesis phase aborts.
    # Situation: The synthesis stream yields a paragraph and a line chart
    #   block over `t1`, which the server resolves and emits, and then
    #   raises `GeminiStreamError`.
    # Expectation: The phase aborts with `SYNTHESIS_STREAM_ERROR`, and the
    #   turn's record still holds the emitted paragraph and the emitted
    #   chart with the origin `model`. The server does not append a default
    #   chart.
    async def stream_broken() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", _MODEL_CHART_ANSWER)
        raise GeminiStreamError("HTTP 503", is_retryable=True)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_broken()

    ctx, _ = _make_synthesis_context(monkeypatch, turn, "")
    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)
    discovery = _make_series_discovery(ctx)

    with pytest.raises(chat_pipeline.TurnAbortedError) as exc_info:
        await chat_pipeline.run_synthesis_phase(ctx, discovery)

    assert exc_info.value.error_type == ErrorType.SYNTHESIS_STREAM_ERROR
    assert ctx.record.answer_text == "France is growing."
    (recorded,) = ctx.record.charts
    assert recorded.chart.viz_type == "line"
    assert recorded.origin == "model"


@pytest.mark.asyncio
async def test_run_synthesis_phase_records_a_default_chart_that_fails_to_emit(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The origin on the turn's record when the phase aborts while it
    #   emits the default chart.
    # Situation: The answer does not hold a chart block, so the server
    #   appends its default chart. The callback that emits frames raises
    #   when it receives the block of that chart.
    # Expectation: The error leaves the phase, and the turn's record holds
    #   the default chart with the origin `default`.
    def emit_until_the_default_chart(frame: SseFrame) -> None:
        if isinstance(frame, BlockContentFrame) and isinstance(
            frame.block, ChartBlock
        ):
            raise RuntimeError("The stream is closed")
        turn.emit(frame)

    ctx, _ = _make_synthesis_context(monkeypatch, turn, "France is growing.")
    ctx = replace(ctx, emit=emit_until_the_default_chart)
    discovery = _make_series_discovery(ctx)

    with pytest.raises(RuntimeError, match="The stream is closed"):
        await chat_pipeline.run_synthesis_phase(ctx, discovery)

    (recorded,) = ctx.record.charts
    assert recorded.chart.viz_type == "line"
    assert recorded.origin == "default"


def _get_chat_turn_record(lines: list[str]) -> JsonObject:
    """Returns the one `chat_turn` record that the turn wrote, parsed."""
    (line,) = lines
    record = json.loads(line)
    assert isinstance(record, dict)
    assert record["event"] == "chat_turn"
    return record


def _make_follow_up_transcript(*turn_indexes: int) -> Transcript:
    """Builds a transcript whose earlier turns have `turn_indexes`."""
    return replace(
        _TRANSCRIPT,
        turns=[
            Turn(
                turn_index=index,
                idempotency_key=f"key-{index}",
                user_query=f"Question {index}",
                model_response=f"Answer {index}",
                state_slots=ConversationStateSlots(),
                hmac="0" * 64,
            )
            for index in turn_indexes
        ],
    )


@pytest.mark.asyncio
async def test_a_complete_turn_writes_one_chat_turn_record(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chat_turn` record of a turn in which every phase succeeds.
    # Situation: The first turn of a conversation completes with data, on a
    #   deployment whose build SHA is set.
    # Expectation: The server writes exactly one record. It holds the build
    #   SHA, the turn ID, a non-negative duration, the transcript's
    #   conversation ID, index 0, the outcome `answered_with_data`, the
    #   classified pattern, the counts of the analysis, and the five phases
    #   that ran. It also marks the turn as signed and not compacted. The
    #   specification has the origin `model` and one step with the status
    #   `ok`, the turn does not have a rejected specification, and the one
    #   chart is the server's default line chart of France. The record
    #   counts the one follow-up question that the server sent, and it does
    #   not have a dropped chart block, a cut-off call, or a shortened list.
    monkeypatch.setenv("BUILD_SHA", "test-build-sha-1234")

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert turn.telemetry is not None
    assert record["build_sha"] == "test-build-sha-1234"
    assert record["turn_id"] == turn.telemetry.turn_id
    assert isinstance(record["duration_ms"], float)
    assert record["duration_ms"] >= 0.0
    assert record["conversation_id"] == _CONVERSATION_ID
    assert record["turn_index"] == 0
    assert record["is_signed"] is True
    assert record["was_compacted"] is False
    assert record["terminal_state"] == "complete"
    assert record["outcome"] == "answered_with_data"
    assert record["outcome_reason"] is None
    assert record["refusal_stage"] is None
    assert record["has_data"] is True
    assert record["is_truncated"] is False
    assert record["pattern"] == "single_point"
    assert record["scripts"] == ["analyze_timeseries"]
    assert record["tables_fetched"] == 1
    assert record["total_rows_fetched"] == 2
    assert record["charts_emitted"] == 1
    phase_durations = record["phase_durations"]
    assert isinstance(phase_durations, list)
    assert [
        item["phase"] for item in phase_durations if isinstance(item, dict)
    ] == ["classify", "discovery", "synthesis", "finalize", "follow_ups"]
    assert record["specification_origin"] == "model"
    assert record["script_steps"] == [_log_step(0, "analyze_timeseries")]
    assert record["rejected_submissions"] == []
    assert record["charts"] == [_LOGGED_FRANCE_CHART]
    assert record["follow_ups_emitted"] == len(_FOLLOW_UPS) == 1
    assert record["follow_ups_canceled"] is False
    assert record["chart_rejections"] == []
    assert record["truncated_lists"] == []
    tokens = record["tokens"]
    assert isinstance(tokens, dict)
    assert tokens["interrupted_stream_calls"] == 0
    assert _FOLLOW_UPS[0] not in structured_lines[0]


@pytest.mark.asyncio
async def test_a_chart_block_is_recorded_with_the_origin_model(
    turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chat_turn` record of a turn whose answer holds a chart
    #   block.
    # Situation: The model writes a line chart block over `t1` for France,
    #   with a title.
    # Expectation: The record holds the same chart as a turn with the
    #   default chart, with the origin `model`.
    turn.answer = _MODEL_CHART_ANSWER

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["charts"] == [{**_LOGGED_FRANCE_CHART, "origin": "model"}]


@pytest.mark.asyncio
async def test_a_default_retry_that_succeeds_is_recorded_with_its_own_steps(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `specification_origin` and `script_steps` in the `chat_turn`
    #   record when a retry of the default specification answers the turn.
    # Situation: A correlation turn ends at a bound with two state cohort
    #   tables that share two of their five states. The first run of the
    #   default specification refuses at `s1`, its `relate_cohorts` step.
    #   The retry does not have that step, so its `s1` is a `rank_cohort`
    #   step, and it succeeds.
    # Expectation: The record has the origin `default` and lists the two
    #   steps of the retry, both with the status `ok`. The refusal of the
    #   first run does not appear in `script_steps`.
    _classify_as(monkeypatch, "correlation")
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        _make_state_cohort("t1", "Median_Income", "01 02 03 04 05"),
        _make_state_cohort("t2", "Percent_Diabetes", "04 05 06 07 08"),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["outcome"] == "answered_with_data"
    assert record["specification_origin"] == "default"
    assert record["scripts"] == ["rank_cohort", "rank_cohort"]
    assert record["script_steps"] == [
        _log_step(0, "rank_cohort"),
        _log_step(1, "rank_cohort"),
    ]


@pytest.mark.asyncio
async def test_a_default_whose_last_run_refuses_is_recorded_as_refused(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `script_steps` in the `chat_turn` record when the last run of
    #   the default specification refuses.
    # Situation: A top-N turn ends at a bound with two state cohort tables,
    #   each with a value for one of four states. The default specification
    #   refuses over `t1`, and its retry over `t2` alone refuses too.
    # Expectation: The turn is answered without data. The record has the
    #   origin `default` and the one step of the last run, with the status
    #   `refused` and the reason `insufficient_coverage`.
    _classify_as(monkeypatch, "top_n_ranking")
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        _make_sparse_state_cohort("t1", "Median_Income"),
        _make_sparse_state_cohort("t2", "Percent_Diabetes"),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["outcome"] == "answered_without_data"
    assert record["specification_origin"] == "default"
    assert record["scripts"] == ["rank_cohort"]
    assert record["script_steps"] == [
        _log_step(0, "rank_cohort", "refused", "insufficient_coverage")
    ]


@pytest.mark.asyncio
async def test_a_default_that_times_out_is_recorded_without_script_steps(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `script_steps` in the `chat_turn` record when the default
    #   specification exceeds its time limit.
    # Situation: The loop ends at a bound with one table cached, and the run
    #   of the default specification ends in a `TimeoutDiagnostic`.
    # Expectation: The record has the origin `default` and the script of
    #   the specification, and `script_steps` is empty.
    async def time_out(
        specification: AnalysisSpecification, cache: TurnCache
    ) -> ProcessingDiagnostic:
        return TimeoutDiagnostic(timeout_seconds=5.0, message="Timed out.")

    monkeypatch.setattr(chat_pipeline, "execute_specification", time_out)
    _install_loop(monkeypatch, DiscoveryResult(truncated=True), _make_table())

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["outcome"] == "answered_without_data"
    assert record["specification_origin"] == "default"
    assert record["scripts"] == ["analyze_timeseries"]
    assert record["script_steps"] == []


@pytest.mark.asyncio
async def test_a_clarification_is_recorded_as_clarified(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chat_turn` record of a clarification.
    # Situation: The classifier asks which Georgia the user means.
    # Expectation: The server writes one record with the outcome `clarified`,
    #   `is_clarification` true, `is_signed` true, the transcript's
    #   conversation ID, and only the `classify` and `finalize` phases.
    async def clarify(*args: object, **_: object) -> Clarification:
        return Clarification(_CLARIFICATION_QUESTION, _CLASSIFICATION)

    monkeypatch.setattr(chat_pipeline, "classify_query", clarify)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "complete"
    assert record["outcome"] == "clarified"
    assert record["is_clarification"] is True
    assert record["is_signed"] is True
    assert record["has_data"] is False
    assert record["conversation_id"] == _CONVERSATION_ID
    phase_durations = record["phase_durations"]
    assert isinstance(phase_durations, list)
    assert [
        item["phase"] for item in phase_durations if isinstance(item, dict)
    ] == ["classify", "finalize"]


def _refuse_turn_at(
    monkeypatch: pytest.MonkeyPatch, stage: str, reason: str
) -> None:
    """Makes the turn end as refused at `stage` with `reason`."""
    if stage == "availability":
        if reason == "daily_token_budget_exhausted":
            monkeypatch.setenv(DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
            record_token_usage(100)
        elif reason == "hourly_token_budget_exhausted":
            monkeypatch.setenv(HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV, "100")
            record_token_usage(100)
        else:
            monkeypatch.setenv(ENABLE_CHAT_ENV, "false")
        return

    async def refuse_classify(*args: object, **_: object) -> Admitted:
        raise TurnRefusedError(RefusedReason.OFF_DOMAIN, "Out of scope.")

    async def block_after_processing(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        result: DiscoveryResult,
        **_: object,
    ) -> DiscoveryResult:
        # A processing run records its duration, fetched tables, and retries
        # before the discovery phase around it exits on the safety block.
        cache.store_fetched(_make_table())
        result.processing_retries = 1
        with telemetry.phase("processing"):
            pass
        raise GeminiBlockedError("SAFETY")

    async def block_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        raise GeminiBlockedError("SAFETY")

    if stage == "classify":
        monkeypatch.setattr(chat_pipeline, "classify_query", refuse_classify)
    elif stage == "discovery":
        monkeypatch.setattr(
            chat_pipeline, "execute_discovery_loop", block_after_processing
        )
    else:
        monkeypatch.setattr(
            chat_pipeline, "async_gemini_stream", block_synthesis
        )


@pytest.mark.parametrize(
    ("stage", "reason"),
    [
        ("availability", "chat_disabled"),
        ("availability", "daily_token_budget_exhausted"),
        ("availability", "hourly_token_budget_exhausted"),
        ("classify", "off_domain"),
        ("discovery", "safety_blocked"),
        ("synthesis", "safety_blocked"),
    ],
)
@pytest.mark.asyncio
async def test_a_refused_turn_is_recorded_with_the_stage_of_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    stage: str,
    reason: str,
) -> None:
    # Test: The `chat_turn` record of a refused turn.
    # Situation: Chat is disabled, the daily or hourly token budget is
    #   exhausted, the classifier refuses the query, Gemini blocks a discovery
    #   call after a processing run in the same turn, or Gemini blocks the
    #   synthesis prompt.
    # Expectation: The server writes exactly one record. It holds the
    #   terminal state and the outcome `refused`, the reason code, the stage
    #   at which the turn was refused, and the transcript's conversation ID.
    #   Its pattern is `null`, and `is_signed` is `false`.
    _refuse_turn_at(monkeypatch, stage, reason)
    structured_lines.clear()

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "refused"
    assert record["outcome"] == "refused"
    assert record["outcome_reason"] == reason
    assert record["refusal_stage"] == stage
    assert record["severity"] == "INFO"
    assert record["conversation_id"] == _CONVERSATION_ID
    assert record["pattern"] is None
    assert record["is_signed"] is False
    if stage in {"discovery", "synthesis"}:
        assert record["tables_fetched"] == 1
        assert record["total_rows_fetched"] == 2
    if stage == "discovery":
        assert record["processing_retries"] == 1


@pytest.mark.asyncio
async def test_a_failed_turn_is_recorded_as_an_error(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chat_turn` record of a failed turn.
    # Situation: The discovery loop caches one table, records one processing
    #   retry, and then raises `McpLoopError` of type `mcp_timeout`.
    # Expectation: The server writes exactly one record with severity
    #   `ERROR`, the terminal state and the outcome `error`, the reason
    #   `mcp_timeout`, a `null` refusal stage, the transcript's conversation
    #   ID, and the counts recorded before the loop failed.
    _install_loop(
        monkeypatch,
        McpLoopError(
            ErrorType.MCP_TIMEOUT,
            "The data request took too long.",
            is_retryable=True,
            result=DiscoveryResult(processing_retries=1),
        ),
        _make_table(),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["severity"] == "ERROR"
    assert record["terminal_state"] == "error"
    assert record["outcome"] == "error"
    assert record["outcome_reason"] == "mcp_timeout"
    assert record["refusal_stage"] is None
    assert record["conversation_id"] == _CONVERSATION_ID
    assert record["is_signed"] is False
    assert record["tables_fetched"] == 1
    assert record["total_rows_fetched"] == 2
    assert record["processing_retries"] == 1


@pytest.mark.asyncio
async def test_a_canceled_turn_writes_one_chat_turn_record(
    turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chat_turn` record of a turn that the client cancels.
    # Situation: The test holds synthesis open and cancels the turn once
    #   synthesis has started.
    # Expectation: `run_turn` raises `CancelledError` to the caller, and
    #   the server still writes exactly one record, with the terminal state
    #   and the outcome `canceled`, a `null` reason, and the transcript's
    #   conversation ID. The turn did not reach the follow-up phase, so
    #   `follow_ups_canceled` is false and `follow_ups_emitted` is 0.
    turn.synthesis_release.clear()
    task = await _start_and_wait_for(turn, "status")
    async with asyncio.timeout(1):
        while turn.synthesis_calls == 0:
            await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "canceled"
    assert record["outcome"] == "canceled"
    assert record["outcome_reason"] is None
    assert record["conversation_id"] == _CONVERSATION_ID
    assert record["is_signed"] is False
    assert record["follow_ups_canceled"] is False
    assert record["follow_ups_emitted"] == 0


@pytest.mark.asyncio
async def test_a_turn_canceled_after_its_answer_is_recorded_as_answered(
    turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chat_turn` record of a turn canceled during follow-ups.
    # Situation: The test holds follow-up generation open and cancels the
    #   turn after the turn has emitted its terminal event.
    # Expectation: The server writes exactly one record, with the terminal
    #   state `complete`, the outcome `answered_with_data`, and `is_signed`
    #   true, because the answer was already delivered. `follow_ups_canceled`
    #   is true, and `follow_ups_emitted` is 0.
    turn.follow_ups_release.clear()
    task = await _start_and_wait_for(turn, "terminal")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "complete"
    assert record["outcome"] == "answered_with_data"
    assert record["is_signed"] is True
    assert record["follow_ups_canceled"] is True
    assert record["follow_ups_emitted"] == 0


@pytest.mark.asyncio
async def test_a_follow_up_turn_is_recorded_at_the_index_it_is_signed_with(
    turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `turn_index` in the record of a follow-up turn.
    # Situation: The transcript holds the earlier turns 3 and 4, and the
    #   turn completes and is signed.
    # Expectation: The record and the terminal frame both report index 5,
    #   and the record marks the turn as signed and not compacted.
    await chat_pipeline.run_turn(_make_follow_up_transcript(3, 4), turn.emit)

    record = _get_chat_turn_record(structured_lines)
    _, terminal = turn.events[-2]
    assert terminal["turn_index"] == 5
    assert record["turn_index"] == 5
    assert record["is_signed"] is True
    assert record["was_compacted"] is False


@pytest.mark.asyncio
async def test_a_turn_that_compacts_the_conversation_is_recorded_as_compacted(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `was_compacted` in the record of a turn that fills the window.
    # Situation: The transcript holds `MAX_VERBATIM_TURNS` earlier turns,
    #   so signing the turn moves the oldest one into the summary, which the
    #   compaction model writes.
    # Expectation: The terminal frame carries the new summary, and the
    #   record marks the turn as signed and compacted at the next index.
    async def summarize(**_: object) -> GeminiResponse:
        return GeminiResponse(text="Summary of the earliest turn.")

    monkeypatch.setattr(transcript_module, "async_gemini_request", summarize)
    transcript = _make_follow_up_transcript(*range(MAX_VERBATIM_TURNS))

    await chat_pipeline.run_turn(transcript, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    _, terminal = turn.events[-2]
    assert terminal["compacted_summary"] == "Summary of the earliest turn."
    assert record["turn_index"] == MAX_VERBATIM_TURNS
    assert record["is_signed"] is True
    assert record["was_compacted"] is True


@pytest.mark.parametrize("cause", ["answer too long", "signing failure"])
@pytest.mark.asyncio
async def test_an_unsigned_turn_is_recorded_at_the_index_it_would_have_had(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    cause: str,
) -> None:
    # Test: The record of a turn that completes unsigned.
    # Situation: The transcript holds the earlier turns 3 and 4. The answer
    #   is longer than `MAX_RESPONSE_CHARS`, or signing raises.
    # Expectation: The terminal frame does not have signing fields. The
    #   record reports an unsigned turn without compaction, at index 5,
    #   which is the index that signing would have given it.
    async def fail_finalize(*args: object, **_: object) -> None:
        raise RuntimeError("signing failed")

    if cause == "answer too long":
        turn.answer = "x" * (MAX_RESPONSE_CHARS + 1)
    else:
        monkeypatch.setattr(chat_pipeline, "finalize_turn", fail_finalize)

    await chat_pipeline.run_turn(_make_follow_up_transcript(3, 4), turn.emit)

    record = _get_chat_turn_record(structured_lines)
    _, terminal = turn.events[-2]
    assert "hmac" not in terminal
    assert record["terminal_state"] == "complete"
    assert record["turn_index"] == 5
    assert record["is_signed"] is False
    assert record["was_compacted"] is False


@pytest.mark.parametrize(
    "failing", ["build_usage_record", "write_structured_record"]
)
@pytest.mark.asyncio
async def test_a_failure_to_write_the_record_does_not_fail_the_turn(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    # Test: The guard around the `chat_turn` record.
    # Situation: Building the record, or writing it, raises a `RuntimeError`
    #   whose message holds text. The debug report is on.
    # Expectation: `run_turn` returns normally. The browser still receives
    #   the `complete` terminal frame, the follow-ups, and the debug report
    #   as the last frame. The server does not write a structured line, and
    #   it logs the failure as one error that names the exception type and
    #   does not hold its message.
    detail = "text that must not be logged"

    def fail(*args: object, **_: object) -> None:
        raise RuntimeError(detail)

    monkeypatch.setenv(DEBUG_REPORT_ENV, "on")
    monkeypatch.setattr(chat_pipeline, failing, fail)

    with caplog.at_level(logging.ERROR, logger=chat_pipeline.__name__):
        await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_event_names()[-3:] == [
        "terminal",
        "follow_ups",
        "debug_report",
    ]
    (terminal,) = [data for event, data in turn.events if event == "terminal"]
    assert terminal["state"] == TerminalState.COMPLETE
    assert turn.finished == [(TerminalState.COMPLETE, None)]
    assert structured_lines == []
    (error,) = [
        record
        for record in caplog.records
        if record.name == chat_pipeline.__name__
    ]
    assert error.levelno == logging.ERROR
    assert error.getMessage() == (
        "Writing the chat_turn record failed with RuntimeError"
    )
    assert detail not in caplog.text


# Each piece of free text of a marked turn starts with this prefix, so one
# search of the `chat_turn` line finds any of them. A hyphen separates the
# prefix from the name so `TitleExtractor` does not strip a Markdown emphasis
# underscore from the marked title.
_MARKER_PREFIX = "zzmarker-"
# `_TABLE_MARKERS`, `_SOURCE_MARKERS`, `_ALT_SOURCE_MARKERS`, and
# `_UNUSED_AND_DERIVED_MARKERS` name the pieces of free text that the marked
# tables, their sources and alternative sources, and the digest hold and that
# the debug report surfaces in `turn.events`. Three additional markers
# (`alt_url`, `unused_row_place`, and `empty_place`) do not appear in the
# debug report and are still checked against `line` via `_MARKER_PREFIX`.
_TABLE_MARKERS = (
    "variable",
    "place",
    "row_place",
    "unit",
    "measurement_method",
    "observation_period",
    "cohort_variable",
    "cohort_place",
    "cohort_row_place",
    "cohort_unit",
    "empty_variable",
    "empty_unit",
)
_SOURCE_MARKERS = (
    "source",
    "source_url",
    "source_dataset",
    "source_license",
    "source_provider",
    "source_date_range",
    "source_variable",
)
_ALT_SOURCE_MARKERS = (
    "alt_method",
    "alt_period",
    "alt_unit",
)
_UNUSED_AND_DERIVED_MARKERS = (
    "unused_variable",
    "unused_place",
    "unused_unit",
    "derived_variable",
    "derived_place",
    "derived_row_place",
    "derived_unit",
    "caveat",
)
# `_ANSWER_MARKERS` names the pieces of free text that a marked turn produces
# once it reaches synthesis. Five of them are the text of three chart blocks
# that the server drops: the title, the table ID, and the unit of a block
# whose table ID the model invented, the text of a block that is not valid
# JSON, and the title of a block that names a table the turn did not fetch.
# `_SYNTHESIS_MARKERS` adds the title and the unit of the chart block that
# the model writes over `t1`. The debug report holds the title and every
# chart block in the raw synthesis output, even when the answer does not
# show them.
_ANSWER_MARKERS = (
    "synthesis_thought",
    "title",
    "answer",
    "follow_up",
    "rejected_chart_title",
    "rejected_chart_table",
    "rejected_chart_unit",
    "broken_chart_text",
    "unfetched_chart_title",
)
_SYNTHESIS_MARKERS = (*_ANSWER_MARKERS, "chart_title", "chart_unit")


def _mark(name: str) -> str:
    """Returns the marker string that stands for one piece of free text."""
    return f"{_MARKER_PREFIX}{name}"


_MARKED_TRANSCRIPT = Transcript(
    turns=[
        Turn(
            turn_index=3,
            idempotency_key=_mark("earlier_key"),
            user_query=_mark("earlier_query"),
            model_response=_mark("earlier_answer"),
            state_slots=ConversationStateSlots(
                scopes=[
                    QueryScope(
                        places={"country/FRA": _mark("slot_place")},
                        variables={"Count_Person": _mark("slot_variable")},
                    )
                ]
            ),
            hmac="0" * 64,
        )
    ],
    compacted_summary=_mark("summary"),
    conversation_id=_CONVERSATION_ID,
    current_query=_mark("query"),
    current_idempotency_key=_mark("key"),
)
_MARKED_TOOL_CALL: JsonObject = {
    "name": "search_indicators",
    "arguments": {"query": _mark("tool_argument")},
    "result": _mark("tool_result"),
    "status": "success",
}


def _make_marked_table() -> CachedTable:
    """Builds table `t1` with marked descriptive fields and valid DCIDs."""
    source = Source(
        name=_mark("source"),
        url=f"https://example.org/{_mark('source_url')}",
        dataset=_mark("source_dataset"),
        license=_mark("source_license"),
        provider=_mark("source_provider"),
        date_range=_mark("source_date_range"),
        variable_dcid="Count_Person",
        variable_name=_mark("source_variable"),
    )
    alt_source = AlternativeSource(
        facet_id="f_alt",
        provenance_url=f"https://example.org/{_mark('alt_url')}",
        measurement_method=_mark("alt_method"),
        observation_period=_mark("alt_period"),
        unit=_mark("alt_unit"),
        places_found_count=1,
    )
    return CachedTable(
        table_id="t1",
        table=ObservationTable(
            variable_dcid="Count_Person",
            variable_name=_mark("variable"),
            unit=_mark("unit"),
            scaling_factor=None,
            measurement_method=_mark("measurement_method"),
            observation_period=_mark("observation_period"),
            provenance=Provenance(sources=(source,)),
            # A zero starting value makes `analyze_timeseries` emit a caveat
            # naming `_mark("row_place")` on both data-bearing paths.
            rows=(
                ObservationRow("country/FRA", _mark("row_place"), "2022", 0.0),
                ObservationRow(
                    "country/FRA", _mark("row_place"), "2023", 68.2e6
                ),
            ),
            requested_places=("country/FRA",),
            place_names={"country/FRA": _mark("place")},
            facet_id="f1",
            source=source,
            alternative_sources=(alt_source,),
        ),
    )


def _make_marked_cohort_table(table_id: str = "t2") -> CachedTable:
    """Builds a marked child-place cohort table for California counties."""
    return CachedTable(
        table_id=table_id,
        table=ObservationTable(
            variable_dcid="Median_Income_Household",
            variable_name=_mark("cohort_variable"),
            unit=_mark("cohort_unit"),
            scaling_factor=None,
            provenance=Provenance(),
            rows=(
                ObservationRow(
                    "geoId/06085", _mark("cohort_row_place"), "2023", 150000.0
                ),
                ObservationRow(
                    "geoId/06001", _mark("cohort_row_place"), "2023", 120000.0
                ),
            ),
            requested_places=("geoId/06085", "geoId/06001"),
            place_names={
                "geoId/06085": _mark("cohort_place"),
                "geoId/06001": _mark("cohort_place"),
            },
            facet_id="f2",
            parent_place_dcid="geoId/06",
            child_place_type="County",
        ),
    )


def _make_marked_unused_table(table_id: str = "t3") -> CachedTable:
    """Builds a marked non-empty fetched table that the answer does not use."""
    return CachedTable(
        table_id=table_id,
        table=ObservationTable(
            variable_dcid="Count_Household",
            variable_name=_mark("unused_variable"),
            unit=_mark("unused_unit"),
            scaling_factor=None,
            provenance=Provenance(),
            rows=(
                ObservationRow(
                    "country/DEU", _mark("unused_row_place"), "2023", 41.0e6
                ),
            ),
            requested_places=("country/DEU",),
            place_names={"country/DEU": _mark("unused_place")},
            facet_id="f3",
        ),
    )


def _make_marked_empty_table(table_id: str = "t4") -> CachedTable:
    """Builds an empty 0-row fetched table with distinct valid test DCIDs."""
    return CachedTable(
        table_id=table_id,
        table=ObservationTable(
            variable_dcid="Count_Empty_Indicator",
            variable_name=_mark("empty_variable"),
            unit=_mark("empty_unit"),
            scaling_factor=None,
            provenance=Provenance(),
            rows=(),
            requested_places=("country/EMPTY",),
            place_names={"country/EMPTY": _mark("empty_place")},
            facet_id="f_empty",
        ),
    )


def _make_marked_derived_table(table_id: str = "s9") -> CachedTable:
    """Builds a derived table with distinct valid test DCIDs."""
    return CachedTable(
        table_id=table_id,
        table=ObservationTable(
            variable_dcid="Derived_Extra_Metric",
            variable_name=_mark("derived_variable"),
            unit=_mark("derived_unit"),
            scaling_factor=None,
            provenance=Provenance(),
            rows=(
                ObservationRow(
                    "country/DERIVED", _mark("derived_row_place"), "2023", 1.5
                ),
            ),
            requested_places=("country/DERIVED",),
            place_names={"country/DERIVED": _mark("derived_place")},
        ),
    )


def _make_marked_addend_table(table_id: str = "t5") -> CachedTable:
    """Builds a marked table that a derived step adds to table `t1`.

    The table shares the place, the dates, and the unit of `t1`.
    """
    return CachedTable(
        table_id=table_id,
        table=ObservationTable(
            variable_dcid="Count_Person_Urban",
            variable_name=_mark("addend_variable"),
            unit=_mark("unit"),
            scaling_factor=None,
            provenance=Provenance(),
            rows=(
                ObservationRow("country/FRA", _mark("row_place"), "2022", 1.0),
                ObservationRow("country/FRA", _mark("row_place"), "2023", 2.0),
            ),
            requested_places=("country/FRA",),
            place_names={"country/FRA": _mark("place")},
            facet_id="f5",
        ),
    )


def _make_marked_diagnostic() -> StepRefusalDiagnostic:
    """Builds a step refusal with a marked message and alternative sources."""
    return StepRefusalDiagnostic(
        refusal_reason="insufficient_coverage",
        message=_mark("diagnostic"),
        step_id="s1",
        script="rank_cohort",
        input_table_ids=("t1",),
        coverage=None,
        alternative_sources=_make_marked_table().table.alternative_sources,
        completed_results=(),
    )


def _plant_synthesis_markers(
    monkeypatch: pytest.MonkeyPatch, *, has_chart_block: bool = True
) -> None:
    """Makes synthesis and follow-up generation produce marked text.

    Args:
        monkeypatch: The fixture that replaces the two model calls.
        has_chart_block: Whether the answer holds a chart block of `t1`
            that has a marked title and a marked unit.

    The answer always ends with three chart blocks that the server drops.
    The first has a marked title, a marked table ID that the model invented,
    and a marked unit. The second is not valid JSON and holds a marker. The
    third has a marked title and names `t9`, which the turn did not fetch.
    """
    chart = json.dumps(
        {
            "kind": "line",
            "tables": ["t1"],
            "places": ["country/FRA"],
            "title": _mark("chart_title"),
            "unit": _mark("chart_unit"),
        }
    )
    rejected_chart = json.dumps(
        {
            "kind": "line",
            "tables": [_mark("rejected_chart_table")],
            "title": _mark("rejected_chart_title"),
            "unit": _mark("rejected_chart_unit"),
        }
    )
    broken_chart = f'{{"kind": "map", "title": "{_mark("broken_chart_text")}"'
    unfetched_chart = json.dumps(
        {
            "kind": "map",
            "tables": ["t9"],
            "title": _mark("unfetched_chart_title"),
        }
    )
    answer = f"# {_mark('title')}\n\n{_mark('answer')}"
    if has_chart_block:
        answer += f"\n\n```chart\n{chart}\n```"
    for dropped in (rejected_chart, broken_chart, unfetched_chart):
        answer += f"\n\n```chart\n{dropped}\n```"

    async def stream_marked_answer() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("thought", _mark("synthesis_thought"))
        yield StreamChunk("text", answer)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_marked_answer()

    async def generate_follow_ups(*args: object) -> list[str]:
        return [_mark("follow_up")]

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)
    monkeypatch.setattr(
        chat_pipeline, "generate_follow_up_questions", generate_follow_ups
    )


def _plant_model_specification_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, ...]:
    """Makes the turn complete with a marked specification from the model.

    The specification derives a table whose variable ID, name, and unit the
    model wrote. Before it, the server rejected three specifications, one
    for each rejection reason. Each rejection holds marked errors, the two
    that parsed hold the marked text of a specification, and the one that
    ran holds a diagnostic with a marked message.

    Returns:
        The names of the markers that the turn holds.
    """
    specification = AnalysisSpecification.model_validate(
        {
            "steps": [
                {
                    "step_id": "s1",
                    "script": "analyze_timeseries",
                    "table": "t1",
                },
                {
                    "step_id": "s2",
                    "script": "rank_cohort",
                    "table": "t2",
                    "n": 1,
                },
                {
                    "step_id": "s3",
                    "script": "compute_derived_metric",
                    "left": "t5",
                    "right": "t1",
                    "operation": "sum",
                    "derived_variable_dcid": _mark("derived_dcid"),
                    "derived_variable_name": _mark("derived_name"),
                    "derived_unit": _mark("derived_step_unit"),
                },
            ],
            "findings": [_mark("finding")],
            "missing": [_mark("missing")],
            "related": [_mark("related")],
        }
    )
    rejected = AnalysisSpecification.model_validate(
        {
            "steps": [
                {
                    "step_id": "s1",
                    "script": "compute_derived_metric",
                    "left": "t1",
                    "right": "t2",
                    "derived_variable_dcid": _mark("rejected_dcid"),
                    "derived_variable_name": _mark("rejected_name"),
                    "derived_unit": _mark("rejected_unit"),
                },
                {"step_id": "s2", "script": "rank_cohort", "table": "s1"},
            ],
            "findings": [_mark("rejected_finding")],
            "missing": [_mark("rejected_missing")],
            "related": [_mark("rejected_related")],
        }
    )
    diagnostic = replace(_make_marked_diagnostic(), step_id="s2")

    async def run_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        thought_callback: ThoughtCallback,
        **_: object,
    ) -> DiscoveryResult:
        thought_callback(_mark("discovery_thought"), 1)
        cache.store_fetched(_make_marked_table())
        cache.store_fetched(_make_marked_cohort_table("t2"))
        cache.store_fetched(_make_marked_unused_table("t3"))
        cache.store_fetched(_make_marked_empty_table("t4"))
        cache.store_fetched(_make_marked_addend_table("t5"))
        executed = await execute_specification(specification, cache)
        assert isinstance(executed, AnalysisDigest)
        derived_entry = _make_marked_derived_table("s9")
        cache.store_derived(derived_entry)
        first_result = replace(
            executed.results[0],
            caveats=(*executed.results[0].caveats, _mark("caveat")),
        )
        derived_result = analyze_timeseries(derived_entry.table, step_id="s9")
        digest = AnalysisDigest.from_results(
            (first_result, *executed.results[1:], derived_result),
            missing_notes=executed.missing_notes,
        )
        return DiscoveryResult(
            tool_calls=[dict(_MARKED_TOOL_CALL)],
            specification=specification,
            digest=digest,
            rejected_submissions=[
                RejectedSubmission(
                    round_number=1,
                    reason="schema_invalid",
                    errors=(_mark("schema_error"),),
                ),
                RejectedSubmission(
                    round_number=2,
                    reason="reference_invalid",
                    errors=(_mark("reference_error"),),
                    specification=rejected,
                ),
                RejectedSubmission(
                    round_number=3,
                    reason="processing_failed",
                    errors=(
                        _mark("rejection_error"),
                        diagnostic.format_for_retry(),
                    ),
                    specification=rejected,
                    diagnostic=diagnostic,
                ),
            ],
            diagnostics=[(3, diagnostic)],
        )

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_loop)
    return (
        "discovery_thought",
        "tool_argument",
        "tool_result",
        "schema_error",
        "reference_error",
        "rejection_error",
        "diagnostic",
        "finding",
        "missing",
        "related",
        "derived_dcid",
        "derived_name",
        "derived_step_unit",
        "rejected_dcid",
        "rejected_name",
        "rejected_unit",
        "rejected_finding",
        "rejected_missing",
        "rejected_related",
        "addend_variable",
        *_TABLE_MARKERS,
        *_SOURCE_MARKERS,
        *_ALT_SOURCE_MARKERS,
        *_UNUSED_AND_DERIVED_MARKERS,
        *_SYNTHESIS_MARKERS,
    )


def _plant_default_specification_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, ...]:
    """Makes the turn complete with the default specification.

    The model's last specification was refused with a marked diagnostic, so
    the default specification answers the turn. Its first run is refused
    with a second marked diagnostic, and its second run succeeds. The server
    also receives marked variable metadata before the first run. The frames
    of this turn hold the source that the metadata names, and they do not
    hold the table's own source.

    The answer does not hold a chart block, so the server appends a default
    chart. The test replaces that chart with a bar chart that has a marked
    title and a marked unit, and that names a variable and a place that the
    turn did not fetch beside the variable and the place of `t1`.

    Returns:
        The names of the markers that the turn holds.
    """
    diagnostic = _make_marked_diagnostic()
    default_refusals: list[ProcessingDiagnostic] = [
        replace(
            diagnostic,
            message=_mark("default_diagnostic"),
            input_table_ids=("t9",),
        )
    ]
    metadata: JsonObject = {
        "provenances": {
            "dc/base/marked": {
                "properties": {
                    "source": _mark("metadata_provider"),
                    "url": "https://example.org/",
                }
            }
        },
        "variables": {
            "Count_Person": {
                "facets": [{"id": "f1", "provenanceId": "dc/base/marked"}]
            }
        },
    }

    async def refuse_first_run(
        specification: AnalysisSpecification, cache: TurnCache
    ) -> AnalysisDigest | ProcessingDiagnostic:
        if default_refusals:
            return default_refusals.pop()
        return await execute_specification(specification, cache)

    async def describe_variable(name: str, arguments: JsonObject) -> JsonObject:
        return {"content": [{"type": "text", "text": json.dumps(metadata)}]}

    def build_marked_default_charts(*args: object) -> tuple[ResolvedChart, ...]:
        return (
            ResolvedBarChart(
                title=_mark("default_chart_title"),
                unit=_mark("default_chart_unit"),
                variable_dcids=("Count_Person", _mark("chart_variable")),
                facet_ids=(
                    ("Count_Person", "f1"),
                    (_mark("chart_variable"), "f1"),
                ),
                scope=PlaceList(("country/FRA", _mark("chart_place"))),
            ),
        )

    _plant_synthesis_markers(monkeypatch, has_chart_block=False)
    monkeypatch.setattr(
        chat_pipeline, "build_default_charts", build_marked_default_charts
    )
    monkeypatch.setattr(
        chat_pipeline, "execute_specification", refuse_first_run
    )
    monkeypatch.setattr(mcp_client, "async_call_tool", describe_variable)
    _install_loop(
        monkeypatch,
        DiscoveryResult(
            tool_calls=[dict(_MARKED_TOOL_CALL)],
            processing_retries=2,
            last_diagnostic=diagnostic,
            diagnostics=[(2, diagnostic)],
        ),
        _make_marked_table(),
        _make_marked_cohort_table("t2"),
        _make_marked_empty_table("t3"),
    )
    return (
        "tool_argument",
        "tool_result",
        "diagnostic",
        "default_diagnostic",
        "metadata_provider",
        "default_chart_title",
        "default_chart_unit",
        "chart_variable",
        "chart_place",
        *_TABLE_MARKERS,
        *_ANSWER_MARKERS,
    )


def _plant_failed_default_specification_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, ...]:
    """Makes the turn complete after every run of the default specification
    refused.

    The loop ends at a bound with two tables. Each run of the default
    specification is refused with a marked diagnostic that names `t1`, so
    the retry leaves `t1` out, and the server does not try a third time.

    Returns:
        The names of the markers that the turn holds.
    """
    diagnostic = replace(
        _make_marked_diagnostic(), message=_mark("failed_default_diagnostic")
    )

    async def refuse_every_run(
        specification: AnalysisSpecification, cache: TurnCache
    ) -> ProcessingDiagnostic:
        return diagnostic

    monkeypatch.setattr(
        chat_pipeline, "execute_specification", refuse_every_run
    )
    _install_loop(
        monkeypatch,
        DiscoveryResult(tool_calls=[dict(_MARKED_TOOL_CALL)], truncated=True),
        _make_marked_table(),
        _make_marked_cohort_table("t2"),
    )
    return (
        "tool_argument",
        "tool_result",
        "failed_default_diagnostic",
        "variable",
        "place",
        "unit",
        "cohort_variable",
        "cohort_place",
        "cohort_unit",
        *_SYNTHESIS_MARKERS,
    )


def _plant_unavailable_report_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, ...]:
    """Makes the turn complete with a marked report that data is unavailable.

    Returns:
        The names of the markers that the turn holds.
    """
    report = UnavailableReport(
        searched_indicators=[_mark("searched_indicator")],
        searched_places=[_mark("searched_place")],
        reason=_mark("unavailable_reason"),
        related_available=[_mark("related_available")],
    )
    _install_loop(monkeypatch, DiscoveryResult(unavailable=report))
    return (
        "searched_indicator",
        "searched_place",
        "unavailable_reason",
        "related_available",
        *_SYNTHESIS_MARKERS,
    )


def _plant_clarification_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, ...]:
    """Makes the turn end with a marked clarification question.

    Returns:
        The names of the markers that the turn holds.
    """

    async def clarify(*args: object, **_: object) -> Clarification:
        return Clarification(_mark("clarification"), _CLASSIFICATION)

    monkeypatch.setattr(chat_pipeline, "classify_query", clarify)
    return ("clarification",)


def _plant_refusal_markers(monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    """Makes the classifier refuse the turn with a marked message.

    Returns:
        The names of the markers that the turn holds.
    """

    async def refuse(*args: object, **_: object) -> Admitted:
        raise TurnRefusedError(
            RefusedReason.OFF_DOMAIN, _mark("refusal_message")
        )

    monkeypatch.setattr(chat_pipeline, "classify_query", refuse)
    return ("refusal_message",)


def _plant_failure_markers(monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    """Makes the discovery loop fail with a marked message.

    The loop fails after a marked thought and a marked tool call.

    Returns:
        The names of the markers that the turn holds.
    """

    async def run_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        thought_callback: ThoughtCallback,
        result: DiscoveryResult,
        **_: object,
    ) -> DiscoveryResult:
        thought_callback(_mark("discovery_thought"), 1)
        result.tool_calls.append(dict(_MARKED_TOOL_CALL))
        raise McpLoopError(
            ErrorType.MCP_TIMEOUT,
            _mark("error_message"),
            is_retryable=True,
            result=result,
        )

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_loop)
    return (
        "discovery_thought",
        "tool_argument",
        "tool_result",
        "error_message",
    )


# The tables of a marked turn as the `chat_turn` record holds them.
_LOGGED_MARKED_T1: JsonObject = {
    "table_id": "t1",
    "used_in_answer": True,
    "variable_dcid": "Count_Person",
    "facet_id": "f1",
    "row_count": 2,
    "parent_place_dcid": None,
    "child_place_type": None,
    "places_with_data_count": 1,
    "place_dcids": ["country/FRA"],
    "earliest_date": "2022",
    "latest_date": "2023",
}
_LOGGED_MARKED_T2: JsonObject = {
    "table_id": "t2",
    "used_in_answer": True,
    "variable_dcid": "Median_Income_Household",
    "facet_id": "f2",
    "row_count": 2,
    "parent_place_dcid": "geoId/06",
    "child_place_type": "County",
    "places_with_data_count": 2,
    "place_dcids": [],
    "earliest_date": "2023",
    "latest_date": "2023",
}
_LOGGED_MARKED_T3: JsonObject = {
    "table_id": "t3",
    "used_in_answer": False,
    "variable_dcid": "Count_Household",
    "facet_id": "f3",
    "row_count": 1,
    "parent_place_dcid": None,
    "child_place_type": None,
    "places_with_data_count": 1,
    "place_dcids": ["country/DEU"],
    "earliest_date": "2023",
    "latest_date": "2023",
}
_LOGGED_MARKED_T5: JsonObject = {
    **_LOGGED_MARKED_T1,
    "table_id": "t5",
    "variable_dcid": "Count_Person_Urban",
    "facet_id": "f5",
}
# The scripts of the specification that the server rejects on a marked turn.
_REJECTED_SCRIPTS: list[JsonValue] = ["compute_derived_metric", "rank_cohort"]
# The three chart blocks that the server drops from the answer of a marked
# turn with data, as the `chat_turn` record holds them. The server drops the
# first two before it parses them, so they do not have a kind.
_LOGGED_MARKED_REJECTIONS: list[JsonValue] = [
    {"index": 0, "kind": None, "reason": "invalid_specification"},
    {"index": 1, "kind": None, "reason": "invalid_specification"},
    {"index": 2, "kind": "map", "reason": "unknown_table"},
]
# The four chart blocks that the server drops from the answer of a marked
# turn without data. The first is the chart block of `t1`.
_LOGGED_MARKED_REJECTIONS_WITHOUT_DATA: list[JsonValue] = [
    {"index": 0, "kind": "line", "reason": "turn_without_data"},
    {"index": 1, "kind": None, "reason": "invalid_specification"},
    {"index": 2, "kind": None, "reason": "invalid_specification"},
    {"index": 3, "kind": "map", "reason": "turn_without_data"},
]
# `_MODEL_SPECIFICATION_RECORD`, `_DEFAULT_SPECIFICATION_RECORD`,
# `_FAILED_DEFAULT_SPECIFICATION_RECORD`, and `_UNAVAILABLE_RECORD` hold the
# keys of the `chat_turn` record that describe the data, the analysis, the
# dropped chart blocks, the tool calls, and the follow-up questions of a
# marked turn. `_RECORD_WITHOUT_ANALYSIS` holds them for a turn that ended
# before synthesis.
_MODEL_SPECIFICATION_RECORD: JsonObject = {
    "tables": [
        _LOGGED_MARKED_T1,
        _LOGGED_MARKED_T2,
        _LOGGED_MARKED_T3,
        _LOGGED_MARKED_T5,
    ],
    "highlighted_places": [
        {"place_dcid": "country/FRA", "source": "timeseries"},
        {"place_dcid": "geoId/06085", "source": "ranked_top"},
        {"place_dcid": "geoId/06001", "source": "ranked_bottom"},
    ],
    "specification_origin": "model",
    "script_steps": [
        _log_step(0, "analyze_timeseries"),
        _log_step(1, "rank_cohort"),
        _log_step(2, "compute_derived_metric"),
    ],
    "rejected_submissions": [
        {
            "round_number": 1,
            "reason": "schema_invalid",
            "scripts": [],
            "failed_step_id": None,
            "failed_script": None,
            "refusal_reason": None,
            "timed_out": False,
        },
        {
            "round_number": 2,
            "reason": "reference_invalid",
            "scripts": _REJECTED_SCRIPTS,
            "failed_step_id": None,
            "failed_script": None,
            "refusal_reason": None,
            "timed_out": False,
        },
        {
            "round_number": 3,
            "reason": "processing_failed",
            "scripts": _REJECTED_SCRIPTS,
            "failed_step_id": "s2",
            "failed_script": "rank_cohort",
            "refusal_reason": "insufficient_coverage",
            "timed_out": False,
        },
    ],
    "charts": [{**_LOGGED_FRANCE_CHART, "origin": "model"}],
    "charts_rejected": 3,
    "chart_rejections": _LOGGED_MARKED_REJECTIONS,
    "tool_call_count": 0,
    "tool_call_counts": [],
    "follow_ups_emitted": 1,
    "follow_ups_canceled": False,
    "truncated_lists": [],
}
_DEFAULT_SPECIFICATION_RECORD: JsonObject = {
    "tables": [_LOGGED_MARKED_T1, _LOGGED_MARKED_T2],
    "highlighted_places": [
        {"place_dcid": "country/FRA", "source": "timeseries"},
        {"place_dcid": "geoId/06085", "source": "ranked_top"},
        {"place_dcid": "geoId/06001", "source": "ranked_top"},
    ],
    "specification_origin": "default",
    "script_steps": [
        _log_step(0, "analyze_timeseries"),
        _log_step(1, "rank_cohort"),
    ],
    "rejected_submissions": [],
    "charts": [{**_LOGGED_FRANCE_CHART, "kind": "bar"}],
    "charts_rejected": 3,
    "chart_rejections": _LOGGED_MARKED_REJECTIONS,
    "tool_call_count": 2,
    "tool_call_counts": [
        {"tool": "get_variable_metadata", "actor": "server", "count": 2}
    ],
    "follow_ups_emitted": 1,
    "follow_ups_canceled": False,
    "truncated_lists": [],
}
_FAILED_DEFAULT_SPECIFICATION_RECORD: JsonObject = {
    "tables": [
        {**_LOGGED_MARKED_T1, "used_in_answer": False},
        _LOGGED_MARKED_T2,
    ],
    "highlighted_places": [],
    "specification_origin": "default",
    "script_steps": [
        _log_step(0, "rank_cohort", "refused", "insufficient_coverage")
    ],
    "rejected_submissions": [],
    "charts": [],
    "charts_rejected": 4,
    "chart_rejections": _LOGGED_MARKED_REJECTIONS_WITHOUT_DATA,
    "tool_call_count": 2,
    "tool_call_counts": [
        {"tool": "get_variable_metadata", "actor": "server", "count": 2}
    ],
    "follow_ups_emitted": 1,
    "follow_ups_canceled": False,
    "truncated_lists": [],
}
_RECORD_WITHOUT_ANALYSIS: JsonObject = {
    "tables": [],
    "highlighted_places": [],
    "specification_origin": None,
    "script_steps": [],
    "rejected_submissions": [],
    "charts": [],
    "charts_rejected": 0,
    "chart_rejections": [],
    "tool_call_count": 0,
    "tool_call_counts": [],
    "follow_ups_emitted": 0,
    "follow_ups_canceled": False,
    "truncated_lists": [],
}
_UNAVAILABLE_RECORD: JsonObject = {
    **_RECORD_WITHOUT_ANALYSIS,
    "charts_rejected": 4,
    "chart_rejections": _LOGGED_MARKED_REJECTIONS_WITHOUT_DATA,
    "follow_ups_emitted": 1,
}


@pytest.mark.parametrize(
    ("plant_markers", "expected"),
    [
        pytest.param(
            _plant_model_specification_markers,
            _MODEL_SPECIFICATION_RECORD,
            id="model specification",
        ),
        pytest.param(
            _plant_default_specification_markers,
            _DEFAULT_SPECIFICATION_RECORD,
            id="default specification",
        ),
        pytest.param(
            _plant_failed_default_specification_markers,
            _FAILED_DEFAULT_SPECIFICATION_RECORD,
            id="failed default specification",
        ),
        pytest.param(
            _plant_unavailable_report_markers,
            _UNAVAILABLE_RECORD,
            id="unavailable",
        ),
        pytest.param(
            _plant_clarification_markers,
            _RECORD_WITHOUT_ANALYSIS,
            id="clarification",
        ),
        pytest.param(
            _plant_refusal_markers, _RECORD_WITHOUT_ANALYSIS, id="refused"
        ),
        pytest.param(
            _plant_failure_markers, _RECORD_WITHOUT_ANALYSIS, id="failed"
        ),
    ],
)
@pytest.mark.asyncio
async def test_the_chat_turn_record_does_not_contain_conversation_text(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    plant_markers: Callable[[pytest.MonkeyPatch], tuple[str, ...]],
    expected: JsonObject,
) -> None:
    # Test: The `chat_turn` line does not contain any text from the
    #   conversation. It describes the data and the analysis of the turn in
    #   codes and verified DCIDs, without leaking empty fetches or derived
    #   tables.
    # Situation: Every piece of free text of a turn is a marker string. The
    #   transcript marks the query, the idempotency keys, the summary, and
    #   the query, the answer, and the data scope names of an earlier turn.
    #   Synthesis marks a thought, the title, the text, the title and the
    #   unit of a chart block, and a follow-up question. It also writes
    #   three chart blocks that the server drops: one whose title, invented
    #   table ID, and unit are markers, one that is not valid JSON and holds
    #   a marker, and one with a marked title that names a table the turn
    #   did not fetch. Each case then
    #   marks the text of one kind of turn. The first is a specification
    #   from the model, with named-place, cohort, unused, empty 0-row, and
    #   derived tables, marked caveats and missing notes, a derived step
    #   whose variable ID, name, and unit the model wrote, and three
    #   rejected specifications with marked errors, a marked diagnostic, and
    #   marked specification text. The second is the default specification
    #   after a refusal, whose default chart has a marked title and unit and
    #   names a variable and a place that the turn did not fetch. The third
    #   is a default specification whose every run refuses with a marked
    #   message. The others are a report that data is unavailable, a
    #   clarification, a refused turn, and a failed turn. The debug report
    #   is on.
    # Expectation: Each marker that the case plants appears in a frame of
    #   the turn, which shows that the turn held it. The server writes
    #   exactly one line, and the raw line does not contain any marker or
    #   any DCID from an empty fetch or a derived table. `tables`,
    #   `highlighted_places`, `specification_origin`, `script_steps`,
    #   `rejected_submissions`, and `charts` hold the expected codes and
    #   verified DCIDs. Each chart keeps only the variable and the place of
    #   `t1`. `chart_rejections` lists each dropped chart block by its
    #   position, its kind, and its reason code, and `charts_rejected` is
    #   their number. On a turn without data the server also drops the chart
    #   block of `t1`. `tool_call_counts` holds the metadata requests that
    #   the server sent before a default specification ran.
    #   `follow_ups_emitted` is 1 on a turn that sent the marked follow-up
    #   question and 0 on a turn that ended before the follow-up phase.
    monkeypatch.setenv(DEBUG_REPORT_ENV, "on")
    _plant_synthesis_markers(monkeypatch)
    planted = plant_markers(monkeypatch)

    await chat_pipeline.run_turn(_MARKED_TRANSCRIPT, turn.emit)

    turn_text = json.dumps([data for _, data in turn.events])
    for name in planted:
        assert _mark(name) in turn_text, name
    (line,) = structured_lines
    assert _MARKER_PREFIX not in line
    for excluded in (
        "Count_Empty_Indicator",
        "country/EMPTY",
        "f_empty",
        "Derived_Extra_Metric",
        "country/DERIVED",
        "s9",
    ):
        assert excluded not in line
    parsed = json.loads(line)
    assert isinstance(parsed, dict)
    assert parsed["event"] == "chat_turn"
    assert parsed["tables_truncated"] is False
    assert parsed["tokens"]["interrupted_stream_calls"] == 0
    assert {key: parsed[key] for key in expected} == expected


_INCLUDED_CONTENT_CONFIG = AgentConfig(
    prompts=Prompts(
        discovery=f"Gather data ({_mark('discovery_prompt')}).",
        synthesis=f"Write prose ({_mark('synthesis_prompt')}).",
    ),
    telemetry=TelemetryConfig(content="included"),
)
# The text fields of a `chat_turn_content` record of a turn that did not send
# any answer text.
_CONTENT_WITHOUT_ANSWER: JsonObject = {
    "answer_text": None,
    "title": None,
    "chart_titles": [],
    "follow_up_questions": [],
}


@pytest.mark.parametrize(
    ("plant_markers", "expected"),
    [
        pytest.param(
            _plant_model_specification_markers,
            {
                "answer_text": _mark("answer"),
                "title": _mark("title"),
                "chart_titles": [_mark("chart_title")],
                "follow_up_questions": [_mark("follow_up")],
            },
            id="answered with data",
        ),
        pytest.param(
            _plant_unavailable_report_markers,
            {
                **_CONTENT_WITHOUT_ANSWER,
                "answer_text": _mark("answer"),
                "follow_up_questions": [_mark("follow_up")],
            },
            id="answered without data",
        ),
        pytest.param(
            _plant_clarification_markers,
            {**_CONTENT_WITHOUT_ANSWER, "answer_text": _mark("clarification")},
            id="clarification",
        ),
        pytest.param(
            _plant_refusal_markers, _CONTENT_WITHOUT_ANSWER, id="refused"
        ),
        pytest.param(
            _plant_failure_markers, _CONTENT_WITHOUT_ANSWER, id="failed"
        ),
    ],
)
@pytest.mark.asyncio
async def test_the_chat_turn_content_record_holds_only_the_text_of_the_turn(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    plant_markers: Callable[[pytest.MonkeyPatch], tuple[str, ...]],
    expected: JsonObject,
) -> None:
    # Test: The records and spans of a turn when `telemetry.content` is
    #   `"included"`.
    # Situation: Marked turns of the test above run with `telemetry.content`
    #   set to `"included"`: an answer with data, an answer without data, a
    #   clarification, a refused turn, and a failed turn. The debug report
    #   is on, and an exporter collects the spans.
    # Expectation: The server writes the `chat_turn` line and then one
    #   `chat_turn_content` line. The `chat_turn` line and the spans do not
    #   contain any marker. The content record has exactly the keys below:
    #   the IDs and the index of the `chat_turn` record, the marked query,
    #   and the marked text that the turn sent to the browser. It therefore
    #   does not hold a thought, a prompt, an earlier turn, the summary, a
    #   tool argument or result, a refusal or error message, or the text of
    #   a dropped chart block.
    monkeypatch.setenv(DEBUG_REPORT_ENV, "on")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        telemetry_module, "_tracer", provider.get_tracer(__name__)
    )
    _use_config(monkeypatch, _INCLUDED_CONTENT_CONFIG)
    _plant_synthesis_markers(monkeypatch)
    plant_markers(monkeypatch)

    await chat_pipeline.run_turn(_MARKED_TRANSCRIPT, turn.emit)

    usage_line, content_line = structured_lines
    assert _MARKER_PREFIX not in usage_line
    spans = exporter.get_finished_spans()
    assert spans
    for span in spans:
        assert _MARKER_PREFIX not in telemetry_module.format_span(span)
    usage = json.loads(usage_line)
    content = json.loads(content_line)
    expected_record: JsonObject = {
        "severity": "INFO",
        "message": "chat turn content",
        "event": "chat_turn_content",
        "schema_version": 1,
        "turn_id": usage["turn_id"],
        "conversation_id": _CONVERSATION_ID,
        "turn_index": usage["turn_index"],
        "query": _mark("query"),
        **expected,
        "is_content_truncated": False,
    }
    assert content == expected_record
    assert list(content.keys()) == list(expected_record.keys())


@pytest.mark.parametrize(
    ("is_chat_disabled", "budget_env", "is_config_missing", "expected_reason"),
    [
        pytest.param(True, None, False, ErrorType.CHAT_DISABLED, id="chat"),
        pytest.param(
            False,
            DAILY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            False,
            ErrorType.DAILY_TOKEN_BUDGET_EXHAUSTED,
            id="daily budget",
        ),
        pytest.param(
            False,
            HOURLY_TOKEN_BUDGET_PER_INSTANCE_ENV,
            False,
            ErrorType.HOURLY_TOKEN_BUDGET_EXHAUSTED,
            id="hourly budget",
        ),
        pytest.param(
            False, None, True, ErrorType.CONFIG_MISSING, id="config missing"
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_turn_ending_before_config_load_writes_no_content(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    is_chat_disabled: bool,
    budget_env: str | None,
    is_config_missing: bool,
    expected_reason: ErrorType,
) -> None:
    # Test: The records of a turn that ends before configuration loads.
    # Situation: Chat is disabled or the daily or hourly token budget is
    #   exhausted while `telemetry.content` is `"included"`, or the
    #   configuration is missing. The query is marked.
    # Expectation: The server writes only the `chat_turn` line, with
    #   `expected_reason`, and the line does not contain any marker.
    loaded = (
        None
        if is_config_missing
        else replace(
            _INCLUDED_CONTENT_CONFIG,
            chat=ChatConfig(enabled=not is_chat_disabled),
        )
    )
    _use_config(monkeypatch, loaded)
    if budget_env is not None:
        monkeypatch.setenv(budget_env, "10")
        record_token_usage(10)
        structured_lines.clear()

    await chat_pipeline.run_turn(_MARKED_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["outcome_reason"] == expected_reason
    assert _MARKER_PREFIX not in json.dumps(record)


@pytest.mark.asyncio
async def test_a_failure_to_write_the_content_record_does_not_fail_the_turn(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Test: The guard around the `chat_turn_content` record.
    # Situation: `telemetry.content` is `"included"`, `DEBUG_REPORT` is
    #   `"on"`, and `build_content_record` raises a `RuntimeError` whose
    #   message holds text.
    # Expectation: `run_turn` returns normally, the `chat_turn` record is
    #   still written, the debug report is still emitted, and one error logs
    #   only the exception type without its message.
    detail = "text that must not be logged"

    def fail(*args: object, **_: object) -> None:
        raise RuntimeError(detail)

    monkeypatch.setenv(DEBUG_REPORT_ENV, "on")
    _use_config(monkeypatch, _INCLUDED_CONTENT_CONFIG)
    monkeypatch.setattr(chat_pipeline, "build_content_record", fail)

    with caplog.at_level(logging.ERROR, logger=chat_pipeline.__name__):
        await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.list_event_names()[-3:] == [
        "terminal",
        "follow_ups",
        "debug_report",
    ]
    _get_chat_turn_record(structured_lines)
    (error,) = [
        entry
        for entry in caplog.records
        if entry.name == chat_pipeline.__name__
    ]
    assert error.getMessage() == (
        "Writing the chat_turn_content record failed with RuntimeError"
    )
    assert detail not in caplog.text


def test_a_rejected_transcript_writes_no_markers_when_content_is_included(
    monkeypatch: pytest.MonkeyPatch, structured_lines: list[str]
) -> None:
    # Test: `transcript_rejected` remains free of markers when content is
    #   `"included"`.
    # Situation: `telemetry.content` is `"included"` and `load_transcript`
    #   rejects a forged transcript carrying markers.
    # Expectation: One `transcript_rejected` line is written without any
    #   marker.
    _use_config(monkeypatch, _INCLUDED_CONTENT_CONFIG)
    request = _Request(
        message=_mark("query"),
        idempotency_key=_mark("key"),
        turns=_MARKED_TRANSCRIPT.turns,
        compacted_summary=_mark("summary"),
        conversation_id=_CONVERSATION_ID,
    )

    with pytest.raises(TranscriptError):
        load_transcript(request)

    (line,) = structured_lines
    assert json.loads(line)["event"] == "transcript_rejected"
    assert _MARKER_PREFIX not in line


@pytest.mark.asyncio
async def test_a_canceled_synthesis_writes_emitted_content_when_included(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `chat_turn_content` on a turn canceled mid-synthesis.
    # Situation: `telemetry.content` is `"included"`, and synthesis emits a
    #   title and one paragraph followed by an unfinished trailing line
    #   before raising `asyncio.CancelledError`.
    # Expectation: `run_turn` re-raises `asyncio.CancelledError`, writes
    #   `chat_turn` with `terminal_state` `"canceled"`, and writes
    #   `chat_turn_content` holding only the emitted title and paragraph with
    #   no follow-up questions.
    async def stream_then_cancel() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", "# France\n\nAbout 68 million.\n\nunfinished")
        raise asyncio.CancelledError

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_then_cancel()

    _use_config(monkeypatch, _INCLUDED_CONTENT_CONFIG)
    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    with pytest.raises(asyncio.CancelledError):
        await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    usage_line, content_line = structured_lines
    assert json.loads(usage_line)["terminal_state"] == "canceled"
    content = json.loads(content_line)
    assert content["event"] == "chat_turn_content"
    assert content["title"] == "France"
    assert content["answer_text"] == "About 68 million."
    assert content["follow_up_questions"] == []


@pytest.mark.asyncio
async def test_the_chat_turn_record_tracks_tables_used_across_derived_steps(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
) -> None:
    # Test: `used_in_answer` on `chat_turn.tables` across a multi-step derived
    #   specification.
    # Situation: Discovery fetches child-place cohort tables `t1` and `t2` plus
    #   an unused named-place table `t3`. Step `s1` derives a ratio table from
    #   `t1` and `t2`, and step `s2` ranks `s1` with focal place `geoId/03`.
    # Expectation: `chat_turn.tables` lists `t1`, `t2`, and `t3` (excluding
    #   derived `s1`), marks `t1` and `t2` as `used_in_answer: true` and `t3`
    #   as `used_in_answer: false`, and starts `highlighted_places` with
    #   `geoId/03` (`ranked_focal`).
    spec = AnalysisSpecification.model_validate(
        {
            "focal_places": ["geoId/03"],
            "steps": [
                {
                    "step_id": "s1",
                    "script": "compute_derived_metric",
                    "left": "t1",
                    "right": "t2",
                    "operation": "ratio",
                },
                {
                    "step_id": "s2",
                    "script": "rank_cohort",
                    "table": "s1",
                },
            ],
        }
    )

    async def run_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        **_: object,
    ) -> DiscoveryResult:
        cache.store_fetched(
            _make_state_cohort("t1", "Count_Person", "01 02 03 04")
        )
        cache.store_fetched(
            _make_state_cohort("t2", "Area_Land", "01 02 03 04")
        )
        cache.store_fetched(_make_table("t3", places=("country/ESP",)))
        digest = await execute_specification(spec, cache)
        assert isinstance(digest, AnalysisDigest)
        return DiscoveryResult(specification=spec, digest=digest)

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_loop)
    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    (line,) = structured_lines
    parsed = json.loads(line)
    assert [
        (entry["table_id"], entry["used_in_answer"])
        for entry in parsed["tables"]
    ] == [
        ("t1", True),
        ("t2", True),
        ("t3", False),
    ]
    assert parsed["highlighted_places"][0] == {
        "place_dcid": "geoId/03",
        "source": "ranked_focal",
    }


@pytest.mark.parametrize(
    ("debug_report_env", "request_debug", "should_emit"),
    [
        ("off", False, False),
        ("off", True, False),
        ("flag", False, False),
        ("flag", True, True),
        ("on", False, True),
        ("on", True, True),
    ],
)
@pytest.mark.asyncio
async def test_debug_report_gating_matrix(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    debug_report_env: str,
    request_debug: bool,
    should_emit: bool,
) -> None:
    # Test: Debug report frame emission gating matrix.
    # Situation: Combinations of DEBUG_REPORT environment setting and the
    #   per-request debug flag.
    # Expectation: DebugReportFrame is emitted if and only if should_emit is
    #   True; when emitted, it is the last frame of the stream.
    monkeypatch.setenv("DEBUG_REPORT", debug_report_env)

    await chat_pipeline.run_turn(
        _TRANSCRIPT, turn.emit, request_debug=request_debug
    )

    event_names = turn.list_event_names()
    assert ("debug_report" in event_names) is should_emit
    if should_emit:
        assert turn.events[-1][0] == "debug_report"


@pytest.mark.parametrize(
    ("env", "should_emit"),
    [
        pytest.param({}, True, id="configuration on"),
        pytest.param({DEBUG_REPORT_ENV: "off"}, False, id="DEBUG_REPORT=off"),
    ],
)
@pytest.mark.asyncio
async def test_debug_report_mode_from_the_config(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    env: dict[str, str],
    should_emit: bool,
) -> None:
    # Test: Debug report gating by `debug.report` in the configuration.
    # Situation: The loaded configuration sets `debug.report` to `"on"`, and
    #   `DEBUG_REPORT` is unset or `"off"`; the request does not ask for the
    #   report.
    # Expectation: The configured mode emits the frame when the variable is
    #   unset, and `DEBUG_REPORT=off` suppresses it.
    _use_config(
        monkeypatch,
        AgentConfig(
            prompts=Prompts(discovery="Gather data.", synthesis="Write prose."),
            debug=DebugConfig(report="on"),
        ),
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit, request_debug=False)

    assert ("debug_report" in turn.list_event_names()) is should_emit


@pytest.mark.asyncio
async def test_complete_turn_emits_debug_report_as_very_last_frame(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Emission order and complete debug report payload on a finished turn.
    # Situation: DEBUG_REPORT="on" and BUILD_SHA is set; discovery loop emits a
    #   thought and tool call, and synthesis streams a thought.
    # Expectation: debug_report is the very last frame after follow_ups,
    #   carrying follow-up tokens, follow_ups phase duration, used_table_ids,
    #   discovery and synthesis thoughts, tool calls, accepted specification
    #   and digest with specification_origin == "model", synthesis prompt and
    #   raw output, role_configs, prompt_hashes, and build_sha.
    monkeypatch.setenv("DEBUG_REPORT", "on")
    monkeypatch.setenv("BUILD_SHA", "test-build-sha-1234")

    async def run_loop_with_thought(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        thought_callback: ThoughtCallback,
        **_: object,
    ) -> DiscoveryResult:
        thought_callback("Looking up France.", 1)
        return await _run_accepted_loop(cache)

    async def stream_with_thought() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("thought", "Thinking about France.")
        yield StreamChunk("text", _ANSWER)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_with_thought()

    async def generate_follow_ups_with_tokens(
        query: str, topics: list[str], config: AgentConfig, usage: TokenUsage
    ) -> list[str]:
        usage.add(
            TokenCounts(prompt=10, candidates=5, thoughts=0, total=15),
            role=GeminiRole.FOLLOW_UP,
            model="gemini-follow",
        )
        return list(_FOLLOW_UPS) if topics else []

    monkeypatch.setattr(
        chat_pipeline, "execute_discovery_loop", run_loop_with_thought
    )
    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)
    monkeypatch.setattr(
        chat_pipeline,
        "generate_follow_up_questions",
        generate_follow_ups_with_tokens,
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    assert turn.events[-2][0] == "follow_ups"

    report = turn.events[-1][1]
    assert report["terminal_state"] == "complete"
    assert report["terminal_reason"] is None
    assert report["is_clarification"] is False
    assert report["build_sha"] == "test-build-sha-1234"
    tables = report["tables"]
    assert isinstance(tables, list)
    assert [
        t["table_id"]
        for t in tables
        if isinstance(t, dict) and t.get("used_in_answer")
    ] == ["t1"]
    assert report["specification_origin"] == "model"
    assert report["specification"] is not None

    assert report["thoughts"] == [
        {"phase": "discovery", "text": "Looking up France.", "round": 1},
        {
            "phase": "synthesis",
            "text": "Thinking about France.",
            "round": None,
        },
    ]

    tool_calls = report["tool_calls"]
    assert isinstance(tool_calls, list)
    assert len(tool_calls) == 1
    call = tool_calls[0]
    assert isinstance(call, dict)
    assert call["name"] == "fetch_observations"

    prompt_data = report["synthesis_prompt"]
    assert isinstance(prompt_data, dict)
    assert isinstance(prompt_data["text"], str)
    assert _QUESTION in prompt_data["text"]

    raw_data = report["synthesis_raw_output"]
    assert isinstance(raw_data, dict)
    assert isinstance(raw_data["text"], str)
    assert _ANSWER in raw_data["text"]

    durations = report["phase_durations_ms"]
    assert isinstance(durations, dict)
    assert "follow_ups" in durations

    duration_ms = report["duration_ms"]
    assert isinstance(duration_ms, (int, float))
    assert duration_ms > 0

    tokens = report["tokens"]
    assert isinstance(tokens, dict)
    total_token_count = tokens["total_token_count"]
    assert isinstance(total_token_count, int)
    assert total_token_count >= 15
    calls = tokens.get("calls")
    assert isinstance(calls, list)
    follow_up_calls = [
        c
        for c in calls
        if isinstance(c, dict) and c.get("phase") == "follow_up"
    ]
    assert len(follow_up_calls) == 1
    assert follow_up_calls[0]["total_token_count"] == 15
    assert follow_up_calls[0]["model"] == "gemini-follow"

    role_configs = report["role_configs"]
    assert isinstance(role_configs, list)
    assert len(role_configs) > 0

    prompt_hashes = report["prompt_hashes"]
    assert isinstance(prompt_hashes, dict)
    assert len(prompt_hashes) > 0


@pytest.mark.asyncio
async def test_default_specification_sets_origin_default_in_debug_report(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Specification origin when default specification runs on fallback.
    # Situation: The discovery loop ends without a specification or digest,
    #   so the turn resolves from the default specification over the cache.
    # Expectation: debug_report carries specification_origin == "default".
    monkeypatch.setenv("DEBUG_REPORT", "on")

    async def run_empty_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        **_: object,
    ) -> DiscoveryResult:
        cache.store_fetched(_make_table("t1"))
        return DiscoveryResult(tool_calls=[dict(_TOOL_CALL)])

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", run_empty_loop)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    report = turn.events[-1][1]
    assert report["terminal_state"] == "complete"
    assert report["specification_origin"] == "default"
    assert report["specification"] is not None


@pytest.mark.asyncio
async def test_refused_default_runs_are_diagnosed_in_the_debug_report(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The default specification's diagnostics in the debug report.
    # Situation: A top-N turn ends at a bound with two state cohort tables,
    #   each requesting four states with a value for one, so the first run
    #   of the default refuses over `t1` and its retry refuses over `t2`;
    #   DEBUG_REPORT is "on".
    # Expectation: debug_report carries one `step_refusal` diagnostic for
    #   each run, in run order and without a discovery round.
    monkeypatch.setenv("DEBUG_REPORT", "on")
    ranking = QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": "top_n_ranking",
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )

    async def classify(*args: object, **_: object) -> Admitted:
        return Admitted(ranking)

    def make_sparse_cohort(table_id: str, variable_dcid: str) -> CachedTable:
        entry = _make_state_cohort(table_id, variable_dcid, "01 02 03 04")
        return replace(
            entry, table=replace(entry.table, rows=entry.table.rows[:1])
        )

    monkeypatch.setattr(chat_pipeline, "classify_query", classify)
    _install_loop(
        monkeypatch,
        DiscoveryResult(truncated=True),
        make_sparse_cohort("t1", "Median_Income"),
        make_sparse_cohort("t2", "Percent_Diabetes"),
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    diagnostics = turn.events[-1][1]["diagnostics"]
    assert isinstance(diagnostics, list)
    assert [
        (
            diagnostic["kind"],
            diagnostic["round"],
            diagnostic["input_table_ids"],
        )
        for diagnostic in diagnostics
        if isinstance(diagnostic, dict)
    ] == [
        ("step_refusal", None, ["t1"]),
        ("step_refusal", None, ["t2"]),
    ]


@pytest.mark.asyncio
async def test_the_digest_that_answered_the_turn_is_in_the_debug_report(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The digest in the debug report.
    # Situation: The loop fetches one table and has a series specification
    #   accepted; DEBUG_REPORT is "on".
    # Expectation: debug_report carries the digest of that specification
    #   over that table, as `AnalysisDigest.to_dict` serializes it.
    monkeypatch.setenv("DEBUG_REPORT", "on")
    cache = TurnCache()
    cache.store_fetched(_make_table())
    digest = await execute_specification(_SERIES_SPECIFICATION, cache)
    assert isinstance(digest, AnalysisDigest)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    assert turn.events[-1][1]["digest"] == digest.to_dict()


@pytest.mark.asyncio
async def test_clarification_turn_emits_debug_report_as_final_frame(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Debug report emission on a clarification turn.
    # Situation: The classifier returns Clarification with DEBUG_REPORT="on".
    # Expectation: debug_report is emitted as the final frame after the
    #   complete terminal frame, with terminal_state == "complete",
    #   is_clarification == True, and terminal_reason is None.
    monkeypatch.setenv("DEBUG_REPORT", "on")

    async def clarify_classify(*args: object, **_: object) -> Clarification:
        return Clarification(_CLARIFICATION_QUESTION, _CLASSIFICATION)

    monkeypatch.setattr(chat_pipeline, "classify_query", clarify_classify)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    assert turn.events[-2][0] == "terminal"

    report = turn.events[-1][1]
    assert report["terminal_state"] == "complete"
    assert report["is_clarification"] is True
    assert report["terminal_reason"] is None


@pytest.mark.asyncio
async def test_refused_turn_emits_debug_report_after_terminal_refused(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Debug report emission on a refused turn.
    # Situation: The query is classified as adversarial with DEBUG_REPORT="on".
    # Expectation: debug_report is emitted after TerminalRefusedFrame with
    #   terminal_state == "refused" and matching terminal_reason.
    monkeypatch.setenv("DEBUG_REPORT", "on")

    async def refuse_classify(*args: object, **_: object) -> Admitted:
        raise TurnRefusedError(
            RefusedReason.ADVERSARIAL, "We cannot service that request."
        )

    monkeypatch.setattr(chat_pipeline, "classify_query", refuse_classify)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    assert turn.events[-2][0] == "terminal"

    report = turn.events[-1][1]
    assert report["terminal_state"] == "refused"
    assert report["terminal_reason"] == RefusedReason.ADVERSARIAL


@pytest.mark.asyncio
async def test_aborted_discovery_preserves_partial_tool_calls_and_thoughts(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Preservation of partial thoughts and tool calls when discovery
    #   aborts.
    # Situation: Discovery loop emits a thought, records a tool call, and
    #   then raises McpLoopError with DEBUG_REPORT="on".
    # Expectation: debug_report is emitted after TerminalErrorFrame with
    #   terminal_state == "error", reason == "mcp_timeout", and preserving
    #   the partial thought and tool call.
    monkeypatch.setenv("DEBUG_REPORT", "on")

    async def aborting_loop(
        transcript: Transcript,
        config: AgentConfig,
        tools: Sequence[mcp_client.McpTool],
        telemetry: TurnTelemetry,
        cache: TurnCache,
        *,
        thought_callback: ThoughtCallback,
        result: DiscoveryResult | None = None,
        **_: object,
    ) -> DiscoveryResult:
        thought_callback("Checking observations.", 1)
        if result is not None:
            result.tool_calls.append(dict(_TOOL_CALL))
        raise McpLoopError(
            ErrorType.MCP_TIMEOUT,
            "Discovery timed out",
            is_retryable=True,
            result=result,
        )

    monkeypatch.setattr(chat_pipeline, "execute_discovery_loop", aborting_loop)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    assert turn.events[-2][0] == "terminal"

    report = turn.events[-1][1]
    assert report["terminal_state"] == "error"
    assert report["terminal_reason"] == ErrorType.MCP_TIMEOUT

    thoughts = report["thoughts"]
    assert isinstance(thoughts, list)
    assert len(thoughts) == 1
    thought = thoughts[0]
    assert isinstance(thought, dict)
    assert thought["phase"] == "discovery"
    assert thought["text"] == "Checking observations."

    tool_calls = report["tool_calls"]
    assert isinstance(tool_calls, list)
    assert len(tool_calls) == 1
    call = tool_calls[0]
    assert isinstance(call, dict)
    assert call["name"] == "fetch_observations"


@pytest.mark.asyncio
async def test_aborted_synthesis_preserves_prompt_and_raw_output(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Preservation of synthesis prompt and raw output when synthesis
    #   returns no prose.
    # Situation: Synthesis stream yields a chart block fence only and no
    #   prose (SYNTHESIS_EMPTY) with DEBUG_REPORT="on".
    # Expectation: debug_report is emitted after TerminalErrorFrame with
    #   terminal_state == "error", reason == "synthesis_empty", and preserving
    #   synthesis_prompt and synthesis_raw_output.
    monkeypatch.setenv("DEBUG_REPORT", "on")
    rejected_chart = '```chart\n{"viz_type": "unknown"}\n```'

    async def stream_empty_prose() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk("text", rejected_chart)

    async def start_empty_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_empty_prose()

    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", start_empty_synthesis
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1][0] == "debug_report"
    assert turn.events[-2][0] == "terminal"

    report = turn.events[-1][1]
    assert report["terminal_state"] == "error"
    assert report["terminal_reason"] == ErrorType.SYNTHESIS_EMPTY

    prompt_data = report["synthesis_prompt"]
    assert isinstance(prompt_data, dict)
    assert isinstance(prompt_data["text"], str)
    assert _QUESTION in prompt_data["text"]

    raw_data = report["synthesis_raw_output"]
    assert isinstance(raw_data, dict)
    assert isinstance(raw_data["text"], str)
    assert rejected_chart in raw_data["text"]


@pytest.mark.asyncio
async def test_chat_disabled_emits_no_debug_report_even_when_debug_report_on(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Chat disabled exclusion rule for debug report emission.
    # Situation: ENABLE_CHAT is false while DEBUG_REPORT is "on".
    # Expectation: Only TerminalErrorFrame is emitted; no debug_report frame.
    monkeypatch.setenv("DEBUG_REPORT", "on")
    monkeypatch.setenv("ENABLE_CHAT", "false")

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert "debug_report" not in turn.list_event_names()
    assert turn.events == [
        (
            "terminal",
            {
                "state": TerminalState.ERROR,
                "idempotency_key": _IDEMPOTENCY_KEY,
                "error": DEFAULT_UNAVAILABLE_MESSAGE,
                "reason": ErrorType.CHAT_DISABLED,
                "is_retryable": False,
            },
        )
    ]


@pytest.mark.asyncio
async def test_canceled_turn_emits_no_debug_report_even_when_debug_report_on(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Turn cancellation exclusion rule for debug report emission.
    # Situation: Turn is canceled mid-stream during synthesis while
    #   DEBUG_REPORT is "on".
    # Expectation: asyncio.CancelledError is raised, and no debug_report frame
    #   is emitted.
    monkeypatch.setenv("DEBUG_REPORT", "on")
    synthesis_started = asyncio.Event()

    async def stream_chunks() -> AsyncGenerator[StreamChunk]:
        synthesis_started.set()
        await asyncio.Event().wait()
        yield StreamChunk("text", "")

    async def wait_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_chunks()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", wait_synthesis)
    task = asyncio.create_task(chat_pipeline.run_turn(_TRANSCRIPT, turn.emit))
    async with asyncio.timeout(1):
        await synthesis_started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert "debug_report" not in turn.list_event_names()


@pytest.mark.asyncio
async def test_canceled_turn_during_follow_ups_emits_no_debug_report(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: Turn cancellation during follow-ups exclusion rule.
    # Situation: Turn is canceled after terminal completion while
    #   generating follow-ups with DEBUG_REPORT="on".
    # Expectation: asyncio.CancelledError is raised, and no debug_report frame
    #   is emitted.
    monkeypatch.setenv("DEBUG_REPORT", "on")
    follow_ups_started = asyncio.Event()

    async def wait_follow_ups(
        query: str, topics: list[str], config: AgentConfig, usage: TokenUsage
    ) -> list[str]:
        follow_ups_started.set()
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(
        chat_pipeline, "generate_follow_up_questions", wait_follow_ups
    )
    task = asyncio.create_task(chat_pipeline.run_turn(_TRANSCRIPT, turn.emit))
    async with asyncio.timeout(1):
        await follow_ups_started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert "debug_report" not in turn.list_event_names()


_LINE_OF_T1 = LineChartSpecification(tables=("t1",), title="Population")


def test_a_chart_block_on_a_turn_without_data_gives_that_reason() -> None:
    # Test: The rejection of a chart block on a turn without data.
    # Situation: The discovery result does not have data, and a line block
    #   names `t1`, which is cached.
    # Expectation: The block is rejected with the reason that the turn does
    #   not have data, and the rejection holds the block's kind.
    table = _make_table("t1")
    cache = TurnCache()
    cache.store_fetched(table)
    discovery = chat_pipeline.DiscoveryPhaseResult(has_data=False)

    rejection = chat_pipeline._resolve_chart_block(
        _LINE_OF_T1, discovery, cache
    )

    assert rejection == ChartRejection(
        ChartRejectionReason.TURN_WITHOUT_DATA, "line"
    )


def test_a_chart_block_naming_an_unused_table_gives_that_reason() -> None:
    # Test: The rejection of a chart block that names a table outside the
    #   tables the answer used.
    # Situation: The cache holds `t1` and `t2`, the answer used `t2` alone,
    #   and a line block names `t1`.
    # Expectation: The block is rejected with the reason that the table is
    #   not in the answer, and the rejection holds the block's kind.
    unused = _make_table("t1")
    used = _make_table("t2")
    cache = TurnCache()
    cache.store_fetched(unused)
    cache.store_fetched(used)
    discovery = chat_pipeline.DiscoveryPhaseResult(
        has_data=True, tables=(used,)
    )

    rejection = chat_pipeline._resolve_chart_block(
        _LINE_OF_T1, discovery, cache
    )

    assert rejection == ChartRejection(
        ChartRejectionReason.TABLE_NOT_IN_ANSWER, "line"
    )


def test_a_chart_block_naming_an_unfetched_table_gives_that_reason() -> None:
    # Test: The rejection of a chart block that names a table ID the turn
    #   never fetched.
    # Situation: The cache holds `t1` alone, the answer used it, and a line
    #   block names `t9`, which is not in the cache.
    # Expectation: The block is rejected with the reason that the table is
    #   unknown, not the reason for a cached table the answer did not use,
    #   and the rejection holds the block's kind.
    used = _make_table("t1")
    cache = TurnCache()
    cache.store_fetched(used)
    discovery = chat_pipeline.DiscoveryPhaseResult(
        has_data=True, tables=(used,)
    )
    block = LineChartSpecification(tables=("t9",), title="Population")

    rejection = chat_pipeline._resolve_chart_block(block, discovery, cache)

    assert rejection == ChartRejection(
        ChartRejectionReason.UNKNOWN_TABLE, "line"
    )


@pytest.mark.asyncio
async def test_a_default_chart_candidate_that_fails_is_not_recorded(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The rejections recorded when the default chart floor builds a
    #   chart that cannot be drawn.
    # Situation: The digest ranks a cohort of four states that holds one
    #   date, and the answer does not include a chart block. The floor
    #   first builds a line of the ranked states, which fails for lack of a
    #   second date, and then builds a ranking chart.
    # Expectation: The ranking chart is emitted, so the line candidate was
    #   rejected. The splitter does not record a rejection, and the turn's
    #   record does not record one either.
    table = _make_state_cohort("t1", "Median_Income", "01 02 03 04")
    specification = AnalysisSpecification.model_validate(
        {"steps": [{"step_id": "s1", "script": "rank_cohort", "table": "t1"}]}
    )
    ctx, _ = _make_synthesis_context(
        monkeypatch, turn, "Income varies by state."
    )
    ctx.cache.store_fetched(table)
    discovery = chat_pipeline.DiscoveryPhaseResult(
        digest=AnalysisDigest.from_results(
            (rank_cohort(table.table, step_id="s1"),)
        ),
        spec=specification,
        has_data=True,
        tables=(table,),
        sources=[_INSEE],
    )
    splitters: list[BlockSplitter] = []

    def make_splitter(**kwargs: Any) -> BlockSplitter:
        splitters.append(BlockSplitter(**kwargs))
        return splitters[-1]

    monkeypatch.setattr(chat_pipeline, "BlockSplitter", make_splitter)

    result = await chat_pipeline.run_synthesis_phase(ctx, discovery)

    assert [chart.viz_type for chart in result.charts] == ["ranking"]
    (splitter,) = splitters
    assert splitter.chart_rejections == ()
    assert ctx.record.chart_rejections == ()
    assert ctx.telemetry.charts_rejected == 0


def _get_tokens(record: JsonObject) -> JsonObject:
    """Returns the `tokens` object of a parsed `chat_turn` record."""
    tokens = record["tokens"]
    assert isinstance(tokens, dict)
    return tokens


@pytest.mark.asyncio
async def test_dropped_chart_blocks_are_recorded_in_the_order_they_were_dropped(
    turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chart_rejections` of a turn with accepted and dropped chart
    #   blocks.
    # Situation: The answer holds a map block that names `t9`, which the
    #   turn did not fetch, then a line block over `t1` for France, and then
    #   a bar block over `t1` that names a place the table does not hold.
    # Expectation: The server emits the line chart and drops the two other
    #   blocks. The record lists the two dropped blocks in the order of the
    #   answer, with the indexes 0 and 1, the kinds `map` and `bar`, and the
    #   reason codes `unknown_table` and `unknown_place`. `charts_rejected`
    #   is 2, and the one chart has the origin `model`.
    turn.answer = (
        "France is growing.\n\n"
        '```chart\n{"kind": "map", "tables": ["t9"], "title": "Ghost"}\n```\n\n'
        '```chart\n{"kind": "line", "tables": ["t1"], '
        '"places": ["country/FRA"], "title": "Population of France"}\n```\n\n'
        '```chart\n{"kind": "bar", "tables": ["t1"], '
        '"places": ["country/DEU"], "title": "Germany"}\n```\n'
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["chart_rejections"] == [
        {"index": 0, "kind": "map", "reason": "unknown_table"},
        {"index": 1, "kind": "bar", "reason": "unknown_place"},
    ]
    assert record["charts_rejected"] == 2
    assert record["charts"] == [{**_LOGGED_FRANCE_CHART, "origin": "model"}]


@pytest.mark.asyncio
async def test_a_chart_block_that_was_not_parsed_is_recorded_without_a_kind(
    turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `kind` of a chart block that the server drops before it
    #   parses the block.
    # Situation: The answer holds a chart block whose body is not valid
    #   JSON, and it ends inside a second chart block that the model did not
    #   close.
    # Expectation: The record lists both blocks with `kind` `null`. The
    #   first has the reason `invalid_specification`, and the second has the
    #   reason `unclosed_block`.
    turn.answer = (
        "France is growing.\n\n"
        '```chart\n{"kind": "line", "tables": ["t1"\n```\n\n'
        '```chart\n{"kind": "line", "tables": ["t1"], "title": "Population"}'
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["chart_rejections"] == [
        {"index": 0, "kind": None, "reason": "invalid_specification"},
        {"index": 1, "kind": None, "reason": "unclosed_block"},
    ]
    assert record["charts_rejected"] == 2


@pytest.mark.asyncio
async def test_a_turn_that_fails_in_synthesis_records_the_blocks_dropped_before(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The `chart_rejections` of a turn whose synthesis stream breaks.
    # Situation: The synthesis stream yields a paragraph and a line block
    #   that names `t9`, which the turn did not fetch, and then raises
    #   `GeminiStreamError`.
    # Expectation: The turn ends as an error with the reason
    #   `synthesis_stream_error`. Its record still lists the block that the
    #   server dropped before the failure, and `charts_rejected` is 1.
    async def stream_broken() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk(
            "text",
            "France is growing.\n\n"
            '```chart\n{"kind": "line", "tables": ["t9"], "title": "Ghost"}'
            "\n```\n\n",
        )
        raise GeminiStreamError("HTTP 503", is_retryable=True)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_broken()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "error"
    assert record["outcome_reason"] == "synthesis_stream_error"
    assert record["chart_rejections"] == [
        {"index": 0, "kind": "line", "reason": "unknown_table"}
    ]
    assert record["charts_rejected"] == 1


@pytest.mark.asyncio
async def test_a_turn_aborting_mid_chart_fence_omits_the_open_fence(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `chart_rejections` when synthesis aborts inside an open chart
    #   fence.
    # Situation: The synthesis stream yields one closed block that names `t9`,
    #   which the turn did not fetch, then opens a second `chart` fence with a
    #   partial JSON body and raises `GeminiStreamError` before closing it.
    # Expectation: The turn ends as an error with the reason
    #   `synthesis_stream_error`. The record lists only the block that closed
    #   before the failure and does not add an `unclosed_block` rejection for
    #   the cut-off fence, so `charts_rejected` stays 1.
    async def stream_broken_mid_fence() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk(
            "text",
            "France is growing.\n\n"
            '```chart\n{"kind": "line", "tables": ["t9"], "title": "Ghost"}'
            "\n```\n\n"
            '```chart\n{"kind": "bar", "tables": ["t1"]',
        )
        raise GeminiStreamError("HTTP 503", is_retryable=True)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_broken_mid_fence()

    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "error"
    assert record["outcome_reason"] == "synthesis_stream_error"
    assert record["chart_rejections"] == [
        {"index": 0, "kind": "line", "reason": "unknown_table"}
    ]
    assert record["charts_rejected"] == 1


@pytest.mark.asyncio
async def test_more_than_ten_dropped_chart_blocks_are_capped_in_the_record(
    turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The cap on `chart_rejections` of a turn.
    # Situation: The answer holds twelve map blocks that name `t9`, which
    #   the turn did not fetch.
    # Expectation: The record lists the first ten dropped blocks, with the
    #   indexes 0 to 9, and `charts_rejected` is 12.
    block = '```chart\n{"kind": "map", "tables": ["t9"], "title": "Ghost"}\n```'
    turn.answer = "France is growing.\n\n" + "\n\n".join([block] * 12)

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["chart_rejections"] == [
        {"index": index, "kind": "map", "reason": "unknown_table"}
        for index in range(10)
    ]
    assert record["charts_rejected"] == 12


@pytest.mark.asyncio
async def test_run_synthesis_phase_records_the_dropped_blocks_on_abort(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn
) -> None:
    # Test: The dropped chart blocks on the turn's record when the synthesis
    #   phase aborts.
    # Situation: The synthesis stream yields a paragraph and a line block
    #   that names `t9`, which the turn did not fetch, and then raises
    #   `GeminiStreamError`.
    # Expectation: The phase aborts with `SYNTHESIS_STREAM_ERROR`, and the
    #   turn's record holds the rejection of the block, with the reason
    #   `UNKNOWN_TABLE` and the kind `line`.
    async def stream_broken() -> AsyncGenerator[StreamChunk]:
        yield StreamChunk(
            "text",
            "France is growing.\n\n"
            '```chart\n{"kind": "line", "tables": ["t9"], "title": "Ghost"}'
            "\n```\n\n",
        )
        raise GeminiStreamError("HTTP 503", is_retryable=True)

    async def start_synthesis(**_: object) -> AsyncGenerator[StreamChunk]:
        return stream_broken()

    ctx, _ = _make_synthesis_context(monkeypatch, turn, "")
    monkeypatch.setattr(chat_pipeline, "async_gemini_stream", start_synthesis)
    discovery = _make_series_discovery(ctx)

    with pytest.raises(chat_pipeline.TurnAbortedError) as exc_info:
        await chat_pipeline.run_synthesis_phase(ctx, discovery)

    assert exc_info.value.error_type == ErrorType.SYNTHESIS_STREAM_ERROR
    assert ctx.record.chart_rejections == (
        ChartRejection(ChartRejectionReason.UNKNOWN_TABLE, "line"),
    )
    assert ctx.telemetry.charts_rejected == 1


@pytest.mark.asyncio
async def test_a_turn_that_sends_three_follow_ups_records_their_number(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `follow_ups_emitted` of a turn that emits follow-up questions.
    # Situation: Follow-up generation returns three questions, and
    #   `run_followups` emits them in a `FollowUpsFrame`.
    # Expectation: The record has `follow_ups_emitted` 3 and
    #   `follow_ups_canceled` false, and the line does not hold the text of
    #   a question.
    questions = [
        "And what about Spain?",
        "How did Germany change?",
        "Which country grew fastest?",
    ]

    async def generate_three(*args: object) -> list[str]:
        return list(questions)

    monkeypatch.setattr(
        chat_pipeline, "generate_follow_up_questions", generate_three
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert turn.events[-1] == ("follow_ups", {"follow_up_questions": questions})
    record = _get_chat_turn_record(structured_lines)
    assert record["follow_ups_emitted"] == 3
    assert record["follow_ups_canceled"] is False
    for question in questions:
        assert question not in structured_lines[0]


async def _hang_follow_up_request(**_: object) -> GeminiResponse:
    """Plays a follow-up model call that does not return."""
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


async def _fail_follow_up_request(**_: object) -> GeminiResponse:
    """Plays a follow-up model call that Gemini fails."""
    raise GeminiError("HTTP 503", is_retryable=True)


async def _answer_follow_up_request_without_text(
    **_: object,
) -> GeminiResponse:
    """Plays a follow-up model call that returns an empty reply."""
    return GeminiResponse(text="")


@pytest.mark.parametrize(
    "request_follow_ups",
    [
        pytest.param(_hang_follow_up_request, id="times_out"),
        pytest.param(_fail_follow_up_request, id="fails"),
        pytest.param(
            _answer_follow_up_request_without_text, id="returns_nothing"
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_follow_up_call_without_questions_is_not_a_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    request_follow_ups: Callable[..., Any],
) -> None:
    # Test: The follow-up keys of a turn whose follow-up call does not
    #   produce questions.
    # Situation: The turn runs the real follow-up generation with a
    #   `follow_up` prompt. Its model call does not return within the
    #   follow-up timeout, which is shortened to 10 ms, or Gemini fails it,
    #   or it returns an empty reply.
    # Expectation: The turn completes without a `follow_ups` event. The
    #   record has `follow_ups_emitted` 0 and `follow_ups_canceled` false,
    #   because the client did not disconnect.
    _use_config(
        monkeypatch,
        AgentConfig(
            prompts=Prompts(
                discovery="Gather data.",
                synthesis="Write prose.",
                follow_up="Suggest questions.",
            )
        ),
    )
    monkeypatch.setattr(follow_up_module, "FOLLOW_UP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        follow_up_module, "async_gemini_request", request_follow_ups
    )
    monkeypatch.setattr(
        chat_pipeline,
        "generate_follow_up_questions",
        follow_up_module.generate_follow_up_questions,
    )

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    assert "follow_ups" not in turn.list_event_names()
    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "complete"
    assert record["follow_ups_emitted"] == 0
    assert record["follow_ups_canceled"] is False


@pytest.mark.asyncio
async def test_questions_are_not_recorded_when_emit_raises(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `follow_ups_emitted` when the `emit` callback raises on
    #   `FollowUpsFrame`.
    # Situation: Follow-up generation returns one question, and the callback
    #   passed to `run_turn` raises before accepting the `follow_ups` frame.
    # Expectation: `run_followups` catches the failure so the turn stays
    #   complete, and the record has `follow_ups_emitted` 0 and
    #   `follow_ups_canceled` false.
    def emit_until_the_follow_ups(frame: SseFrame) -> None:
        if frame.event == "follow_ups":
            raise RuntimeError("The stream is closed")
        turn.emit(frame)

    await chat_pipeline.run_turn(_TRANSCRIPT, emit_until_the_follow_ups)

    assert "follow_ups" not in turn.list_event_names()
    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "complete"
    assert record["follow_ups_emitted"] == 0
    assert record["follow_ups_canceled"] is False


def _make_sdk_text_chunk(text: str) -> types.GenerateContentResponse:
    """Returns one SDK stream chunk of `text` that does not report tokens."""
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(parts=[types.Part(text=text)])
            )
        ]
    )


def _use_gemini_client_for_synthesis(
    monkeypatch: pytest.MonkeyPatch,
    chunks: AsyncIterator[types.GenerateContentResponse],
) -> None:
    """Makes synthesis read `chunks` through the real Gemini client.

    The `turn` fixture replaces `async_gemini_stream`. This helper puts the
    real function back and replaces the SDK below it, so that the client's
    own accounting of a stream that is cut off runs in the turn.
    """

    async def generate_content_stream(
        **_: object,
    ) -> AsyncIterator[types.GenerateContentResponse]:
        return chunks

    sdk = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content_stream=generate_content_stream
            )
        )
    )

    async def prepare_call(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(client=sdk, contents=[], config=None)

    monkeypatch.setattr(gemini_client, "_prepare_call", prepare_call)
    monkeypatch.setattr(
        chat_pipeline, "async_gemini_stream", gemini_client.async_gemini_stream
    )


@pytest.mark.asyncio
async def test_a_turn_canceled_in_synthesis_records_the_stream_as_interrupted(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: `tokens.interrupted_stream_calls` of a turn that the client
    #   cancels in the middle of synthesis.
    # Situation: Synthesis runs through the real Gemini client. Its stream
    #   yields one paragraph and then does not yield again. The chunk
    #   carries a usage object that holds the traffic type and does not hold
    #   any of the four token counts, as on Vertex AI. The test cancels the
    #   turn while it waits for the next chunk.
    # Expectation: The turn ends as `canceled`. The Gemini client counts the
    #   stream when the turn closes it, which is before the agent loop
    #   writes the record, so the one record has
    #   `tokens.interrupted_stream_calls` 1. The record does not list a
    #   synthesis call, and `follow_ups_canceled` is false.
    is_waiting = asyncio.Event()

    async def stream_then_wait() -> AsyncIterator[
        types.GenerateContentResponse
    ]:
        chunk = _make_sdk_text_chunk("First paragraph.\n\n")
        chunk.usage_metadata = types.GenerateContentResponseUsageMetadata(
            traffic_type=types.TrafficType.ON_DEMAND
        )
        yield chunk
        is_waiting.set()
        await asyncio.Event().wait()

    _use_gemini_client_for_synthesis(monkeypatch, stream_then_wait())
    task = asyncio.create_task(chat_pipeline.run_turn(_TRANSCRIPT, turn.emit))
    async with asyncio.timeout(1):
        await is_waiting.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "canceled"
    assert _get_tokens(record) == {
        "prompt_token_count": 0,
        "cached_content_token_count": 0,
        "candidates_token_count": 0,
        "thoughts_token_count": 0,
        "tool_use_prompt_token_count": 0,
        "total_token_count": 0,
        "call_count": 0,
        "interrupted_stream_calls": 1,
    }
    assert record["token_calls"] == []
    assert record["follow_ups_canceled"] is False


@pytest.mark.parametrize(
    "first_text",
    [
        pytest.param(None, id="before_the_first_chunk"),
        pytest.param("First paragraph.\n\n", id="after_the_first_chunk"),
    ],
)
@pytest.mark.asyncio
async def test_a_stalled_synthesis_stream_is_recorded_as_interrupted(
    monkeypatch: pytest.MonkeyPatch,
    turn: _Turn,
    structured_lines: list[str],
    first_text: str | None,
) -> None:
    # Test: `tokens.interrupted_stream_calls` of a turn whose synthesis
    #   stream stalls.
    # Situation: Synthesis runs through the real Gemini client, and the
    #   stream timeout is shortened to 10 ms. The stream does not yield its
    #   first chunk, or it yields one paragraph without token counts and
    #   then does not yield again.
    # Expectation: The turn ends as an error with the reason
    #   `synthesis_stream_error`, and its record has
    #   `tokens.interrupted_stream_calls` 1 and does not list a synthesis
    #   call.
    async def stream_then_stall() -> AsyncIterator[
        types.GenerateContentResponse
    ]:
        if first_text is not None:
            yield _make_sdk_text_chunk(first_text)
        await asyncio.Event().wait()

    monkeypatch.setattr(chat_pipeline, "SYNTHESIS_CHUNK_TIMEOUT_SECONDS", 0.01)
    _use_gemini_client_for_synthesis(monkeypatch, stream_then_stall())

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "error"
    assert record["outcome_reason"] == "synthesis_stream_error"
    assert _get_tokens(record)["interrupted_stream_calls"] == 1
    assert record["token_calls"] == []


@pytest.mark.asyncio
async def test_a_synthesis_stream_that_ends_is_listed_and_not_interrupted(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, structured_lines: list[str]
) -> None:
    # Test: The token keys of a turn whose synthesis stream runs to its end.
    # Situation: Synthesis runs through the real Gemini client. Its stream
    #   yields the answer in one chunk that reports token counts, and then
    #   ends.
    # Expectation: The record lists one token call with the role
    #   `synthesis`, and `tokens.interrupted_stream_calls` is 0.
    async def stream_answer() -> AsyncIterator[types.GenerateContentResponse]:
        chunk = _make_sdk_text_chunk(_ANSWER)
        chunk.usage_metadata = types.GenerateContentResponseUsageMetadata(
            prompt_token_count=11,
            candidates_token_count=7,
            thoughts_token_count=5,
            total_token_count=23,
        )
        yield chunk

    _use_gemini_client_for_synthesis(monkeypatch, stream_answer())

    await chat_pipeline.run_turn(_TRANSCRIPT, turn.emit)

    record = _get_chat_turn_record(structured_lines)
    assert record["terminal_state"] == "complete"
    assert _get_tokens(record) == {
        "prompt_token_count": 11,
        "cached_content_token_count": 0,
        "candidates_token_count": 7,
        "thoughts_token_count": 5,
        "tool_use_prompt_token_count": 0,
        "total_token_count": 23,
        "call_count": 1,
        "interrupted_stream_calls": 0,
    }
    token_calls = record["token_calls"]
    assert isinstance(token_calls, list)
    assert [call["role"] for call in token_calls if isinstance(call, dict)] == [
        "synthesis"
    ]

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
"""Tests for the chat streaming route in `chat`.

Verifies that:
1. `/chat/stream` sends each event the turn emits as a typed SSE frame with
   an `id:` counting up from 1, byte for byte, with the streaming headers.
2. The request's message, signed turns, conversation ID, and idempotency
   key reach the turn as a verified transcript; omitted turns reach it as an
   empty window with a server-minted conversation ID, and an omitted key as
   a server-generated one.
3. Invalid request bodies are rejected with 422, transcripts that fail
   their schema, caps, or verification with 400, and bodies over
   `MAX_REQUEST_BYTES` with 413, before the turn runs. When the server
   rejects a transcript, it writes one `transcript_rejected` record. The
   record holds the reason code and does not hold any value from the
   request.
4. A heartbeat frame is sent while the turn is idle.
5. A client disconnect cancels the turn before the response ends, under ASGI
   spec 2.3 and 2.4, without relying on the garbage collector.
6. The optional `debug` flag is validated and forwarded to `run_turn`, and the
   optional `debug_tables` flag is forwarded with a `False` default.
7. `DebugReportFrame` payloads are sent as compact pre-encoded SSE bytes
   matching `ServerSentEvent.encode()`, encoding stops between chunks when the
   stream is canceled, and a frame that cannot be serialized is omitted.
"""

import asyncio
import gc
import json
import logging
import re
import threading
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sse_starlette import ServerSentEvent
from starlette.types import Message

from narratives_agent.analytics.provenance import Provenance
from narratives_agent.analytics.tables import ObservationRow, ObservationTable
from narratives_agent.config_model import AgentConfig
from narratives_agent.gemini.schemas import QueryClassification
from narratives_agent.server.routes import chat
from narratives_agent.telemetry import TurnTelemetry
from narratives_agent.workflows import (
    chat_pipeline,
)
from narratives_agent.workflows import (
    transcript as transcript_module,
)
from narratives_agent.workflows.blocks import TextBlock
from narratives_agent.workflows.chat_pipeline import (
    DiscoveryPhaseResult,
    Emit,
    SynthesisPhaseResult,
)
from narratives_agent.workflows.classify import Admitted
from narratives_agent.workflows.debug_report import (
    build_debug_report,
    iter_debug_report_json,
)
from narratives_agent.workflows.messages import DISCOVERY_STATUS
from narratives_agent.workflows.sse_frames import (
    BlockContentFrame,
    DebugReportFrame,
    SseFrame,
    StatusFrame,
    TerminalCompleteFrame,
    ThoughtFrame,
)
from narratives_agent.workflows.transcript import (
    MAX_IDEMPOTENCY_KEY_CHARS,
    MAX_QUERY_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_VERBATIM_TURNS,
    ConversationStateSlots,
    Transcript,
    finalize_turn,
)
from narratives_agent.workflows.turn_cache import CachedTable
from narratives_agent.workflows.turn_record import TurnRecord

_IDEMPOTENCY_KEY = "test-idempotency-key"
_CONVERSATION_ID = "0123456789abcdef0123456789abcdef"
# `_CLEANUP_STEPS` sets the number of event-loop iterations a canceled stub
# turn spends in cleanup. Using more than one iteration verifies that a second
# cancellation does not interrupt cleanup mid-way.
_CLEANUP_STEPS = 3
_STATUS = StatusFrame(phase="discovery", message=DISCOVERY_STATUS)
_UNSIGNED_COMPLETE = TerminalCompleteFrame(
    idempotency_key=_IDEMPOTENCY_KEY, window=None
)
_FRAMES: list[SseFrame] = [
    _STATUS,
    BlockContentFrame(block=TextBlock(index=0, markdown="About 68 million.")),
    _UNSIGNED_COMPLETE,
]


class _Turn:
    """Stubs `run_turn` by recording its inputs and emitting fixed frames."""

    def __init__(self) -> None:
        self.calls: list[Transcript] = []
        self.request_debugs: list[bool] = []
        self.request_debug_tables: list[bool] = []

    async def __call__(
        self,
        transcript: Transcript,
        emit: Emit,
        *,
        request_debug: bool = False,
        request_debug_tables: bool = False,
    ) -> None:
        self.calls.append(transcript)
        self.request_debugs.append(request_debug)
        self.request_debug_tables.append(request_debug_tables)
        for frame in _FRAMES:
            emit(frame)


@pytest.fixture(autouse=True)
def signing_secret(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Signs transcripts with a fixed secret resolved afresh per test."""
    monkeypatch.setenv(
        "TRANSCRIPT_HMAC_SECRET", "route-test-secret-0123456789abcdef"
    )
    transcript_module.reset_signing_key()
    yield
    transcript_module.reset_signing_key()


def _signed_turn() -> dict[str, Any]:
    """Returns the wire form of one turn signed under `_CONVERSATION_ID`."""
    window = asyncio.run(
        finalize_turn(
            Transcript(
                turns=[],
                compacted_summary=None,
                conversation_id=_CONVERSATION_ID,
                current_query="What is the population of France?",
                current_idempotency_key="key-0",
            ),
            "About 68 million.",
            ConversationStateSlots(),
            AgentConfig(),
        )
    )
    assert window is not None
    return window.turn.model_dump(mode="json")


@pytest.fixture
def turn(monkeypatch: pytest.MonkeyPatch) -> _Turn:
    """Replaces the chat pipeline with a stub."""
    stub = _Turn()
    monkeypatch.setattr(chat, "run_turn", stub)
    return stub


@pytest.fixture
def client() -> TestClient:
    """Returns a test client for an app that serves only `chat.router`."""
    app = FastAPI()
    app.include_router(chat.router, prefix="/agent")
    return TestClient(app)


@pytest.mark.usefixtures("turn")
def test_stream_sends_each_event_as_a_typed_frame_byte_for_byte(
    client: TestClient,
) -> None:
    # Test: Wire format of `POST /agent/chat/stream`.
    # Situation: The turn is stubbed to emit three fixed frames, and a
    #   client posts a message.
    # Expectation: The body is one frame per event, in order, byte for byte,
    #   each with an `id:` counting up from 1, its `event:` name, and its
    #   JSON `data:`; it is sent as `text/event-stream` with
    #   `Cache-Control: no-store` and `X-Accel-Buffering: no`.
    response = client.post(
        "/agent/chat/stream",
        json={"message": "What is the population of France?"},
    )

    assert response.status_code == 200
    assert response.content == (
        b"id: 1\r\nevent: status\r\n"
        b'data: {"phase": "discovery", "message": "Querying data tools..."}'
        b"\r\n\r\n"
        b"id: 2\r\nevent: content\r\n"
        b'data: {"block": {"index": 0, "type": "text", '
        b'"markdown": "About 68 million."}}\r\n\r\n'
        b"id: 3\r\nevent: terminal\r\n"
        b'data: {"state": "complete", '
        b'"idempotency_key": "test-idempotency-key"}\r\n\r\n'
    )
    assert (
        response.headers["content-type"] == "text/event-stream; charset=utf-8"
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"


def test_request_fields_reach_the_turn(
    turn: _Turn,
    client: TestClient,
) -> None:
    # Test: Mapping of the request body onto the turn's inputs.
    # Situation: A follow-up request carries a message, one signed turn,
    #   its conversation ID, and an idempotency key.
    # Expectation: The turn receives a verified transcript holding all
    #   four unchanged.
    signed = _signed_turn()
    response = client.post(
        "/agent/chat/stream",
        json={
            "message": "And Spain?",
            "turns": [signed],
            "compacted_summary": None,
            "conversation_id": _CONVERSATION_ID,
            "idempotency_key": _IDEMPOTENCY_KEY,
        },
    )

    assert response.status_code == 200
    (received,) = turn.calls
    assert received.current_query == "And Spain?"
    assert received.current_idempotency_key == _IDEMPOTENCY_KEY
    assert [t.model_dump(mode="json") for t in received.turns] == [signed]
    assert received.compacted_summary is None
    assert received.conversation_id == _CONVERSATION_ID


def test_omitted_optional_fields_reach_the_turn_defaulted(
    turn: _Turn,
    client: TestClient,
) -> None:
    # Test: Defaults for a request body with only a message.
    # Situation: A client posts only a message, then a message with the
    #   `history` field that earlier clients sent.
    # Expectation: The turn receives an empty window, a server-generated
    #   idempotency key, and a server-minted conversation ID of 32 lowercase
    #   hexadecimal characters; the key and the ID each differ between the
    #   two requests; the obsolete field is ignored.
    client.post("/agent/chat/stream", json={"message": "Hello"})
    response = client.post(
        "/agent/chat/stream",
        json={"message": "Hello", "history": [{"role": "user"}]},
    )

    assert response.status_code == 200
    first, second = turn.calls
    assert first.turns == []
    assert first.compacted_summary is None
    assert second.turns == []
    assert first.current_idempotency_key
    assert first.current_idempotency_key != second.current_idempotency_key
    assert re.fullmatch(r"[0-9a-f]{32}", first.conversation_id)
    assert re.fullmatch(r"[0-9a-f]{32}", second.conversation_id)
    assert first.conversation_id != second.conversation_id


@pytest.mark.parametrize(
    "request_kwargs",
    [
        pytest.param({"json": {"turns": []}}, id="missing-message"),
        pytest.param({"json": {"message": ""}}, id="empty-message"),
        pytest.param(
            {"json": {"message": "q" * (MAX_QUERY_CHARS + 1)}},
            id="overlong-message",
        ),
        pytest.param(
            {"json": {"message": "Hello", "turns": None}},
            id="null-turns",
        ),
        pytest.param(
            {"json": {"message": "Hello", "turns": "Hello"}},
            id="turns-not-a-list",
        ),
        pytest.param(
            {"json": {"message": "Hello", "idempotency_key": ""}},
            id="empty-idempotency-key",
        ),
        pytest.param(
            {
                "json": {
                    "message": "Hello",
                    "idempotency_key": "k" * (MAX_IDEMPOTENCY_KEY_CHARS + 1),
                }
            },
            id="overlong-idempotency-key",
        ),
        pytest.param(
            {
                "content": b"not json",
                "headers": {"Content-Type": "application/json"},
            },
            id="non-json-body",
        ),
    ],
)
def test_invalid_request_body_returns_422(
    request_kwargs: dict[str, Any],
    turn: _Turn,
    client: TestClient,
) -> None:
    # Test: Validation of the chat request body.
    # Situation: A client posts a body with no message, an empty or overlong
    #   message, null turns, turns that are not a list, an empty or overlong
    #   idempotency key, or bytes that are not JSON.
    # Expectation: The route answers 422, and the turn never runs.
    response = client.post("/agent/chat/stream", **request_kwargs)

    assert response.status_code == 422
    assert turn.calls == []


@pytest.mark.parametrize(
    "change",
    [
        "altered-answer",
        "altered-signature",
        "invented-summary",
        "orphan-summary",
        "incomplete-turn",
        "too-many-turns",
        "overlong-summary",
        "non-string-summary",
        "changed-conversation-id",
        "missing-conversation-id",
        "malformed-conversation-id",
        "non-string-conversation-id",
        "orphan-conversation-id",
    ],
)
def test_an_unverifiable_transcript_returns_400(
    change: str, turn: _Turn, client: TestClient
) -> None:
    # Test: Transcript verification happens before the stream opens.
    # Situation: A request carries a signed turn whose answer or signature was
    #   altered, a window from turn 0 with an invented summary, a summary
    #   without turns, a window outside its schema or caps (an incomplete
    #   turn, more than MAX_VERBATIM_TURNS turns, an overlong summary, or a
    #   non-string summary), a signed turn with another conversation ID, with
    #   no conversation ID, or with one that is malformed or not a string, or
    #   a conversation ID without turns. Each window is otherwise valid.
    # Expectation: The route answers 400 with a JSON body whose reason is
    #   `transcript_invalid`, and the turn never runs.
    signed = _signed_turn()
    window = {"turns": [signed], "conversation_id": _CONVERSATION_ID}
    bodies: dict[str, dict[str, Any]] = {
        "altered-answer": {
            **window,
            "turns": [{**signed, "model_response": "Altered."}],
        },
        "altered-signature": {
            **window,
            "turns": [{**signed, "hmac": "f" * 64}],
        },
        "invented-summary": {**window, "compacted_summary": "Invented summary"},
        "orphan-summary": {"compacted_summary": "Orphan summary"},
        "incomplete-turn": {
            **window,
            "turns": [{"turn_index": 0, "user_query": "Hi"}],
        },
        "too-many-turns": {
            **window,
            "turns": [signed] * (MAX_VERBATIM_TURNS + 1),
        },
        "overlong-summary": {
            **window,
            "compacted_summary": "s" * (MAX_SUMMARY_CHARS + 1),
        },
        "non-string-summary": {**window, "compacted_summary": 123},
        "changed-conversation-id": {**window, "conversation_id": "f" * 32},
        "missing-conversation-id": {"turns": [signed]},
        "malformed-conversation-id": {**window, "conversation_id": "not-an-id"},
        "non-string-conversation-id": {**window, "conversation_id": 123},
        "orphan-conversation-id": {"conversation_id": _CONVERSATION_ID},
    }
    body = bodies[change]

    response = client.post(
        "/agent/chat/stream", json={"message": "Hello", **body}
    )

    assert response.status_code == 400
    assert response.headers["content-type"] == "application/json"
    assert response.json()["detail"]["reason"] == "transcript_invalid"
    assert turn.calls == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("forged-turn", "signature_mismatch"),
        ("malformed-window", "invalid_window"),
    ],
)
def test_a_rejected_transcript_writes_one_record_and_keeps_its_response(
    change: str,
    reason: str,
    turn: _Turn,
    client: TestClient,
    structured_lines: list[str],
) -> None:
    # Test: The `transcript_rejected` record and the HTTP response of a
    #   rejected request.
    # Situation: The message and the idempotency key of a request are
    #   marker strings. The request carries a signed turn in which markers
    #   replace the query and the answer, or a window outside its schema
    #   whose turn, summary, and conversation ID are markers.
    # Expectation: The route returns HTTP 400 with the same JSON body as for
    #   any transcript that cannot be verified, and the turn never runs.
    #   The server writes exactly one line, with exactly the five keys of
    #   the record and the reason's code. The raw line does not contain any
    #   marker or the conversation ID.
    marker = "zzmarker_"
    signed = _signed_turn()
    bodies: dict[str, dict[str, Any]] = {
        "forged-turn": {
            "turns": [
                {
                    **signed,
                    "user_query": f"{marker}query",
                    "model_response": f"{marker}answer",
                }
            ],
            "conversation_id": _CONVERSATION_ID,
        },
        "malformed-window": {
            "turns": [{"turn_index": 0, "user_query": f"{marker}query"}],
            "compacted_summary": f"{marker}summary",
            "conversation_id": f"{marker}conversation_id",
        },
    }

    response = client.post(
        "/agent/chat/stream",
        json={
            "message": f"{marker}message",
            "idempotency_key": f"{marker}key",
            **bodies[change],
        },
    )

    assert response.status_code == 400
    assert response.json() == {
        "detail": {
            "reason": "transcript_invalid",
            "message": "The conversation history could not be verified.",
        }
    }
    assert turn.calls == []
    (line,) = structured_lines
    assert line == (
        '{"severity":"WARNING","message":"transcript rejected",'
        '"event":"transcript_rejected","schema_version":1,'
        f'"reason":"{reason}"}}'
    )
    assert marker not in line
    assert _CONVERSATION_ID not in line


def test_an_oversized_body_returns_413(
    monkeypatch: pytest.MonkeyPatch, turn: _Turn, client: TestClient
) -> None:
    # Test: Request bodies exceeding `MAX_REQUEST_BYTES` are rejected with 413.
    # Situation: The cap is lowered to 1 KiB, and a client posts a body over
    #   it, first with a Content-Length header, then chunked without one.
    # Expectation: Both requests are answered 413 with reason
    #   `request_too_large`, and the turn never runs.
    monkeypatch.setattr(chat, "MAX_REQUEST_BYTES", 1024)
    body = json.dumps({"message": "Hello", "padding": "x" * 2048}).encode()

    def chunks() -> Iterator[bytes]:
        yield body[:512]
        yield body[512:]

    sized = client.post(
        "/agent/chat/stream",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    chunked = client.post(
        "/agent/chat/stream",
        content=chunks(),
        headers={"Content-Type": "application/json"},
    )

    for response in (sized, chunked):
        assert response.status_code == 413
        assert response.json()["detail"]["reason"] == "request_too_large"
    assert turn.calls == []


@pytest.mark.parametrize("disconnect", ["message", "send-error"])
def test_client_disconnect_cancels_the_turn_before_the_response_ends(
    disconnect: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Cancellation of the turn when the browser disconnects mid-stream.
    # Situation: The turn emits one event, then awaits an event that never
    #   fires, and records whether it was canceled. The app is driven over
    #   ASGI. The disconnect surfaces either as `receive` answering
    #   `http.disconnect` once the event has been sent, or as `send` raising
    #   `OSError` on that event, as a server does once the socket is gone.
    #   The garbage collector is disabled, so collection cannot close the
    #   generator. The turn's cancellation handler yields to the event loop
    #   across multiple steps, as closing a model stream does, before it
    #   finishes.
    # Expectation: The turn has been canceled, and its cleanup has run to
    #   completion, by the time the application returns.
    canceled = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def blocked_turn(
        transcript: Transcript,
        emit: Emit,
        *,
        request_debug: bool = False,
        request_debug_tables: bool = False,
    ) -> None:
        emit(ThoughtFrame(thought="...", phase="discovery"))
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.set()
            for _ in range(_CLEANUP_STEPS):
                await asyncio.sleep(0)
            cleaned_up.set()
            raise

    monkeypatch.setattr(chat, "run_turn", blocked_turn)
    app = FastAPI()
    app.include_router(chat.router, prefix="/agent")
    body = json.dumps({"message": "Hello"}).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/agent/chat/stream",
        "raw_path": b"/agent/chat/stream",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 5001),
        "state": {},
    }

    async def drive() -> None:
        event_sent = asyncio.Event()
        request_delivered = False

        async def receive() -> Message:
            nonlocal request_delivered
            if not request_delivered:
                request_delivered = True
                return {"type": "http.request", "body": body}
            await event_sent.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            # Waiting for an event guarantees the turn task has started.
            if message["type"] == "http.response.body" and (
                b"thought" in message.get("body", b"")
            ):
                if disconnect == "send-error":
                    raise OSError("connection reset")
                event_sent.set()

        try:
            await app(scope, receive, send)
        except OSError:
            # The send error leaves the application, and the server
            # discards it.
            assert disconnect == "send-error"
        # Record the state before the event loop runs again, so loop
        # shutdown cannot cancel the turn first.
        canceled_on_return.append((canceled.is_set(), cleaned_up.is_set()))

    canceled_on_return: list[tuple[bool, bool]] = []
    gc.disable()
    try:
        asyncio.run(drive())
    finally:
        gc.enable()
    assert canceled_on_return == [(True, True)]


def test_heartbeat_frames_are_sent_while_the_turn_is_idle(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    # Test: Keepalive frames during a slow upstream wait.
    # Situation: The heartbeat interval is shortened to 1 ms, and the turn
    #   waits between its two events until a heartbeat has been built.
    # Expectation: The body carries an `event: heartbeat` frame with an
    #   empty JSON object and no `id:`, and the turn's two events keep the
    #   ids 1 and 2, so heartbeats do not advance the event sequence.
    heartbeat_built = asyncio.Event()

    def heartbeat() -> ServerSentEvent:
        heartbeat_built.set()
        return original_heartbeat()

    async def slow_turn(
        transcript: Transcript,
        emit: Emit,
        *,
        request_debug: bool = False,
        request_debug_tables: bool = False,
    ) -> None:
        emit(_STATUS)
        async with asyncio.timeout(1):
            await heartbeat_built.wait()
        emit(_UNSIGNED_COMPLETE)

    original_heartbeat = chat._heartbeat
    monkeypatch.setattr(chat, "_heartbeat", heartbeat)
    monkeypatch.setattr(chat, "run_turn", slow_turn)
    monkeypatch.setattr(chat, "HEARTBEAT_INTERVAL_SECONDS", 0.001)

    response = client.post("/agent/chat/stream", json={"message": "Hello"})

    frames = [f for f in response.content.split(b"\r\n\r\n") if f]
    assert b"event: heartbeat\r\ndata: {}" in frames
    assert [f.split(b"\r\n")[0] for f in frames if b"heartbeat" not in f] == [
        b"id: 1",
        b"id: 2",
    ]


def test_debug_flag_is_forwarded_to_run_turn_when_present(
    turn: _Turn, client: TestClient
) -> None:
    # Test: Forwarding of the debug flag to run_turn.
    # Situation: A chat request specifies "debug": True.
    # Expectation: run_turn receives request_debug=True, and signed turns
    #   are verified as normal.
    response = client.post(
        "/agent/chat/stream",
        json={"message": "Hello", "debug": True},
    )

    assert response.status_code == 200
    assert turn.request_debugs == [True]


def test_omitted_debug_flag_defaults_to_false_in_run_turn(
    turn: _Turn, client: TestClient
) -> None:
    # Test: Default value of the debug flag when omitted.
    # Situation: A chat request omits the "debug" field.
    # Expectation: run_turn receives request_debug=False.
    response = client.post("/agent/chat/stream", json={"message": "Hello"})

    assert response.status_code == 200
    assert turn.request_debugs == [False]


def test_invalid_debug_flag_returns_422_before_running_turn(
    turn: _Turn, client: TestClient
) -> None:
    # Test: Rejection of non-boolean debug flag values.
    # Situation: A chat request specifies "debug": "not-a-bool".
    # Expectation: FastAPI returns HTTP 422 Unprocessable Entity, and
    #   run_turn does not run.
    response = client.post(
        "/agent/chat/stream",
        json={"message": "Hello", "debug": "not-a-bool"},
    )

    assert response.status_code == 422
    assert turn.calls == []


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param({"debug_tables": True}, True, id="present"),
        pytest.param({"debug_tables": False}, False, id="false"),
        pytest.param({}, False, id="omitted"),
    ],
)
def test_debug_tables_flag_is_forwarded_to_run_turn(
    turn: _Turn, client: TestClient, fields: dict[str, bool], expected: bool
) -> None:
    # Test: Forwarding of the debug_tables flag to run_turn.
    # Situation: A chat request sets "debug_tables" to True or False, or omits
    #   the field.
    # Expectation: run_turn receives the matching boolean, defaulting to False
    #   when omitted.
    response = client.post(
        "/agent/chat/stream", json={"message": "Hello", **fields}
    )

    assert response.status_code == 200
    assert turn.request_debug_tables == [expected]


def _make_transcript() -> Transcript:
    """Returns a single-turn transcript for driving `_turn_events` directly."""
    return Transcript(
        turns=[],
        compacted_summary=None,
        conversation_id=_CONVERSATION_ID,
        current_query="What is the population of France?",
        current_idempotency_key=_IDEMPOTENCY_KEY,
    )


def _patch_pipeline_to_follow_ups(
    monkeypatch: pytest.MonkeyPatch,
    generate_follow_ups: Callable[..., Awaitable[list[str]]],
) -> None:
    """Stubs earlier phases of `run_turn` so `run_followups` runs directly."""
    monkeypatch.setattr(chat_pipeline, "load_config", AgentConfig)

    async def admit(*args: object, **kwargs: object) -> Admitted:
        return Admitted(
            classification=QueryClassification(
                serviceable=True, pattern="single_point"
            )
        )

    async def discover(*args: object, **kwargs: object) -> DiscoveryPhaseResult:
        return DiscoveryPhaseResult()

    async def synthesize(
        *args: object, **kwargs: object
    ) -> SynthesisPhaseResult:
        return SynthesisPhaseResult(
            "About 68 million.",
            (),
            rendered_prompt="prompt",
            raw_output="About 68 million.",
        )

    monkeypatch.setattr(chat_pipeline, "_run_classify_phase", admit)
    monkeypatch.setattr(chat_pipeline, "run_discovery_phase", discover)
    monkeypatch.setattr(chat_pipeline, "run_synthesis_phase", synthesize)
    monkeypatch.setattr(
        chat_pipeline, "generate_follow_up_questions", generate_follow_ups
    )


@pytest.mark.asyncio
async def test_closing_turn_events_during_follow_ups_logs_canceled(
    monkeypatch: pytest.MonkeyPatch, structured_lines: list[str]
) -> None:
    # Test: Closing `_turn_events` while follow-up generation is in flight.
    # Situation: `_turn_events` runs the real `run_turn` up to `run_followups`,
    #   where `generate_follow_up_questions` waits after setting an event. Once
    #   the stream yields the `terminal` event and enters `run_followups`, the
    #   caller closes `_turn_events`.
    # Expectation: Closing `_turn_events` cancels the producer task before any
    #   `follow_ups` frame is queued, and the `chat_turn` record logs
    #   `terminal_state` `"complete"`, `follow_ups_emitted` `0`, and
    #   `follow_ups_canceled` `True`.
    in_follow_ups = asyncio.Event()

    async def hang_follow_ups(*args: object) -> list[str]:
        in_follow_ups.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    _patch_pipeline_to_follow_ups(monkeypatch, hang_follow_ups)
    events = chat._turn_events(_make_transcript())
    seen_events: list[str] = []

    async for event in events:
        assert isinstance(event, ServerSentEvent)
        assert event.event is not None
        seen_events.append(event.event)
        if event.event == "terminal":
            break
    async with asyncio.timeout(5):
        await in_follow_ups.wait()
    await events.aclose()

    assert "follow_ups" not in seen_events
    (line,) = structured_lines
    record = json.loads(line)
    assert record["terminal_state"] == "complete"
    assert record["follow_ups_emitted"] == 0
    assert record["follow_ups_canceled"] is True


@pytest.mark.asyncio
async def test_closing_turn_events_after_follow_ups_are_queued_logs_emitted(
    monkeypatch: pytest.MonkeyPatch, structured_lines: list[str]
) -> None:
    # Test: Closing `_turn_events` after `run_followups` queued its frame and
    #   before `_turn_events` yielded it.
    # Situation: `generate_follow_up_questions` returns two questions once the
    #   caller has read the `terminal` event. After `run_turn` finishes and
    #   queues `FollowUpsFrame`, the caller closes `_turn_events` without
    #   reading the queued `follow_ups` event.
    # Expectation: The caller does not receive a `follow_ups` event, and the
    #   `chat_turn` record logs `follow_ups_emitted` `2` and
    #   `follow_ups_canceled` `False` because `follow_ups_emitted` counts
    #   questions emitted into the SSE queue by `run_followups`.
    terminal_read = asyncio.Event()
    turn_finished = asyncio.Event()
    real_run_turn = chat_pipeline.run_turn

    async def generate_two(*args: object) -> list[str]:
        await terminal_read.wait()
        return ["And Spain?", "How did Germany change?"]

    async def tracked_run_turn(
        transcript: Transcript,
        emit: Emit,
        *,
        request_debug: bool = False,
        request_debug_tables: bool = False,
    ) -> None:
        try:
            await real_run_turn(
                transcript,
                emit,
                request_debug=request_debug,
                request_debug_tables=request_debug_tables,
            )
        finally:
            turn_finished.set()

    _patch_pipeline_to_follow_ups(monkeypatch, generate_two)
    monkeypatch.setattr(chat, "run_turn", tracked_run_turn)
    events = chat._turn_events(_make_transcript())
    seen_events: list[str] = []

    async for event in events:
        assert isinstance(event, ServerSentEvent)
        assert event.event is not None
        seen_events.append(event.event)
        if event.event == "terminal":
            terminal_read.set()
            break
    async with asyncio.timeout(5):
        await turn_finished.wait()
    await events.aclose()

    assert "follow_ups" not in seen_events
    (line,) = structured_lines
    record = json.loads(line)
    assert record["terminal_state"] == "complete"
    assert record["follow_ups_emitted"] == 2
    assert record["follow_ups_canceled"] is False


def test_debug_report_frame_is_sent_as_compact_pre_encoded_sse_bytes(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    # Test: SSE framing of a `DebugReportFrame` that carries table rows.
    # Situation: A turn emits a `StatusFrame`, a `TerminalCompleteFrame`, and a
    #   `DebugReportFrame` whose table row has non-ASCII and CR/LF text.
    # Expectation: The stream ends with the bytes of
    #   `ServerSentEvent(data=compact_json, event="debug_report",
    #   id="3").encode()`.
    place_name = "S\u00e3o Paulo\r\nMetro"
    record = TurnRecord(telemetry=TurnTelemetry(turn_id="turn-rows"))
    record.cache.store_fetched(
        CachedTable(
            table_id="t1",
            table=ObservationTable(
                variable_dcid="Count_Person",
                variable_name="Population",
                unit=None,
                scaling_factor=None,
                provenance=Provenance(),
                rows=(ObservationRow("country/BRA", place_name, "2022", 1.0),),
                requested_places=("country/BRA",),
                place_names={"country/BRA": place_name},
            ),
        )
    )
    report = build_debug_report(record, include_table_rows=True)

    async def turn_with_debug_report(
        transcript: Transcript,
        emit: Emit,
        *,
        request_debug: bool = False,
        request_debug_tables: bool = False,
    ) -> None:
        emit(_STATUS)
        emit(_UNSIGNED_COMPLETE)
        emit(DebugReportFrame(report=report))

    monkeypatch.setattr(chat, "run_turn", turn_with_debug_report)

    response = client.post("/agent/chat/stream", json={"message": "Hello"})

    assert response.status_code == 200
    assert response.content.endswith(
        ServerSentEvent(
            data="".join(iter_debug_report_json(report)),
            event="debug_report",
            id="3",
        ).encode()
    )


@pytest.mark.parametrize(
    "bad_fields",
    [
        pytest.param({"duration_ms": float("nan")}, id="non-finite-float"),
        pytest.param(
            {"tool_calls": ({"arguments": object()},)}, id="non-json-value"
        ),
    ],
)
def test_debug_report_serialization_error_logs_and_finishes_stream_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    bad_fields: dict[str, Any],
) -> None:
    # Test: `DebugReportFrame` serialization failure does not break the stream.
    # Situation: A turn emits `_STATUS`, `_UNSIGNED_COMPLETE`, and a
    #   `DebugReportFrame` whose report holds a non-finite float or a value
    #   that JSON cannot represent.
    # Expectation: `_turn_events` logs the exception, omits the failed
    #   `debug_report` frame, and completes the HTTP 200 SSE stream cleanly
    #   with the earlier `status` and `terminal` frames intact.
    bad_report = replace(
        build_debug_report(
            TurnRecord(telemetry=TurnTelemetry(turn_id="turn-bad-debug"))
        ),
        **bad_fields,
    )

    async def turn_with_bad_debug_report(
        transcript: Transcript,
        emit: Emit,
        *,
        request_debug: bool = False,
        request_debug_tables: bool = False,
    ) -> None:
        emit(_STATUS)
        emit(_UNSIGNED_COMPLETE)
        emit(DebugReportFrame(report=bad_report))

    monkeypatch.setattr(chat, "run_turn", turn_with_bad_debug_report)

    with caplog.at_level(logging.ERROR, logger=chat.__name__):
        response = client.post(
            "/agent/chat/stream",
            json={"message": "Hello", "debug": True},
        )

    assert response.status_code == 200
    assert response.content == (
        ServerSentEvent(
            data=json.dumps(_STATUS.payload()), event="status", id="1"
        ).encode()
        + ServerSentEvent(
            data=json.dumps(_UNSIGNED_COMPLETE.payload()),
            event="terminal",
            id="2",
        ).encode()
    )
    assert any(
        "Failed to serialize debug_report frame" in record.getMessage()
        and "turn-bad-debug" in record.getMessage()
        and record.exc_info is not None
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_closing_turn_events_stops_debug_report_encoding_between_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Cooperative cancellation of `DebugReportFrame` worker encoding.
    # Situation: A turn emits a `DebugReportFrame`, and the chunk generator
    #   pauses while the caller cancels `_turn_events`.
    # Expectation: `_turn_events` sets the cancellation event so the worker
    #   stops without pulling the third chunk.
    report = build_debug_report(
        TurnRecord(telemetry=TurnTelemetry(turn_id="turn-cancel-debug"))
    )
    entered = threading.Event()
    proceed = threading.Event()
    finished = threading.Event()
    yielded: list[str] = []

    def slow_chunks(_report: object) -> Iterator[str]:
        try:
            yielded.append("first")
            yield '{"a":1'
            entered.set()
            assert proceed.wait(timeout=2)
            yielded.append("second")
            yield ',"b":2'
            yielded.append("third")
            yield "}"
        finally:
            finished.set()

    async def turn_with_debug_report(
        transcript: Transcript,
        emit: Emit,
        *,
        request_debug: bool = False,
        request_debug_tables: bool = False,
    ) -> None:
        emit(DebugReportFrame(report=report))

    monkeypatch.setattr(chat, "run_turn", turn_with_debug_report)
    monkeypatch.setattr(chat, "iter_debug_report_json", slow_chunks)

    events = chat._turn_events(_make_transcript())

    async def read_first() -> object:
        return await anext(events)

    reader = asyncio.create_task(read_first())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
        await events.aclose()
    finally:
        proceed.set()
        assert await asyncio.to_thread(finished.wait, 2)

    assert yielded == ["first", "second"]

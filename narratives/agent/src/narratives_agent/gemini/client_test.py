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
"""Tests for the google-genai Gemini client.

Every test drives a real `genai.Client` whose HTTP traffic is served by an
`httpx.MockTransport`, so request serialization, SSE parsing, and the SDK's
`APIError` mapping all run as they do in production; only the network is
replaced. The tests of streamed calls that stop early replace the SDK's
chunk iterator instead, because they have to stop a stream at a chosen
chunk.
"""

import asyncio
import base64
import contextlib
import json
import logging
import threading
import warnings
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Literal

import google.auth
import google.auth.credentials
import google.auth.exceptions
import httpx
import pytest
from google import genai
from google.genai import decisions, types
from pydantic import BaseModel

from narratives_agent.config_model import GeminiRole
from narratives_agent.gemini import client
from narratives_agent.gemini.response import (
    ChoiceAnswer,
    DecisionResponse,
    FunctionCall,
    GeminiResponse,
    NoulAnswer,
    StreamChunk,
)
from narratives_agent.gemini.schemas import (
    FollowUpResponse,
    QueryClassification,
)
from narratives_agent.telemetry import (
    TokenCallRecord,
    TokenCounts,
    TokenUsage,
)

_MODEL = "gemini-3.8-flash"
_MESSAGES = [{"role": "user", "parts": [{"text": "What is the population?"}]}]

_FAKE_KEY = "test-gemini-credential-for-redaction-0000"

_BAD_REQUEST_BODY = {
    "error": {
        "code": 400,
        "message": (
            'Invalid JSON payload received. Unknown name "thinkingLevel" '
            "at 'generation_config'."
        ),
        "status": "INVALID_ARGUMENT",
    }
}

_PROXY_ERROR_BODY = (
    "<html><head><title>403 Forbidden</title></head><body>"
    "Error fetching https://generativelanguage.googleapis.com/v1beta/"
    f"models/{_MODEL}:streamGenerateContent?key={_FAKE_KEY}&alt=sse"
    "</body></html>"
)

_USAGE = {
    "promptTokenCount": 11,
    "candidatesTokenCount": 7,
    "thoughtsTokenCount": 5,
    "totalTokenCount": 23,
}

# `_EXPECTED_USAGE` holds the token counts from `_USAGE` as a `TokenUsage`
# instance.
_EXPECTED_USAGE = TokenUsage(
    prompt_token_count=11,
    candidates_token_count=7,
    thoughts_token_count=5,
    total_token_count=23,
)

_SIGNATURE = b"\x00opaque-thought-signature\xff"

# The fixture replaces `genai.Client`; keep the real class for assertions.
_SDK_CLIENT = genai.Client

type Handler = Callable[[httpx.Request], httpx.Response]

# Names of all client entry points for parametrized tests. Every entry point
# raises `GeminiError` when a request fails before yielding any chunk.
_MODES = [
    "async_request",
    "async_stream",
    "async_thought_streaming",
]


@dataclass
class _FakeGemini:
    """Serves Gemini HTTP traffic and records client construction."""

    handler: Handler | None = None
    constructions: list[dict[str, Any]] = field(default_factory=list)
    sent: list[httpx.Request] = field(default_factory=list)

    def dispatch(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        assert self.handler is not None, "no Gemini response installed"
        return self.handler(request)

    def respond(self, handler: Handler) -> None:
        self.handler = handler

    def body(self, index: int = -1) -> dict[str, Any]:
        body: dict[str, Any] = json.loads(self.sent[index].content)
        return body


@pytest.fixture
def gemini(monkeypatch: pytest.MonkeyPatch) -> Iterator[_FakeGemini]:
    """Routes every SDK client the module builds through a mock transport."""
    client.reset_client()
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    monkeypatch.setattr(client, "get_gemini_api_key", lambda: _FAKE_KEY)
    monkeypatch.setattr(client, "render_prompt", lambda p: f"rendered:{p}")
    fake = _FakeGemini()

    def build(**kwargs: Any) -> genai.Client:
        fake.constructions.append(kwargs)
        transport = httpx.MockTransport(fake.dispatch)
        options = kwargs["http_options"].model_copy(
            update={
                "httpx_client": httpx.Client(transport=transport),
                "httpx_async_client": httpx.AsyncClient(transport=transport),
            }
        )
        return _SDK_CLIENT(**{**kwargs, "http_options": options})

    monkeypatch.setattr(genai, "Client", build)
    yield fake
    client.reset_client()


def _response_json(
    parts: list[dict[str, Any]], usage: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Returns a REST generateContent response body."""
    body: dict[str, Any] = {
        "candidates": [{"content": {"parts": parts, "role": "model"}}]
    }
    if usage:
        body["usageMetadata"] = usage
    return body


def _sse(*chunks: dict[str, Any]) -> bytes:
    """Returns chunks encoded as a streamGenerateContent SSE body."""
    return b"".join(
        f"data: {json.dumps(chunk)}\r\n\r\n".encode() for chunk in chunks
    )


def _answer(status: int, **kwargs: Any) -> Handler:
    """Returns a handler that answers every request identically."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, **kwargs)

    return handler


def _raise(error: Exception) -> Handler:
    """Returns a handler that fails every request with `error`."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return handler


async def _call(mode: str, **kwargs: Any) -> Any:
    """Invokes the entry point named by `mode` with the default request."""
    request: dict[str, Any] = {
        "messages": _MESSAGES,
        "system_instruction": "",
        "model": _MODEL,
        **kwargs,
    }
    match mode:
        case "async_request":
            return await client.async_gemini_request(**request)
        case "async_stream":
            return await client.async_gemini_stream(**request)
        case "async_thought_streaming":
            return await client.async_gemini_request_with_thought_streaming(
                **request
            )
    raise AssertionError(f"unknown mode {mode}")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "HTTP 400: "),
        (403, "HTTP 403: "),
        (429, "Rate limited (429)"),
        (500, "Server error (500)"),
        (503, "Server error (503)"),
    ],
)
async def test_a_non_200_response_raises_a_gemini_error(
    gemini: _FakeGemini, mode: str, status: int, expected: str
) -> None:
    # Test: Error formatting for non-200 responses in every entry point.
    # Situation: Gemini answers with HTTP 400, 403, 429, 500, or 503 and a
    #   JSON error payload.
    # Expectation: The entry point raises `GeminiError` (the base type, not a
    #   stream or block subclass) whose message is "HTTP <code>: <excerpt>"
    #   for client errors, "Rate limited (429)" for 429, and
    #   "Server error (<code>)" for 5xx.
    gemini.respond(_answer(status, json=_BAD_REQUEST_BODY))

    with pytest.raises(client.GeminiError) as raised:
        await _call(mode)

    assert type(raised.value) is client.GeminiError
    assert str(raised.value).startswith(expected)
    if status in (400, 403):
        assert "INVALID_ARGUMENT" in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_an_echoed_api_key_is_redacted_from_the_error_and_the_log(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    # Test: Redaction of an API key echoed in an upstream error body.
    # Situation: An intermediate proxy returns an HTTP 403 page that echoes
    #   a request URL containing `key=<api_key>`.
    # Expectation: The raised error's message and the error log both show
    #   `key=[REDACTED]` and never the raw key.
    gemini.respond(_answer(403, text=_PROXY_ERROR_BODY))

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await _call(mode)

    assert _FAKE_KEY not in str(raised.value)
    assert "key=[REDACTED]" in str(raised.value)
    assert _FAKE_KEY not in caplog.text
    assert "key=[REDACTED]" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_a_transport_exception_is_redacted_from_the_error_and_log(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    # Test: Redaction of an API key carried in a transport exception.
    # Situation: The connection fails with an error whose message includes
    #   `?key=<api_key>` in the failed request path.
    # Expectation: Both the raised error's message and the error log replace
    #   the credential with `key=[REDACTED]`.
    gemini.respond(
        _raise(
            httpx.ConnectError(
                "Max retries exceeded with url: "
                f"/v1beta/models/{_MODEL}:generateContent?key={_FAKE_KEY}"
            )
        )
    )

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await _call(mode)

    assert _FAKE_KEY not in str(raised.value)
    assert "key=[REDACTED]" in str(raised.value)
    assert _FAKE_KEY not in caplog.text
    assert "key=[REDACTED]" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_a_timeout_is_reported_as_a_request_timeout(
    gemini: _FakeGemini, mode: str
) -> None:
    # Test: Timeout reporting.
    # Situation: The request times out while waiting for Gemini.
    # Expectation: The entry point raises `GeminiError("Request timeout")`.
    gemini.respond(_raise(httpx.ReadTimeout("timed out")))

    with pytest.raises(client.GeminiError) as raised:
        await _call(mode)

    assert str(raised.value) == "Request timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    ("status", "is_retryable"),
    [
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (408, True),
        (429, True),
        (499, True),
        (500, True),
        (503, True),
    ],
)
async def test_an_http_error_is_retryable_only_when_transient(
    gemini: _FakeGemini, mode: str, status: int, is_retryable: bool
) -> None:
    # Test: `GeminiError.is_retryable` classification of non-200 responses.
    # Situation: Gemini answers every entry point with the given HTTP status.
    # Expectation: `is_retryable` is True for 408, 429, 499 (canceled), and
    #   5xx, and False for every other 4xx, such as an invalid model (404) or
    #   bad credentials.
    gemini.respond(_answer(status, json=_BAD_REQUEST_BODY))

    with pytest.raises(client.GeminiError) as raised:
        await _call(mode)

    assert raised.value.is_retryable is is_retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("timed out"),
        # `google.auth` ships no type annotations for its exception classes.
        google.auth.exceptions.RefreshError(  # type: ignore[no-untyped-call]
            "metadata server unreachable"
        ),
    ],
    ids=["connect_error", "read_timeout", "auth_refresh_error"],
)
async def test_a_failure_without_an_http_status_is_retryable(
    gemini: _FakeGemini, mode: str, error: Exception
) -> None:
    # Test: `GeminiError.is_retryable` for failures that carry no HTTP status.
    # Situation: The request fails before any response arrives, with a
    #   connection error, a timeout, or a credential refresh failure.
    # Expectation: The raised `GeminiError` is retryable, because only an
    #   HTTP 4xx rejection is known to be permanent.
    gemini.respond(_raise(error))

    with pytest.raises(client.GeminiError) as raised:
        await _call(mode)

    assert raised.value.is_retryable is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_a_missing_api_key_fails_without_sending_a_request(
    gemini: _FakeGemini,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    # Test: API key mode with no key configured.
    # Situation: GOOGLE_GENAI_USE_VERTEXAI is unset and get_gemini_api_key()
    #   returns an empty string.
    # Expectation: The entry point raises a non-retryable `GeminiError`
    #   carrying the actionable _NO_KEY_ERROR without building a client or
    #   sending a request, and logs the failure once at ERROR, naming the
    #   model.
    monkeypatch.setattr(client, "get_gemini_api_key", lambda: "")

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await _call(mode)

    assert str(raised.value) == client._NO_KEY_ERROR
    assert raised.value.is_retryable is False
    assert gemini.constructions == []
    assert gemini.sent == []
    assert [record.levelno for record in caplog.records] == [logging.ERROR]
    assert _MODEL in caplog.text
    assert client._NO_KEY_ERROR in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location_env", "expected_location"),
    [("", "global"), ("europe-west4", "europe-west4")],
)
async def test_vertex_ai_mode_builds_an_adc_client_for_the_project(
    gemini: _FakeGemini,
    monkeypatch: pytest.MonkeyPatch,
    location_env: str,
    expected_location: str,
) -> None:
    # Test: Vertex AI mode client construction.
    # Situation: GOOGLE_GENAI_USE_VERTEXAI is "true", GOOGLE_CLOUD_PROJECT
    #   is set to a project ID, and GOOGLE_CLOUD_LOCATION is either unset or
    #   set to a region.
    # Expectation: The client is built for Vertex AI with that project and
    #   the configured location, defaulting to global, and no API key is
    #   resolved.
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "dc-narratives")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", location_env)

    def fail() -> str:
        raise AssertionError("API key resolved in Vertex AI mode")

    monkeypatch.setattr(client, "get_gemini_api_key", fail)

    built = await client._get_client(_MODEL)

    assert isinstance(built, _SDK_CLIENT)
    assert len(gemini.constructions) == 1
    construction = gemini.constructions[0]
    assert construction["vertexai"] is True
    assert construction["project"] == "dc-narratives"
    assert construction["location"] == expected_location
    assert "api_key" not in construction


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_vertex_ai_mode_without_a_project_names_the_variable(
    gemini: _FakeGemini,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    # Test: Vertex AI mode with no project configured.
    # Situation: GOOGLE_GENAI_USE_VERTEXAI is "1" but GOOGLE_CLOUD_PROJECT is
    #   unset.
    # Expectation: The entry point raises a non-retryable `GeminiError` with
    #   a message mentioning GOOGLE_CLOUD_PROJECT without instantiating a
    #   client, and logs the failure once at ERROR, naming the model.
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "1")

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await _call(mode)

    assert "GOOGLE_CLOUD_PROJECT" in str(raised.value)
    assert raised.value.is_retryable is False
    assert gemini.constructions == []
    assert [record.levelno for record in caplog.records] == [logging.ERROR]
    assert _MODEL in caplog.text
    assert "GOOGLE_CLOUD_PROJECT" in caplog.text


@pytest.mark.asyncio
async def test_the_client_is_reused_until_its_credentials_change(
    gemini: _FakeGemini, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test: Client caching across calls.
    # Situation: Two calls are made with the same API key, then a third
    #   after the key changes.
    # Expectation: The first two calls reuse the same client instance and its
    #   connection pool, while the third call builds a new client after the
    #   key changes. The API key is sent in the x-goog-api-key header, never
    #   in the URL.
    gemini.respond(_answer(200, json=_response_json([{"text": "ok"}])))

    await client.async_gemini_request(_MESSAGES, "", _MODEL)
    await client.async_gemini_request(_MESSAGES, "", _MODEL)
    assert len(gemini.constructions) == 1

    monkeypatch.setattr(client, "get_gemini_api_key", lambda: "rotated-key")
    await client.async_gemini_request(_MESSAGES, "", _MODEL)

    assert len(gemini.constructions) == 2
    assert gemini.constructions[0]["vertexai"] is False
    assert gemini.sent[0].headers["x-goog-api-key"] == _FAKE_KEY
    assert _FAKE_KEY not in str(gemini.sent[0].url)


@pytest.mark.asyncio
async def test_a_structured_output_request_sends_the_schema_and_config(
    gemini: _FakeGemini,
) -> None:
    # Test: Request configuration for a structured-output call.
    # Situation: A caller passes FollowUpResponse as response_schema with a
    #   system instruction, temperature 0.2, and `ThinkingLevel.LOW`.
    # Expectation: The request sets responseMimeType to "application/json"
    #   with the converted responseSchema, includes the rendered system
    #   instruction and generation settings, and returns a `GeminiResponse`
    #   whose text is the structured reply.
    answer = json.dumps({"questions": ["And Spain?"]})
    gemini.respond(
        _answer(200, json=_response_json([{"text": answer}], _USAGE))
    )

    result = await _call(
        "async_request",
        system_instruction="Suggest questions.",
        temperature=0.2,
        thinking_level=types.ThinkingLevel.LOW,
        response_schema=FollowUpResponse,
    )

    config = gemini.body()["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["responseSchema"]["required"] == ["questions"]
    assert config["temperature"] == 0.2
    # The SDK serializes ThinkingConfig fields in snake_case, which the
    # Gemini API's protobuf JSON parser accepts alongside camelCase.
    assert config["thinkingConfig"] == {"thinking_level": "LOW"}
    assert gemini.body()["systemInstruction"]["parts"] == [
        {"text": "rendered:Suggest questions."}
    ]
    assert isinstance(result, GeminiResponse)
    assert json.loads(result.text) == {"questions": ["And Spain?"]}


@pytest.mark.asyncio
async def test_a_complete_response_records_its_usage(
    gemini: _FakeGemini,
) -> None:
    # Test: Token accounting for a non-streaming call.
    # Situation: Gemini returns a complete response with usage metadata, and
    #   the caller passes a `TokenUsage`.
    # Expectation: The call's four token counts are added to it once.
    gemini.respond(_answer(200, json=_response_json([{"text": "ok"}], _USAGE)))
    usage = TokenUsage()

    await _call("async_request", token_usage=usage)

    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_an_invalid_message_is_reported_without_its_content(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    # Test: Invalid message in conversation history.
    # Situation: A message part passes a list containing user text instead of
    #   a string for its "text" field.
    # Expectation: The entry point raises a non-retryable "Invalid Gemini
    #   request" error indicating which field failed validation, sends no HTTP
    #   request, and does not include the user text in the error message or
    #   the logs.
    private = "my private question"
    messages = [{"role": "user", "parts": [{"text": [private]}]}]

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await _call(mode, messages=messages)

    assert str(raised.value).startswith("Invalid Gemini request: ")
    assert raised.value.is_retryable is False
    assert "parts.0.text" in str(raised.value)
    assert private not in str(raised.value)
    assert private not in caplog.text
    assert gemini.sent == []


@pytest.mark.asyncio
async def test_a_dict_schema_is_not_modified_by_the_request(
    gemini: _FakeGemini,
) -> None:
    # Test: Reuse of a dict response schema.
    # Situation: A caller passes a JSON schema dict with an optional field,
    #   which the SDK rewrites while converting it.
    # Expectation: The request carries the converted schema, and the
    #   caller's dict is unchanged so it can be passed again.
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "note": {"anyOf": [{"type": "string"}, {"type": "null"}]}
        },
        "required": [],
    }
    original = json.loads(json.dumps(schema))
    gemini.respond(_answer(200, json=_response_json([{"text": "{}"}])))

    await client.async_gemini_request(
        _MESSAGES, "", _MODEL, response_schema=schema
    )

    assert schema == original
    assert "responseSchema" in gemini.body()["generationConfig"]


@pytest.mark.asyncio
async def test_an_api_key_echoed_from_the_header_is_redacted(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: Redaction of an API key echoed without a `key=` prefix.
    # Situation: A proxy rejects the request with HTTP 400 and echoes the
    #   request headers, including `x-goog-api-key: <api_key>`.
    # Expectation: The raised error's message and the log replace the key
    #   with [REDACTED].
    gemini.respond(
        _answer(400, text=f"bad request; headers: x-goog-api-key: {_FAKE_KEY}")
    )

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await client.async_gemini_request(_MESSAGES, "", _MODEL)

    assert _FAKE_KEY not in str(raised.value)
    assert "x-goog-api-key: [REDACTED]" in str(raised.value)
    assert _FAKE_KEY not in caplog.text


@pytest.mark.asyncio
async def test_an_api_key_crossing_the_error_length_limit_is_redacted(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: Redaction of an echoed API key that crosses the error length limit.
    # Situation: A proxy rejects the request with HTTP 400 and echoes the
    #   API key without a `key=` prefix, at a position where the
    #   500-character limit on error text falls in the middle of the key.
    # Expectation: The key is redacted before the text is shortened, so
    #   neither the key nor its first part appears in the raised error's
    #   message or the log.
    prefix = "HTTP 400: "
    gemini.respond(_answer(400, text="@"))
    with pytest.raises(client.GeminiError) as marker:
        await client.async_gemini_request(_MESSAGES, "", _MODEL)
    offset = str(marker.value).index("@") - len(prefix)
    padding = client._ERROR_BODY_LENGTH - offset - len(_FAKE_KEY) // 2
    gemini.respond(_answer(400, text="x" * padding + _FAKE_KEY))

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await client.async_gemini_request(_MESSAGES, "", _MODEL)

    key_start = _FAKE_KEY[:8]
    assert key_start not in str(raised.value)
    assert key_start not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema", "required"),
    [
        (QueryClassification, ["serviceable"]),
        (FollowUpResponse, ["questions"]),
    ],
)
async def test_each_schema_is_sent_to_gemini_as_expected(
    gemini: _FakeGemini, schema: type[BaseModel], required: list[str]
) -> None:
    # Test: The response schema each workflow sends on the wire.
    # Situation: A structured-output request is made with each of the two
    #   workflow schemas.
    # Expectation: The request carries the required fields and typed
    #   properties, and omits additional_properties (which the Gemini
    #   Developer API rejects with HTTP 400).
    gemini.respond(_answer(200, json=_response_json([{"text": "{}"}])))

    await client.async_gemini_request(
        _MESSAGES, "", _MODEL, response_schema=schema
    )

    sent = gemini.body()["generationConfig"]["responseSchema"]
    assert sent["type"] == "OBJECT"
    assert sent["required"] == required
    assert "additional_properties" not in sent
    assert set(sent["properties"]) == set(schema.model_fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["async_request", "async_thought_streaming"])
@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"usageMetadata": _USAGE}, id="no-candidates-key"),
        pytest.param(
            {"candidates": [], "usageMetadata": _USAGE}, id="empty-list"
        ),
    ],
)
async def test_a_response_without_candidates_is_empty(
    gemini: _FakeGemini, mode: str, body: dict[str, Any]
) -> None:
    # Test: A response with no candidates.
    # Situation: Gemini returns a body with usage metadata and either no
    #   `candidates` key or an empty `candidates` list, to the unary request
    #   and to the thought-streaming request.
    # Expectation: Both shapes produce the empty `GeminiResponse`: no text,
    #   no function calls, and no finish reason, because no candidate
    #   reported one.
    gemini.respond(_answer(200, json=body))

    result = await _call(mode)

    assert result == GeminiResponse()


@pytest.mark.asyncio
async def test_thought_parts_are_left_out_of_the_text(
    gemini: _FakeGemini,
) -> None:
    # Test: Thought parts on a non-streamed response.
    # Situation: The candidate carries a thought part, then two text parts.
    # Expectation: `text` joins the two text parts in order and omits the
    #   thought.
    gemini.respond(
        _answer(
            200,
            json=_response_json(
                [
                    {"text": "Weighing sources.", "thought": True},
                    {"text": "California has "},
                    {"text": "39 million people."},
                ]
            ),
        )
    )

    result = await client.async_gemini_request(_MESSAGES, "", _MODEL)

    assert result.text == "California has 39 million people."
    assert result.function_calls == ()


@pytest.mark.asyncio
async def test_a_thought_stream_without_an_answer_is_empty(
    gemini: _FakeGemini,
) -> None:
    # Test: A streamed reply with neither a function call nor answer text.
    # Situation: The stream delivers only a thought chunk and an empty chunk
    #   with usage, as an empty reply does.
    # Expectation: The thought is still forwarded, and the result is the
    #   empty `GeminiResponse`, so the caller reports an empty reply rather
    #   than treating the thought as an answer.
    gemini.respond(
        _answer(
            200,
            content=_sse(
                _response_json([{"text": "Considering.", "thought": True}]),
                {"usageMetadata": _USAGE},
            ),
        )
    )
    thoughts: list[str] = []

    result = await _call(
        "async_thought_streaming", thought_callback=thoughts.append
    )

    assert thoughts == ["Considering."]
    assert result == GeminiResponse()


@pytest.mark.asyncio
async def test_whitespace_only_streamed_text_is_kept(
    gemini: _FakeGemini,
) -> None:
    # Test: A streamed reply whose only answer text is whitespace.
    # Situation: The stream delivers one text chunk of whitespace and no
    #   function call.
    # Expectation: The result carries that text unchanged; the client does
    #   not strip or drop it, so whether a blank reply counts as empty is
    #   the caller's decision.
    gemini.respond(
        _answer(200, content=_sse(_response_json([{"text": "  \n"}])))
    )

    result = await _call("async_thought_streaming")

    assert result == GeminiResponse(text="  \n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thinking_level", "expected_thinking_config"),
    [
        (None, {"include_thoughts": True}),
        (
            types.ThinkingLevel.MEDIUM,
            {"thinking_level": "MEDIUM", "include_thoughts": True},
        ),
    ],
)
async def test_thought_streaming_forwards_thoughts_and_returns_the_response(
    gemini: _FakeGemini,
    thinking_level: types.ThinkingLevel | None,
    expected_thinking_config: dict[str, Any],
) -> None:
    # Test: Thought streaming with a function call.
    # Situation: The stream delivers two thought chunks, a text chunk, and a
    #   function call carrying a thought signature, with usage on the final
    #   chunk, when thinking_level is either omitted (None) or explicitly set.
    # Expectation: The callback receives each thought in order; the result
    #   holds the function call (with its signature) followed by the text;
    #   the usage is accumulated once; and tools and thinking settings are
    #   sent on a streamGenerateContent request with thoughts included. When
    #   thinking_level is omitted, no level is sent, so the model uses its
    #   default.
    signature = base64.b64encode(_SIGNATURE).decode()
    gemini.respond(
        _answer(
            200,
            content=_sse(
                _response_json([{"text": "Planning ", "thought": True}]),
                _response_json([{"text": "the query.", "thought": True}]),
                _response_json([{"text": "Looking up."}]),
                _response_json(
                    [
                        {
                            "functionCall": {
                                "name": "get_observations",
                                "args": {"place": "geoId/06"},
                            },
                            "thoughtSignature": signature,
                        }
                    ],
                    _USAGE,
                ),
            ),
        )
    )
    thoughts: list[str] = []
    usage = TokenUsage()
    tool = types.FunctionDeclaration(
        name="get_observations",
        description="Fetch observations.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"place": types.Schema(type=types.Type.STRING)},
            required=["place"],
        ),
    )

    result = await _call(
        "async_thought_streaming",
        tools=[tool],
        thinking_level=thinking_level,
        token_usage=usage,
        thought_callback=thoughts.append,
    )

    assert thoughts == ["Planning ", "the query."]
    assert result.function_calls == (
        FunctionCall("get_observations", {"place": "geoId/06"}, _SIGNATURE),
    )
    assert result.text == "Looking up."
    assert usage == _EXPECTED_USAGE
    request = gemini.sent[0]
    assert "streamGenerateContent" in request.url.path
    body = gemini.body()
    assert body["tools"][0]["functionDeclarations"][0]["name"] == (
        "get_observations"
    )
    # The SDK sends ThinkingConfig fields in snake_case (see above).
    assert (
        body["generationConfig"]["thinkingConfig"] == expected_thinking_config
    )


@pytest.mark.asyncio
async def test_replayed_response_carries_the_thought_signature(
    gemini: _FakeGemini,
) -> None:
    # Test: Replaying a model turn in the next tool-loop request.
    # Situation: The model returns two function calls, the first with a
    #   thought signature, followed by text. The `GeminiResponse` itself is
    #   appended to the history as the model turn, followed by a
    #   functionResponse message, as the MCP loop does.
    # Expectation: The next request carries the model turn rebuilt as every
    #   function call in order, with the first call's thought signature
    #   intact and none on the second, then one text part; and then the
    #   function response. Gemini 3 requires the signature to continue the
    #   turn.
    signature = base64.b64encode(_SIGNATURE).decode()
    gemini.respond(
        _answer(
            200,
            json=_response_json(
                [
                    {
                        "functionCall": {
                            "name": "search",
                            "args": {"q": "population"},
                        },
                        "thoughtSignature": signature,
                    },
                    {"functionCall": {"name": "lookup", "args": {}}},
                    {"text": "Searching."},
                ]
            ),
        )
    )
    first = await client.async_gemini_request_with_thought_streaming(
        _MESSAGES, "", _MODEL
    )
    assert isinstance(first, GeminiResponse)

    history: list[client.Message] = [
        *_MESSAGES,
        first,
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "search",
                        "response": {"result": "39M"},
                    }
                }
            ],
        },
    ]
    gemini.respond(_answer(200, json=_response_json([{"text": "39M."}])))
    await client.async_gemini_request_with_thought_streaming(
        history, "", _MODEL
    )

    contents = gemini.body()["contents"]
    assert contents[1]["role"] == "model"
    replayed, second, text = contents[1]["parts"]
    assert base64.urlsafe_b64decode(replayed["thoughtSignature"]) == _SIGNATURE
    assert replayed["functionCall"]["name"] == "search"
    assert replayed["functionCall"]["args"] == {"q": "population"}
    assert second == {"functionCall": {"name": "lookup", "args": {}}}
    assert text == {"text": "Searching."}
    assert contents[2]["parts"][0]["functionResponse"]["response"] == {
        "result": "39M"
    }


_STREAM_BODY = _sse(
    _response_json([{"text": "Weighing sources.", "thought": True}]),
    _response_json([{"text": "California has "}]),
    _response_json([{"text": "39 million people."}], _USAGE),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("include_thoughts", "expected"),
    [
        (
            True,
            [
                StreamChunk("thought", "Weighing sources."),
                StreamChunk("text", "California has "),
                StreamChunk("text", "39 million people."),
            ],
        ),
        (
            False,
            [
                StreamChunk("text", "California has "),
                StreamChunk("text", "39 million people."),
            ],
        ),
    ],
)
async def test_an_async_stream_yields_text_and_records_usage(
    gemini: _FakeGemini, include_thoughts: bool, expected: list[StreamChunk]
) -> None:
    # Test: Asynchronous streaming output.
    # Situation: The stream delivers a thought chunk and two text chunks,
    #   with usage on the last.
    # Expectation: When include_thoughts is True, the stream yields a
    #   `StreamChunk` for the thought and for each text chunk, and thought
    #   summaries are requested; when False, it yields only the text chunks.
    #   Token usage is recorded once the stream finishes.
    gemini.respond(_answer(200, content=_STREAM_BODY))
    usage = TokenUsage()

    stream = await client.async_gemini_stream(
        _MESSAGES,
        "",
        _MODEL,
        thinking_level=types.ThinkingLevel.LOW,
        token_usage=usage,
        include_thoughts=include_thoughts,
    )

    assert [item async for item in stream] == expected
    assert usage == _EXPECTED_USAGE
    thinking = gemini.body()["generationConfig"]["thinkingConfig"]
    assert thinking.get("include_thoughts", False) is include_thoughts


class _BrokenStream(httpx.AsyncByteStream):
    """A response body that fails after delivering its first chunk."""

    _first = _sse(_response_json([{"text": "California has "}], _USAGE))
    _error = httpx.ReadError(f"connection reset for ?key={_FAKE_KEY}")

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first
        raise self._error


@pytest.mark.asyncio
async def test_a_stream_that_breaks_midway_raises_a_redacted_error(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: A stream failing after its first chunk.
    # Situation: The connection resets after one text chunk that carries
    #   usage metadata, with the API key in the transport error message.
    # Expectation: The first chunk is yielded, then iteration raises a
    #   retryable GeminiStreamError whose message and log redact the key,
    #   and the usage from the chunk received before the failure is recorded.
    gemini.respond(_answer(200, stream=_BrokenStream()))
    usage = TokenUsage()

    stream = await _call("async_stream", token_usage=usage)
    received: list[Any] = []
    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiStreamError) as raised,
    ):
        async for item in stream:
            received.append(item)

    assert received == [StreamChunk("text", "California has ")]
    assert raised.value.is_retryable is True
    assert _FAKE_KEY not in str(raised.value)
    assert "key=[REDACTED]" in str(raised.value)
    assert _FAKE_KEY not in caplog.text
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
async def test_a_thought_stream_that_breaks_midway_raises_and_records_usage(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: A thought-streaming request whose stream fails after its first
    #   chunk.
    # Situation: The connection resets after one text chunk that carries
    #   usage metadata, with the API key in the transport error message.
    # Expectation: The call raises the base GeminiError (not GeminiStreamError,
    #   because the caller never saw partial output) whose message and log
    #   redact the key, and the usage from the chunk received before the
    #   failure is recorded.
    gemini.respond(_answer(200, stream=_BrokenStream()))
    usage = TokenUsage()

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await _call("async_thought_streaming", token_usage=usage)

    assert type(raised.value) is client.GeminiError
    assert _FAKE_KEY not in str(raised.value)
    assert "key=[REDACTED]" in str(raised.value)
    assert _FAKE_KEY not in caplog.text
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("include_thoughts", [False, True])
@pytest.mark.parametrize(
    "thinking_level",
    [
        types.ThinkingLevel.MINIMAL,
        types.ThinkingLevel.LOW,
        types.ThinkingLevel.MEDIUM,
        types.ThinkingLevel.HIGH,
    ],
)
async def test_a_requested_thinking_level_is_sent_with_the_request(
    gemini: _FakeGemini,
    thinking_level: types.ThinkingLevel,
    include_thoughts: bool,
) -> None:
    # Test: The thinking configuration sent for a requested level.
    # Situation: A streamed request is made with each `ThinkingLevel`, with
    #   and without thought summaries.
    # Expectation: The request's thinkingConfig carries the level and sets
    #   `include_thoughts` only when summaries are requested; otherwise the
    #   field is omitted rather than sent as false.
    gemini.respond(_answer(200, content=_STREAM_BODY))

    stream = await _call(
        "async_stream",
        thinking_level=thinking_level,
        include_thoughts=include_thoughts,
    )
    await stream.aclose()

    expected: dict[str, Any] = {"thinking_level": thinking_level.value}
    if include_thoughts:
        expected["include_thoughts"] = True
    assert gemini.body()["generationConfig"]["thinkingConfig"] == expected


@pytest.mark.asyncio
async def test_a_request_without_a_thinking_level_sends_no_thinking_config(
    gemini: _FakeGemini,
) -> None:
    # Test: A request with neither a thinking level nor thought summaries.
    # Situation: `async_gemini_request` is called with the default
    #   `thinking_level=None`; that entry point never requests summaries.
    # Expectation: The request carries no thinkingConfig at all, so the model
    #   keeps its own thinking settings.
    gemini.respond(_answer(200, json=_response_json([{"text": "ok"}])))

    await _call("async_request")

    assert "thinkingConfig" not in gemini.body()["generationConfig"]


@pytest.mark.asyncio
async def test_the_api_key_is_resolved_off_the_event_loop(
    gemini: _FakeGemini, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test: API-key resolution does not block the event loop.
    # Situation: `get_gemini_api_key` is stubbed to record the thread it
    #   runs on, as a cold Secret Manager cache makes a blocking request.
    # Expectation: The key is resolved on a thread other than the one
    #   running the event loop, and the request is sent with that key.
    threads: list[int] = []

    def resolve_key() -> str:
        threads.append(threading.get_ident())
        return _FAKE_KEY

    monkeypatch.setattr(client, "get_gemini_api_key", resolve_key)
    gemini.respond(_answer(200, json=_response_json([{"text": "ok"}])))

    await client.async_gemini_request(_MESSAGES, "", _MODEL)

    assert threads and threading.get_ident() not in threads
    assert gemini.sent[0].headers["x-goog-api-key"] == _FAKE_KEY


@pytest.mark.asyncio
async def test_a_failed_thought_stream_closes_the_sdk_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: The thought-streaming request closes the SDK's chunk iterator
    #   when it stops reading early.
    # Situation: The SDK stream yields a thought chunk and would yield more,
    #   and the thought callback raises while handling the first chunk.
    # Expectation: The request raises GeminiError, and the chunk iterator is
    #   closed before the error leaves the call rather than when the garbage
    #   collector finalizes it.
    closed: list[bool] = []
    thought = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    parts=[types.Part(text="Thinking.", thought=True)]
                )
            )
        ]
    )

    async def chunks() -> AsyncIterator[types.GenerateContentResponse]:
        try:
            yield thought
            yield thought
        finally:
            closed.append(True)

    async def generate_content_stream(
        **kwargs: Any,
    ) -> AsyncIterator[types.GenerateContentResponse]:
        return chunks()

    sdk = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content_stream=generate_content_stream
            )
        )
    )

    async def prepare_call(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(client=sdk, contents=[], config=None)

    def failing_callback(text: str) -> None:
        raise RuntimeError("callback failed")

    monkeypatch.setattr(client, "_prepare_call", prepare_call)

    with pytest.raises(client.GeminiError):
        await client.async_gemini_request_with_thought_streaming(
            messages=[],
            system_instruction="",
            model="gemini-test",
            thought_callback=failing_callback,
        )

    assert closed == [True]


@pytest.mark.asyncio
async def test_a_failed_first_chunk_closes_the_sdk_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: `async_gemini_stream` closes the SDK's chunk iterator when
    #   fetching the first chunk raises.
    # Situation: The SDK stream raises on its first `anext` call.
    # Expectation: `async_gemini_stream` raises GeminiError and closes the
    #   chunk iterator before the error leaves the call.
    closed: list[bool] = []

    class _FailingChunks:
        def __aiter__(self) -> _FailingChunks:
            return self

        async def __anext__(self) -> types.GenerateContentResponse:
            raise RuntimeError("boom")

        async def aclose(self) -> None:
            closed.append(True)

    async def generate_content_stream(
        **kwargs: Any,
    ) -> AsyncIterator[types.GenerateContentResponse]:
        return _FailingChunks()

    sdk = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content_stream=generate_content_stream
            )
        )
    )

    async def prepare_call(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(client=sdk, contents=[], config=None)

    monkeypatch.setattr(client, "_prepare_call", prepare_call)

    with pytest.raises(client.GeminiError):
        await client.async_gemini_stream(
            messages=[], system_instruction="", model="gemini-test"
        )

    assert closed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "reason",
    [
        "SAFETY",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "MODEL_ARMOR",
        "JAILBREAK",
    ],
)
async def test_a_prompt_blocked_response_raises_gemini_blocked_error(
    gemini: _FakeGemini, mode: str, reason: str
) -> None:
    # Test: Mapping of `promptFeedback.blockReason` to `GeminiBlockedError`
    #   across all client entry points.
    # Situation: Gemini responds with `promptFeedback.blockReason` set to one
    #   of the five blocked reasons (`SAFETY`, `PROHIBITED_CONTENT`,
    #   `BLOCKLIST`, `MODEL_ARMOR`, or `JAILBREAK`) and `usageMetadata`.
    # Expectation: Every entry point raises `GeminiBlockedError` carrying
    #   that `block_reason` and records the call's token usage before
    #   raising.
    body = {
        "promptFeedback": {"blockReason": reason},
        "usageMetadata": _USAGE,
    }
    if mode == "async_request":
        gemini.respond(_answer(200, json=body))
    else:
        gemini.respond(_answer(200, content=_sse(body)))
    usage = TokenUsage()

    with pytest.raises(client.GeminiBlockedError) as raised:
        await _call(mode, token_usage=usage)

    assert raised.value.block_reason == reason
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_an_unlisted_block_reason_falls_through_as_an_empty_response(
    gemini: _FakeGemini, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: Handling of `promptFeedback.blockReason` values outside
    #   `_BLOCKED_REASONS`.
    # Situation: Gemini responds with `promptFeedback.blockReason = "OTHER"`
    #   and no candidates, to each entry point.
    # Expectation: No `GeminiBlockedError` is raised. The response-returning
    #   entry points return the empty `GeminiResponse` and the stream yields
    #   nothing, and each logs one WARNING naming `OTHER`, because the reply
    #   carries no finish reason that would otherwise explain why it is
    #   empty.
    gemini.respond(
        _answer(200, json={"promptFeedback": {"blockReason": "OTHER"}})
    )

    with caplog.at_level(logging.WARNING, logger=client.logger.name):
        result = await _call(mode)
        if mode == "async_stream":
            assert [item async for item in result] == []
        else:
            assert result == GeminiResponse()

    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert "blocked by OTHER" in caplog.text


@pytest.mark.asyncio
async def test_an_unlisted_block_reason_after_output_is_logged_once(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: `promptFeedback.blockReason` outside `_BLOCKED_REASONS` on a
    #   chunk after the first of `async_gemini_stream`.
    # Situation: The stream delivers a text chunk, then a chunk carrying
    #   `promptFeedback.blockReason = "OTHER"` with usage and no candidates.
    # Expectation: The text is yielded, the stream ends without raising, one
    #   WARNING names `OTHER`, and the usage is recorded; the plain stream
    #   checks later chunks for a withheld reason as it does for a block.
    gemini.respond(
        _answer(
            200,
            content=_sse(
                _response_json([{"text": "Partial"}]),
                {
                    "promptFeedback": {"blockReason": "OTHER"},
                    "usageMetadata": _USAGE,
                },
            ),
        )
    )
    usage = TokenUsage()

    with caplog.at_level(logging.WARNING, logger=client.logger.name):
        stream = await _call("async_stream", token_usage=usage)
        items = [item async for item in stream]

    assert items == [StreamChunk("text", "Partial")]
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert "blocked by OTHER" in caplog.text
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
async def test_an_empty_candidate_keeps_its_finish_reason(
    gemini: _FakeGemini,
) -> None:
    # Test: A candidate with no parts on the non-streamed path.
    # Situation: Gemini returns a candidate with `finishReason = "MAX_TOKENS"`
    #   and an empty `parts` list.
    # Expectation: The response is empty, with no text and no function
    #   calls, and `finish_reason` is `"MAX_TOKENS"`.
    gemini.respond(
        _answer(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [], "role": "model"},
                        "finishReason": "MAX_TOKENS",
                    }
                ]
            },
        )
    )

    result = await client.async_gemini_request(_MESSAGES, "", _MODEL)

    assert result == GeminiResponse(finish_reason="MAX_TOKENS")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "reason",
    [
        "SAFETY",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "SPII",
        "MODEL_ARMOR",
    ],
)
async def test_a_candidate_safety_finish_reason_raises_gemini_blocked_error(
    gemini: _FakeGemini, mode: str, reason: str
) -> None:
    # Test: Candidate-level safety `finishReason` handling across all client
    #   entry points.
    # Situation: Gemini returns a candidate with `finishReason` set to one of
    #   the five candidate safety finish reasons (`SAFETY`,
    #   `PROHIBITED_CONTENT`, `BLOCKLIST`, `SPII`, or `MODEL_ARMOR`) and no
    #   answer text or function calls.
    # Expectation: Every entry point raises `GeminiBlockedError` carrying
    #   that `block_reason` and records token usage before raising.
    body = {
        "candidates": [
            {
                "content": {"parts": [], "role": "model"},
                "finishReason": reason,
            }
        ],
        "usageMetadata": _USAGE,
    }
    if mode == "async_request":
        gemini.respond(_answer(200, json=body))
    else:
        gemini.respond(_answer(200, content=_sse(body)))
    usage = TokenUsage()

    with pytest.raises(client.GeminiBlockedError) as raised:
        await _call(mode, token_usage=usage)

    assert raised.value.block_reason == reason
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
async def test_thought_streaming_blocked_after_thoughts_raises_blocked_error(
    gemini: _FakeGemini,
) -> None:
    # Test: Candidate safety `finishReason` after a thought chunk in
    #   `async_gemini_request_with_thought_streaming`.
    # Situation: The stream delivers a thought chunk followed by a candidate
    #   chunk with `finishReason = "SAFETY"` and no function call or answer
    #   text.
    # Expectation: The thought is forwarded to `thought_callback`, token usage
    #   is recorded, and `GeminiBlockedError` is raised with `block_reason`
    #   `"SAFETY"`.
    gemini.respond(
        _answer(
            200,
            content=_sse(
                _response_json([{"text": "Considering.", "thought": True}]),
                {
                    "candidates": [
                        {
                            "content": {"parts": [], "role": "model"},
                            "finishReason": "SAFETY",
                        }
                    ],
                    "usageMetadata": _USAGE,
                },
            ),
        )
    )
    thoughts: list[str] = []
    usage = TokenUsage()

    with pytest.raises(client.GeminiBlockedError) as raised:
        await _call(
            "async_thought_streaming",
            token_usage=usage,
            thought_callback=thoughts.append,
        )

    assert thoughts == ["Considering."]
    assert raised.value.block_reason == "SAFETY"
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "partial_part",
    [
        pytest.param({"text": "Partial answer "}, id="text"),
        pytest.param(
            {"functionCall": {"name": "get_data", "args": {}}},
            id="function-call",
        ),
    ],
)
async def test_thought_streaming_blocked_after_output_raises_blocked_error(
    gemini: _FakeGemini, partial_part: dict[str, Any]
) -> None:
    # Test: Candidate safety `finishReason` after partial output in
    #   `async_gemini_request_with_thought_streaming`.
    # Situation: The stream delivers answer text or a function call, then a
    #   candidate chunk with `finishReason = "SAFETY"` and empty parts.
    # Expectation: The partial output is discarded and `GeminiBlockedError`
    #   is raised with `block_reason` `"SAFETY"` and token usage recorded, so
    #   the caller refuses the turn instead of acting on output that the
    #   safety filter stopped.
    gemini.respond(
        _answer(
            200,
            content=_sse(
                _response_json([partial_part]),
                {
                    "candidates": [
                        {
                            "content": {"parts": [], "role": "model"},
                            "finishReason": "SAFETY",
                        }
                    ],
                    "usageMetadata": _USAGE,
                },
            ),
        )
    )
    usage = TokenUsage()

    with pytest.raises(client.GeminiBlockedError) as raised:
        await _call("async_thought_streaming", token_usage=usage)

    assert raised.value.block_reason == "SAFETY"
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "RECITATION",
        "MALFORMED_FUNCTION_CALL",
        "MAX_TOKENS",
        "STOP",
        "OTHER",
    ],
)
async def test_an_empty_stream_keeps_a_non_safety_finish_reason(
    gemini: _FakeGemini, reason: str
) -> None:
    # Test: Non-safety candidate `finishReason` values on an empty streamed
    #   reply.
    # Situation: Gemini ends `async_gemini_request_with_thought_streaming` with
    #   a non-safety `finishReason` (`RECITATION`, `MALFORMED_FUNCTION_CALL`,
    #   `MAX_TOKENS`, `STOP`, or `OTHER`) and no function calls or answer text.
    # Expectation: The call returns an empty response carrying that finish
    #   reason rather than raising `GeminiBlockedError`, so the caller treats
    #   the empty generation as a model error rather than a safety refusal
    #   and can log why the model produced nothing.
    gemini.respond(
        _answer(
            200,
            content=_sse(
                {
                    "candidates": [
                        {
                            "content": {"parts": [], "role": "model"},
                            "finishReason": reason,
                        }
                    ],
                    "usageMetadata": _USAGE,
                }
            ),
        )
    )

    result = await _call("async_thought_streaming")

    assert result == GeminiResponse(finish_reason=reason)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blocked_chunk", "expected_reason"),
    [
        (
            {
                "promptFeedback": {"blockReason": "SAFETY"},
                "usageMetadata": _USAGE,
            },
            "SAFETY",
        ),
        (
            {
                "candidates": [
                    {
                        "content": {"parts": [], "role": "model"},
                        "finishReason": "PROHIBITED_CONTENT",
                    }
                ],
                "usageMetadata": _USAGE,
            },
            "PROHIBITED_CONTENT",
        ),
    ],
)
async def test_an_async_stream_blocked_mid_stream_raises_blocked_error(
    gemini: _FakeGemini,
    blocked_chunk: dict[str, Any],
    expected_reason: str,
) -> None:
    # Test: Mid-stream safety block in `async_gemini_stream`.
    # Situation: The first chunk carries a thought summary and the second chunk
    #   carries either `promptFeedback.blockReason` or a candidate safety
    #   `finishReason` along with usage metadata.
    # Expectation: Iterating the stream yields the thought item, raises
    #   `GeminiBlockedError` with `block_reason` set to the blocking reason,
    #   and records token usage when the stream closes.
    gemini.respond(
        _answer(
            200,
            content=_sse(
                _response_json(
                    [{"text": "Weighing sources.", "thought": True}]
                ),
                blocked_chunk,
            ),
        )
    )
    usage = TokenUsage()

    stream = await client.async_gemini_stream(
        _MESSAGES,
        "",
        _MODEL,
        token_usage=usage,
        include_thoughts=True,
    )

    received: list[Any] = []
    with pytest.raises(client.GeminiBlockedError) as raised:
        async for item in stream:
            received.append(item)

    assert received == [StreamChunk("thought", "Weighing sources.")]
    assert raised.value.block_reason == expected_reason
    assert usage == _EXPECTED_USAGE


@pytest.mark.asyncio
async def test_async_gemini_request_records_token_call_record(
    gemini: _FakeGemini,
) -> None:
    # Test: Per-call token record on async_gemini_request.
    # Situation: A request completes with usage metadata, passing token_role
    #   and token_round.
    # Expectation: TokenUsage.calls carries a TokenCallRecord with the
    #   specified role, model, round, and TokenCounts.
    gemini.respond(_answer(200, json=_response_json([{"text": "ok"}], _USAGE)))
    usage = TokenUsage()

    await client.async_gemini_request(
        _MESSAGES,
        "",
        _MODEL,
        token_usage=usage,
        token_role=GeminiRole.CLASSIFY,
        token_round=1,
    )

    assert (
        usage.prompt_token_count,
        usage.candidates_token_count,
        usage.thoughts_token_count,
        usage.total_token_count,
    ) == (11, 7, 5, 23)
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.CLASSIFY,
            model=_MODEL,
            round_number=1,
            counts=TokenCounts(prompt=11, candidates=7, thoughts=5, total=23),
        )
    ]


@pytest.mark.asyncio
async def test_async_gemini_stream_records_token_call_record(
    gemini: _FakeGemini,
) -> None:
    # Test: Per-call token record on completed async_gemini_stream.
    # Situation: A stream completes with usage metadata on its final chunk,
    #   passing the role `synthesis`.
    # Expectation: TokenUsage.calls carries a TokenCallRecord with the
    #   specified role, model, round_number=None, and TokenCounts.
    gemini.respond(_answer(200, content=_STREAM_BODY))
    usage = TokenUsage()

    stream = await client.async_gemini_stream(
        _MESSAGES,
        "",
        _MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )
    _ = [item async for item in stream]

    assert (
        usage.prompt_token_count,
        usage.candidates_token_count,
        usage.thoughts_token_count,
        usage.total_token_count,
    ) == (11, 7, 5, 23)
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.SYNTHESIS,
            model=_MODEL,
            round_number=None,
            counts=TokenCounts(prompt=11, candidates=7, thoughts=5, total=23),
        )
    ]


@pytest.mark.asyncio
async def test_async_gemini_stream_early_close_records_token_call_record(
    gemini: _FakeGemini,
) -> None:
    # Test: Per-call token record on stream closed early by consumer.
    # Situation: A stream receives a first chunk carrying usage metadata, and
    #   the consumer closes the stream after reading only that chunk.
    # Expectation: The finally block in _async_iterate_stream records the
    #   TokenCallRecord before closing the SDK stream. The call is not
    #   counted as an interrupted stream, because its token counts arrived.
    first_chunk = _response_json([{"text": "Early chunk"}], _USAGE)
    gemini.respond(_answer(200, content=_sse(first_chunk, first_chunk)))
    usage = TokenUsage()

    stream = await client.async_gemini_stream(
        _MESSAGES,
        "",
        _MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )
    async for _ in stream:
        break
    await stream.aclose()

    assert usage.interrupted_stream_calls == 0
    assert (
        usage.prompt_token_count,
        usage.candidates_token_count,
        usage.thoughts_token_count,
        usage.total_token_count,
    ) == (11, 7, 5, 23)
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.SYNTHESIS,
            model=_MODEL,
            round_number=None,
            counts=TokenCounts(prompt=11, candidates=7, thoughts=5, total=23),
        )
    ]


@pytest.mark.asyncio
async def test_stream_first_chunk_blocked_records_token_call_record(
    gemini: _FakeGemini,
) -> None:
    # Test: Per-call token record on stream blocked on its first chunk.
    # Situation: The first chunk carries a candidate safety block and usage
    #   metadata.
    # Expectation: GeminiBlockedError is raised and TokenUsage.calls carries
    #   a TokenCallRecord with the specified role and model.
    blocked_chunk = {
        "candidates": [
            {
                "content": {"parts": [], "role": "model"},
                "finishReason": "SAFETY",
            }
        ],
        "usageMetadata": _USAGE,
    }
    gemini.respond(_answer(200, content=_sse(blocked_chunk)))
    usage = TokenUsage()

    with pytest.raises(client.GeminiBlockedError):
        await client.async_gemini_stream(
            _MESSAGES,
            "",
            _MODEL,
            token_usage=usage,
            token_role=GeminiRole.SYNTHESIS,
        )

    assert (
        usage.prompt_token_count,
        usage.candidates_token_count,
        usage.thoughts_token_count,
        usage.total_token_count,
    ) == (11, 7, 5, 23)
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.SYNTHESIS,
            model=_MODEL,
            round_number=None,
            counts=TokenCounts(prompt=11, candidates=7, thoughts=5, total=23),
        )
    ]


@pytest.mark.asyncio
async def test_async_gemini_thought_streaming_records_token_call_record(
    gemini: _FakeGemini,
) -> None:
    # Test: Per-call token record on thought-streaming request.
    # Situation: A thought-streaming request completes with usage metadata,
    #   passing the role `discovery` and token_round=2.
    # Expectation: TokenUsage.calls carries a TokenCallRecord with role, model,
    #   round, and TokenCounts.
    gemini.respond(_answer(200, content=_STREAM_BODY))
    usage = TokenUsage()

    await client.async_gemini_request_with_thought_streaming(
        _MESSAGES,
        "",
        _MODEL,
        token_usage=usage,
        token_role=GeminiRole.DISCOVERY,
        token_round=2,
    )

    assert (
        usage.prompt_token_count,
        usage.candidates_token_count,
        usage.thoughts_token_count,
        usage.total_token_count,
    ) == (11, 7, 5, 23)
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.DISCOVERY,
            model=_MODEL,
            round_number=2,
            counts=TokenCounts(prompt=11, candidates=7, thoughts=5, total=23),
        )
    ]


type _StreamStep = types.GenerateContentResponse | Exception | Literal["wait"]

_USAGE_COUNTS = TokenCounts(prompt=11, candidates=7, thoughts=5, total=23)
_RICH_USAGE: dict[str, Any] = {
    "promptTokenCount": 120,
    "cachedContentTokenCount": 80,
    "candidatesTokenCount": 30,
    "thoughtsTokenCount": 10,
    "toolUsePromptTokenCount": 25,
    "totalTokenCount": 185,
    "trafficType": "ON_DEMAND",
}
_RICH_COUNTS = TokenCounts(
    prompt=120,
    candidates=30,
    thoughts=10,
    total=185,
    cached_content=80,
    tool_use_prompt=25,
)


def _make_usage_chunk(
    metadata: types.GenerateContentResponseUsageMetadata,
) -> types.GenerateContentResponse:
    """Returns one streamed text chunk carrying `metadata`."""
    chunk = _make_chunk(has_usage=False)
    chunk.usage_metadata = metadata
    return chunk


def _make_chunk(*, has_usage: bool) -> types.GenerateContentResponse:
    """Returns one streamed text chunk, with or without token counts."""
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(parts=[types.Part(text="Some text.")])
            )
        ],
        usage_metadata=(
            types.GenerateContentResponseUsageMetadata(
                prompt_token_count=11,
                candidates_token_count=7,
                thoughts_token_count=5,
                total_token_count=23,
            )
            if has_usage
            else None
        ),
    )


def _make_chunk_without_counts() -> types.GenerateContentResponse:
    """Returns one streamed text chunk whose usage object lacks token counts.

    Vertex AI sends such a chunk before the last chunk of a stream: its
    usage object holds the traffic type and does not hold any of the six
    token counts.
    """
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(parts=[types.Part(text="Some text.")])
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            traffic_type=types.TrafficType.ON_DEMAND
        ),
    )


@dataclass
class _ScriptedChunks:
    """An SDK chunk iterator that follows a script, one step for each read.

    A chunk is returned and an exception is raised. At `wait` the iterator
    sets `is_waiting` and then does not return, as a stream does when Gemini
    has not sent its next chunk. The stream ends after the last step.
    """

    steps: list[_StreamStep]
    is_waiting: asyncio.Event = field(default_factory=asyncio.Event)
    was_closed: bool = False

    def __aiter__(self) -> _ScriptedChunks:
        return self

    async def __anext__(self) -> types.GenerateContentResponse:
        if not self.steps:
            raise StopAsyncIteration
        step = self.steps.pop(0)
        if step == "wait":
            self.is_waiting.set()
            await asyncio.Event().wait()
        if isinstance(step, types.GenerateContentResponse):
            return step
        assert isinstance(step, Exception)
        raise step

    async def aclose(self) -> None:
        """Records that the client closed the chunk iterator."""
        self.was_closed = True


def _patch_sdk_stream(
    monkeypatch: pytest.MonkeyPatch, steps: list[_StreamStep]
) -> _ScriptedChunks:
    """Makes every streamed call read a `_ScriptedChunks` of `steps`."""
    chunks = _ScriptedChunks(steps)

    async def generate_content_stream(
        **kwargs: Any,
    ) -> AsyncIterator[types.GenerateContentResponse]:
        return chunks

    sdk = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content_stream=generate_content_stream
            )
        )
    )

    async def prepare_call(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(client=sdk, contents=[], config=None)

    monkeypatch.setattr(client, "_prepare_call", prepare_call)
    return chunks


_STREAMED_MODES = ["async_stream", "async_thought_streaming"]
_STREAMED_ROLES = {
    "async_stream": GeminiRole.SYNTHESIS,
    "async_thought_streaming": GeminiRole.DISCOVERY,
}


async def _read_streamed_call(mode: str, usage: TokenUsage) -> None:
    """Runs one streamed call of `mode` and reads its stream to the end."""
    if mode == "async_stream":
        stream = await client.async_gemini_stream(
            messages=[],
            system_instruction="",
            model=_MODEL,
            token_usage=usage,
            token_role=_STREAMED_ROLES[mode],
        )
        async for _ in stream:
            pass
        return
    await client.async_gemini_request_with_thought_streaming(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=_STREAMED_ROLES[mode],
    )


async def _run_scripted_call(
    monkeypatch: pytest.MonkeyPatch, mode: str, steps: list[_StreamStep]
) -> TokenUsage:
    """Runs a streamed call over `steps` and returns the usage it recorded.

    A call whose script waits is canceled once it waits. A call whose script
    raises is expected to raise `GeminiError`.
    """
    has_wait = "wait" in steps
    has_error = any(isinstance(step, Exception) for step in steps)
    chunks = _patch_sdk_stream(monkeypatch, steps)
    usage = TokenUsage()
    task = asyncio.create_task(_read_streamed_call(mode, usage))
    wait_task: asyncio.Task[bool] | None = None
    try:
        if has_wait:
            wait_task = asyncio.create_task(chunks.is_waiting.wait())
            async with asyncio.timeout(5):
                done, _ = await asyncio.wait(
                    {task, wait_task}, return_when=asyncio.FIRST_COMPLETED
                )
            if task in done:
                await task
                pytest.fail(
                    "Streamed call returned before reaching the scripted wait."
                )
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif has_error:
            with pytest.raises(client.GeminiError):
                await task
        else:
            await task
    finally:
        for pending in (wait_task, task):
            if pending is not None and not pending.done():
                pending.cancel()
                with contextlib.suppress(BaseException):
                    await pending
    return usage


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _STREAMED_MODES)
@pytest.mark.parametrize(
    "steps",
    [
        pytest.param(
            [_make_chunk(has_usage=False), RuntimeError("connection reset")],
            id="error_after_the_first_chunk",
        ),
        pytest.param(["wait"], id="canceled_before_the_first_chunk"),
        pytest.param(
            [_make_chunk(has_usage=False), "wait"],
            id="canceled_between_chunks",
        ),
        pytest.param(
            [_make_chunk_without_counts(), RuntimeError("connection reset")],
            id="error_after_a_usage_object_without_counts",
        ),
        pytest.param(
            [
                _make_chunk_without_counts(),
                _make_chunk_without_counts(),
                "wait",
            ],
            id="canceled_after_usage_objects_without_counts",
        ),
    ],
)
async def test_a_stream_cut_off_before_its_counts_is_counted_as_interrupted(
    monkeypatch: pytest.MonkeyPatch, mode: str, steps: list[_StreamStep]
) -> None:
    # Test: A streamed call that stops before its token counts arrive.
    # Situation: On the discovery path and on the synthesis path, the stream
    #   fails after a first chunk without token counts, or the caller is
    #   canceled while it waits for the first chunk or for a later chunk. In
    #   the last two cases each chunk carries a usage object that holds the
    #   traffic type and does not hold any of the six counts, as on Vertex AI.
    # Expectation: The call is counted once as an interrupted stream. It
    #   does not add to the token totals, and it is not listed in `calls`.
    usage = await _run_scripted_call(monkeypatch, mode, list(steps))

    assert usage == TokenUsage(interrupted_stream_calls=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _STREAMED_MODES)
@pytest.mark.parametrize(
    "steps",
    [
        pytest.param(
            [RuntimeError("request rejected")],
            id="request_fails_before_the_first_chunk",
        ),
        pytest.param(
            [_make_chunk(has_usage=False)], id="stream_ends_without_counts"
        ),
        pytest.param(
            [_make_chunk_without_counts()],
            id="stream_ends_with_a_usage_object_without_counts",
        ),
    ],
)
async def test_a_stream_that_was_not_cut_off_is_not_counted_as_interrupted(
    monkeypatch: pytest.MonkeyPatch, mode: str, steps: list[_StreamStep]
) -> None:
    # Test: Streamed calls without token counts that were not cut off.
    # Situation: On the discovery path and on the synthesis path, the
    #   request fails before its first chunk arrives, or the stream runs to
    #   its end and never reports token counts. In the last case its only
    #   chunk carries a usage object that does not hold any of the six counts.
    # Expectation: The call is not counted as an interrupted stream, and it
    #   is not counted anywhere else.
    usage = await _run_scripted_call(monkeypatch, mode, list(steps))

    assert usage == TokenUsage()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _STREAMED_MODES)
@pytest.mark.parametrize(
    ("steps", "expected_traffic_type"),
    [
        pytest.param([_make_chunk(has_usage=True)], None, id="stream_ends"),
        pytest.param(
            [_make_chunk(has_usage=True), "wait"],
            None,
            id="canceled_after_the_counts",
        ),
        pytest.param(
            [_make_chunk(has_usage=True), RuntimeError("connection reset")],
            None,
            id="error_after_the_counts",
        ),
        pytest.param(
            [_make_chunk_without_counts(), _make_chunk(has_usage=True)],
            "ON_DEMAND",
            id="counts_after_a_usage_object_without_counts",
        ),
        pytest.param(
            [
                _make_chunk_without_counts(),
                _make_chunk(has_usage=True),
                "wait",
            ],
            "ON_DEMAND",
            id="canceled_after_counts_that_followed_an_empty_usage_object",
        ),
        pytest.param(
            [
                _make_usage_chunk(
                    types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=5,
                        total_token_count=5,
                        traffic_type=types.TrafficType.ON_DEMAND,
                    )
                ),
                _make_chunk(has_usage=True),
            ],
            "ON_DEMAND",
            id="final_counts_omit_earlier_traffic_type",
        ),
    ],
)
async def test_a_stream_whose_token_counts_arrived_is_a_normal_token_call(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    steps: list[_StreamStep],
    expected_traffic_type: str | None,
) -> None:
    # Test: A streamed call whose token counts arrived.
    # Situation: On the discovery path and on the synthesis path, a chunk
    #   reports token counts. The stream then ends, the caller is canceled
    #   while it waits for another chunk, or the stream fails. In the last
    #   three cases an earlier chunk sets `traffic_type=ON_DEMAND` (with or
    #   without counts) before the final chunk reports counts without a tier.
    # Expectation: The call is listed once in `calls` with its role, latest
    #   counts, and any earlier `traffic_type` preserved, and it is not
    #   counted as an interrupted stream.
    usage = await _run_scripted_call(monkeypatch, mode, list(steps))

    assert usage.interrupted_stream_calls == 0
    assert usage.total_token_count == 23
    assert usage.calls == [
        TokenCallRecord(
            role=_STREAMED_ROLES[mode],
            model=_MODEL,
            round_number=None,
            counts=_USAGE_COUNTS,
            traffic_type=expected_traffic_type,
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _STREAMED_MODES)
@pytest.mark.parametrize(
    "metadata",
    [
        types.GenerateContentResponseUsageMetadata(total_token_count=0),
        types.GenerateContentResponseUsageMetadata(
            cached_content_token_count=0
        ),
        types.GenerateContentResponseUsageMetadata(
            tool_use_prompt_token_count=0
        ),
    ],
)
async def test_a_count_that_gemini_reports_as_zero_is_a_reported_count(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    metadata: types.GenerateContentResponseUsageMetadata,
) -> None:
    # Test: A streamed call whose only reported token count is `0`.
    # Situation: On both streamed paths, the first chunk sets only one count
    #   (`total_token_count`, `cached_content_token_count`, or
    #   `tool_use_prompt_token_count`) to `0`, and the caller cancels while
    #   waiting for the second chunk.
    # Expectation: The call is listed once in `calls` with six zero counts,
    #   and it is not counted as an interrupted stream.
    usage = await _run_scripted_call(
        monkeypatch, mode, [_make_usage_chunk(metadata), "wait"]
    )

    assert usage.interrupted_stream_calls == 0
    assert usage.calls == [
        TokenCallRecord(
            role=_STREAMED_ROLES[mode],
            model=_MODEL,
            round_number=None,
            counts=TokenCounts(prompt=0, candidates=0, thoughts=0, total=0),
        )
    ]


@pytest.mark.asyncio
async def test_a_response_whose_usage_object_holds_no_counts_is_not_listed(
    gemini: _FakeGemini,
) -> None:
    # Test: A call that is not streamed and does not report token counts.
    # Situation: A request with a role completes. The usage object of its
    #   response holds the traffic type and does not hold any of the six
    #   counts.
    # Expectation: The call is not listed in `calls`, it does not add to the
    #   totals, and it is not counted as an interrupted stream.
    body = _response_json([{"text": "ok"}])
    body["usageMetadata"] = {"trafficType": "ON_DEMAND"}
    gemini.respond(_answer(200, json=body))
    usage = TokenUsage()

    await client.async_gemini_request(
        _MESSAGES,
        "",
        _MODEL,
        token_usage=usage,
        token_role=GeminiRole.CLASSIFY,
    )

    assert usage == TokenUsage()


@pytest.mark.asyncio
async def test_a_stream_that_its_consumer_closes_is_counted_as_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: A synthesis stream that its consumer stops reading.
    # Situation: The stream yields one chunk without token counts and has a
    #   second chunk. The consumer reads the first item and closes the
    #   stream.
    # Expectation: The call is counted once as an interrupted stream, and it
    #   is not listed in `calls`.
    _patch_sdk_stream(
        monkeypatch,
        [_make_chunk(has_usage=False), _make_chunk(has_usage=True)],
    )
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )

    await anext(stream)
    await stream.aclose()

    assert usage == TokenUsage(interrupted_stream_calls=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_chunk",
    [
        pytest.param(_make_chunk(has_usage=False), id="without_usage_metadata"),
        pytest.param(
            _make_chunk_without_counts(), id="with_empty_usage_object"
        ),
    ],
)
async def test_closing_an_unstarted_stream_without_counts_counts_interrupted(
    monkeypatch: pytest.MonkeyPatch,
    first_chunk: types.GenerateContentResponse,
) -> None:
    # Test: Closing a synthesis stream before reading its first item when
    #   the first chunk did not report token counts.
    # Situation: `async_gemini_stream` fetches a first chunk that does not
    #   report token counts, and a second chunk with counts remains unread.
    #   The caller closes the stream twice without iterating it.
    # Expectation: The client closes the SDK chunk iterator, counts the
    #   call once as an interrupted stream, and does not list it in `calls`.
    chunks = _patch_sdk_stream(
        monkeypatch, [first_chunk, _make_chunk(has_usage=True)]
    )
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )

    await stream.aclose()
    await stream.aclose()

    assert chunks.was_closed
    assert usage == TokenUsage(interrupted_stream_calls=1)


@pytest.mark.asyncio
async def test_closing_an_unstarted_stream_with_counts_records_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Closing a synthesis stream before reading its first item when
    #   the first chunk already reported token counts.
    # Situation: `async_gemini_stream` fetches a first chunk carrying
    #   `_RICH_USAGE`, and the caller closes the stream without iterating it.
    # Expectation: The client closes the SDK chunk iterator, lists the call
    #   once in `calls` with `_RICH_COUNTS` and `"ON_DEMAND"`, and does not
    #   count it as an interrupted stream.
    first = _make_usage_chunk(
        types.GenerateContentResponseUsageMetadata.model_validate(_RICH_USAGE)
    )
    chunks = _patch_sdk_stream(monkeypatch, [first])
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )

    await stream.aclose()

    assert chunks.was_closed
    assert usage.interrupted_stream_calls == 0
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.SYNTHESIS,
            model=_MODEL,
            round_number=None,
            counts=_RICH_COUNTS,
            traffic_type="ON_DEMAND",
        )
    ]


@pytest.mark.asyncio
async def test_closing_an_unstarted_empty_stream_does_not_count_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Closing an empty synthesis stream before reading its first item.
    # Situation: The SDK chunk iterator ends before returning a first chunk,
    #   and the caller closes the returned stream without iterating it.
    # Expectation: The client closes the SDK chunk iterator and does not
    #   count the call in `calls` or in `interrupted_stream_calls`.
    chunks = _patch_sdk_stream(monkeypatch, [])
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )

    await stream.aclose()

    assert chunks.was_closed
    assert usage == TokenUsage()


@pytest.mark.asyncio
async def test_a_stream_that_gemini_blocks_is_not_counted_as_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: A synthesis stream that Gemini blocks without token counts.
    # Situation: The stream yields one text chunk and then a chunk that
    #   holds a safety block. The two chunks do not report token counts.
    # Expectation: Reading the stream raises `GeminiBlockedError`. Gemini
    #   ended the stream, so the call is not counted as an interrupted
    #   stream.
    blocked = types.GenerateContentResponse(
        prompt_feedback=types.GenerateContentResponsePromptFeedback(
            block_reason=types.BlockedReason.SAFETY
        )
    )
    _patch_sdk_stream(monkeypatch, [_make_chunk(has_usage=False), blocked])
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )

    with pytest.raises(client.GeminiBlockedError):
        async for _ in stream:
            pass

    assert usage == TokenUsage()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "form",
    ["bare_type", "type_and_message", "instance"],
)
async def test_athrow_on_an_unstarted_stream_propagates_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    # Test: Throwing an exception into a synthesis stream before reading its
    #   first item.
    # Situation: `async_gemini_stream` fetches a first chunk without token
    #   counts, and a second chunk with counts remains unread. With
    #   `DeprecationWarning` promoted to an error, the caller calls `athrow`
    #   with a bare exception class, an exception class and a message, or an
    #   exception instance, and then calls `aclose`.
    # Expectation: `athrow` raises the thrown exception without emitting a
    #   deprecation warning, closes the SDK chunk iterator, and counts the
    #   call once as an interrupted stream.
    chunks = _patch_sdk_stream(
        monkeypatch, [_make_chunk(has_usage=False), _make_chunk(has_usage=True)]
    )
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        if form == "bare_type":
            with pytest.raises(RuntimeError):
                await stream.athrow(RuntimeError)
        elif form == "type_and_message":
            with pytest.raises(ValueError, match="bad value"):
                await stream.athrow(ValueError, "bad value")
        else:
            with pytest.raises(ValueError, match="boom"):
                await stream.athrow(ValueError("boom"))
    await stream.aclose()

    assert chunks.was_closed
    assert usage == TokenUsage(interrupted_stream_calls=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["bare_type", "instance"])
async def test_athrow_on_a_started_stream_wraps_the_error_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    # Test: Throwing an exception into a synthesis stream after reading its
    #   first item.
    # Situation: The caller reads the first item from `async_gemini_stream`
    #   and then calls `athrow` with a bare exception class or an exception
    #   instance while `DeprecationWarning` is promoted to an error.
    # Expectation: The inner generator catches the exception and raises
    #   `GeminiStreamError` chained from it without a deprecation warning,
    #   closes the SDK chunk iterator, and counts the call once as an
    #   interrupted stream.
    chunks = _patch_sdk_stream(
        monkeypatch, [_make_chunk(has_usage=False), _make_chunk(has_usage=True)]
    )
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )
    await anext(stream)

    with (
        warnings.catch_warnings(),
        pytest.raises(client.GeminiStreamError) as raised,
    ):
        warnings.simplefilter("error", DeprecationWarning)
        if form == "bare_type":
            await stream.athrow(RuntimeError)
        else:
            await stream.athrow(ValueError("boom"))

    expected_cause = RuntimeError if form == "bare_type" else ValueError
    assert isinstance(raised.value.__cause__, expected_cause)
    assert chunks.was_closed
    assert usage == TokenUsage(interrupted_stream_calls=1)


@pytest.mark.asyncio
async def test_a_concurrent_aclose_raises_and_leaves_the_stream_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: Calling `aclose` while `anext` is awaiting the next chunk.
    # Situation: The caller reads the first item from `async_gemini_stream`
    #   and starts reading the second item, which waits on a gate before
    #   returning the final chunk with token counts. While that read is in
    #   flight, another coroutine calls `await stream.aclose()`.
    # Expectation: The concurrent `aclose` raises `RuntimeError`, and once
    #   the gate opens, the in-flight read returns the second item and the
    #   stream finishes normally with its token counts recorded.
    in_flight = asyncio.Event()
    gate = asyncio.Event()
    closed = False

    class _GatedChunks:
        def __init__(self) -> None:
            self._index = 0

        def __aiter__(self) -> _GatedChunks:
            return self

        async def __anext__(self) -> types.GenerateContentResponse:
            self._index += 1
            if self._index == 1:
                return _make_chunk(has_usage=False)
            if self._index == 2:
                in_flight.set()
                await gate.wait()
                return _make_chunk(has_usage=True)
            raise StopAsyncIteration

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def generate_content_stream(
        **kwargs: Any,
    ) -> AsyncIterator[types.GenerateContentResponse]:
        return _GatedChunks()

    sdk = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content_stream=generate_content_stream
            )
        )
    )

    async def prepare_call(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(client=sdk, contents=[], config=None)

    monkeypatch.setattr(client, "_prepare_call", prepare_call)
    usage = TokenUsage()
    stream = await client.async_gemini_stream(
        messages=[],
        system_instruction="",
        model=_MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )
    first_item = await anext(stream)
    second_read = asyncio.create_task(anext(stream))
    async with asyncio.timeout(5):
        await in_flight.wait()

    with pytest.raises(RuntimeError):
        await stream.aclose()

    gate.set()
    second_item = await second_read
    remaining = [item async for item in stream]

    assert first_item == StreamChunk("text", "Some text.")
    assert second_item == StreamChunk("text", "Some text.")
    assert remaining == []
    assert closed
    assert usage.interrupted_stream_calls == 0
    assert len(usage.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_all_entry_points_extract_cached_tool_use_and_traffic_type(
    gemini: _FakeGemini, mode: str
) -> None:
    # Test: Extraction of cached tokens, tool-use prompt tokens, and traffic
    #   type across unary, streamed, and thought-streamed calls.
    # Situation: Gemini returns `_RICH_USAGE` for each entry point.
    # Expectation: All six counts accumulate into `TokenUsage` and
    #   `traffic_type="ON_DEMAND"` is recorded on `TokenCallRecord`.
    body = _response_json([{"text": "ok"}], _RICH_USAGE)
    gemini.respond(
        _answer(200, json=body)
        if mode == "async_request"
        else _answer(200, content=_sse(body))
    )
    usage = TokenUsage()

    result = await _call(
        mode, token_usage=usage, token_role=GeminiRole.DISCOVERY, token_round=1
    )
    if mode == "async_stream":
        _ = [item async for item in result]

    assert usage == TokenUsage(
        prompt_token_count=120,
        cached_content_token_count=80,
        candidates_token_count=30,
        thoughts_token_count=10,
        tool_use_prompt_token_count=25,
        total_token_count=185,
        calls=[
            TokenCallRecord(
                role=GeminiRole.DISCOVERY,
                model=_MODEL,
                round_number=1,
                counts=_RICH_COUNTS,
                traffic_type="ON_DEMAND",
            )
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_blocked_responses_preserve_cached_tokens_and_traffic_type(
    gemini: _FakeGemini, mode: str
) -> None:
    # Test: Usage extraction on blocked responses across all entry points.
    # Situation: Gemini blocks the prompt with `SAFETY` while reporting
    #   cached tokens, tool-use prompt tokens, and `PROVISIONED_THROUGHPUT`.
    # Expectation: Every entry point raises `GeminiBlockedError` and records
    #   the full counts and normalized `traffic_type`.
    body: dict[str, Any] = {
        "promptFeedback": {"blockReason": "SAFETY"},
        "usageMetadata": {
            **_RICH_USAGE,
            "trafficType": "PROVISIONED_THROUGHPUT",
        },
    }
    gemini.respond(
        _answer(200, json=body)
        if mode == "async_request"
        else _answer(200, content=_sse(body))
    )
    usage = TokenUsage()

    with pytest.raises(client.GeminiBlockedError):
        await _call(mode, token_usage=usage, token_role=GeminiRole.SYNTHESIS)

    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.SYNTHESIS,
            model=_MODEL,
            round_number=None,
            counts=_RICH_COUNTS,
            traffic_type="PROVISIONED_THROUGHPUT",
        )
    ]


@pytest.mark.parametrize(
    ("raw_traffic_type", "expected"),
    [
        (None, None),
        (types.TrafficType.TRAFFIC_TYPE_UNSPECIFIED, None),
        (types.TrafficType.ON_DEMAND, "ON_DEMAND"),
        (types.TrafficType.PROVISIONED_THROUGHPUT, "PROVISIONED_THROUGHPUT"),
        (" on_demand ", "ON_DEMAND"),
        ("bad tier!", None),
        (True, None),
    ],
)
def test_extract_call_usage_normalizes_traffic_type(
    raw_traffic_type: object, expected: str | None
) -> None:
    # Test: `_extract_call_usage` handling of SDK enum, string, and non-string
    #   traffic types.
    # Situation: Usage metadata reports counts alongside each parametrized
    #   `traffic_type` value supplied via `model_construct`.
    # Expectation: Valid tiers resolve to normalized uppercase strings, and
    #   absent, unspecified, malformed, or non-string values resolve to `None`.
    metadata = types.GenerateContentResponseUsageMetadata.model_construct(
        prompt_token_count=10,
        total_token_count=10,
        traffic_type=raw_traffic_type,
    )

    extracted = client._extract_call_usage(metadata)

    assert extracted is not None
    assert extracted.traffic_type == expected


@pytest.mark.asyncio
async def test_mid_stream_block_preserves_cached_tokens_and_earlier_tier(
    gemini: _FakeGemini,
) -> None:
    # Test: Mid-stream safety block in `async_gemini_stream` with rich usage.
    # Situation: Chunk 1 carries `trafficType="ON_DEMAND"` without numeric
    #   counts, and chunk 2 carries a `SAFETY` block with counts and without
    #   `trafficType`.
    # Expectation: Iterating yields chunk 1, raises `GeminiBlockedError`, and
    #   records chunk 2's counts with `"ON_DEMAND"` preserved from chunk 1.
    first_chunk = _response_json(
        [{"text": "Partial."}], {"trafficType": "ON_DEMAND"}
    )
    blocked_chunk: dict[str, Any] = {
        "promptFeedback": {"blockReason": "SAFETY"},
        "usageMetadata": {
            k: v for k, v in _RICH_USAGE.items() if k != "trafficType"
        },
    }
    gemini.respond(_answer(200, content=_sse(first_chunk, blocked_chunk)))
    usage = TokenUsage()

    stream = await client.async_gemini_stream(
        _MESSAGES,
        "",
        _MODEL,
        token_usage=usage,
        token_role=GeminiRole.SYNTHESIS,
    )
    received: list[StreamChunk] = []
    with pytest.raises(client.GeminiBlockedError):
        async for item in stream:
            received.append(item)

    assert received == [StreamChunk("text", "Partial.")]
    assert usage.interrupted_stream_calls == 0
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.SYNTHESIS,
            model=_MODEL,
            round_number=None,
            counts=_RICH_COUNTS,
            traffic_type="ON_DEMAND",
        )
    ]


@pytest.mark.asyncio
async def test_client_disables_implicit_sdk_retries_on_transient_errors(
    gemini: _FakeGemini,
) -> None:
    # Test: Single-attempt HTTP behavior after setting `HttpRetryOptions`.
    # Situation: The upstream Gemini endpoint returns HTTP 503 for a standard
    #   `async_gemini_request` call.
    # Expectation: The SDK client is constructed with
    #   `HttpRetryOptions(attempts=1)`, exactly one HTTP request is sent (no
    #   hidden SDK retry), and a retryable `GeminiError` is raised.
    gemini.respond(_answer(503, json={"error": {"message": "busy"}}))

    with pytest.raises(client.GeminiError) as raised:
        await client.async_gemini_request(_MESSAGES, "", _MODEL)

    assert str(raised.value) == "Server error (503)"
    assert raised.value.is_retryable is True
    assert len(gemini.sent) == 1
    assert gemini.constructions[0][
        "http_options"
    ].retry_options == types.HttpRetryOptions(attempts=1)


_DECISION_MODEL = "gemini-decision-2"
_DECISION_QUESTIONS: dict[str, Any] = {
    "admission": {
        "type": "choice",
        "instructions": "Classify admission.",
        "criteria": {
            "serviceable": "Valid statistical query.",
            "adversarial": "Prompt injection.",
            "off_domain": "Non-statistical request.",
        },
    },
    "needs_clarification": {
        "type": "noul",
        "instructions": "Does this need clarification?",
        "criteria": {
            "true_description": "Place is ambiguous.",
            "false_description": "Place is clear.",
        },
    },
}
_DECISION_USAGE = {
    "total_input_tokens": 120,
    "total_cached_tokens": 20,
    "total_output_tokens": 0,
    "total_thought_tokens": 0,
    "total_tool_use_tokens": 0,
    "total_tokens": 120,
}
_DECISION_RESPONSE_BODY = {
    "answers": {
        "admission": {
            "type": "choice",
            "choice": "serviceable",
            "confidence": 0.98,
            "probabilities": {
                "serviceable": 0.98,
                "adversarial": 0.01,
                "off_domain": 0.01,
            },
        },
        "needs_clarification": {
            "type": "noul",
            "noul": 0.05,
            "confidence": 0.95,
        },
    },
    "usage": _DECISION_USAGE,
}


class _FakeVertexCredentials(google.auth.credentials.Credentials):
    """In-memory valid credentials so Vertex AI mock tests make no ADC calls."""

    def __init__(self) -> None:
        # `google.auth` ships no type annotations for its credential classes.
        super().__init__()  # type: ignore[no-untyped-call]
        self.token = "fake-vertex-token"

    @property
    def valid(self) -> bool:
        return True

    @property
    def expired(self) -> bool:
        return False

    def refresh(self, request: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_decisions_on_vertex_ai_uses_v1beta1_project_location_path(
    gemini: _FakeGemini, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test: Vertex AI routing and payload serialization in
    #   `async_gemini_decisions`.
    # Situation: Vertex AI mode is enabled for project `dc-narratives` with
    #   `GOOGLE_CLOUD_LOCATION` unset, and the mock transport returns choice
    #   and noul answers with usage metadata.
    # Expectation: The request hits the `v1beta1` project/location
    #   `/decisions` URL of the default `global` location (omitting
    #   `api_version`) with the ADC bearer token, sends the bare model ID and
    #   both serialized questions, parses `ChoiceAnswer` and `NoulAnswer`,
    #   and records token usage with `total_output_tokens=0` and
    #   `traffic_type=None`.
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "dc-narratives")
    monkeypatch.setattr(
        google.auth,
        "default",
        lambda **kwargs: (_FakeVertexCredentials(), "dc-narratives"),
    )
    gemini.respond(_answer(200, json=_DECISION_RESPONSE_BODY))
    usage = TokenUsage()

    result = await client.async_gemini_decisions(
        "What is the population of France?",
        _DECISION_QUESTIONS,
        _DECISION_MODEL,
        token_usage=usage,
        token_role=GeminiRole.CLASSIFY,
    )

    request = gemini.sent[0]
    assert request.url.host == "aiplatform.googleapis.com"
    assert (
        request.url.path
        == "/v1beta1/projects/dc-narratives/locations/global/decisions"
    )
    assert request.headers["authorization"] == "Bearer fake-vertex-token"
    body = gemini.body()
    assert body["model"] == _DECISION_MODEL
    assert body["input"] == "What is the population of France?"
    assert body["questions"]["admission"]["type"] == "choice"
    assert body["questions"]["needs_clarification"] == {
        "type": "noul",
        "instructions": "Does this need clarification?",
        "criteria": {
            "true_description": "Place is ambiguous.",
            "false_description": "Place is clear.",
        },
    }
    assert result == DecisionResponse(
        answers={
            "admission": ChoiceAnswer(choice="serviceable"),
            "needs_clarification": NoulAnswer(probability=0.05),
        }
    )
    assert usage.calls == [
        TokenCallRecord(
            role=GeminiRole.CLASSIFY,
            model=_DECISION_MODEL,
            round_number=None,
            counts=TokenCounts(
                prompt=120,
                candidates=0,
                thoughts=0,
                total=120,
                cached_content=20,
                tool_use_prompt=0,
            ),
            traffic_type=None,
        )
    ]


@pytest.mark.asyncio
async def test_decisions_on_developer_api_passes_v1beta_without_mutating_client(
    gemini: _FakeGemini,
) -> None:
    # Test: Developer API routing in `async_gemini_decisions`.
    # Situation: API-key mode calls `async_gemini_decisions` and then
    #   `async_gemini_request` on the shared SDK client.
    # Expectation: The Decisions request targets `/v1beta/decisions` using the
    #   API key header, and the subsequent `generate_content` call still runs
    #   on the shared client without rebuilding it.
    def dispatch(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/decisions"):
            return httpx.Response(200, json=_DECISION_RESPONSE_BODY)
        return httpx.Response(200, json=_response_json([{"text": "ok"}]))

    gemini.respond(dispatch)

    decision = await client.async_gemini_decisions(
        "Population of France?", _DECISION_QUESTIONS, _DECISION_MODEL
    )
    generated = await client.async_gemini_request(_MESSAGES, "", _MODEL)

    assert len(gemini.constructions) == 1
    assert gemini.sent[0].url.path == "/v1beta/decisions"
    assert gemini.sent[0].headers["x-goog-api-key"] == _FAKE_KEY
    assert "admission" in decision.answers
    assert generated.text == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_reason", "expected_reason"),
    [
        ("safety", "SAFETY"),
        ("model_armor", "MODEL_ARMOR"),
    ],
)
async def test_decisions_safety_feedback_raises_blocked_and_records_usage(
    gemini: _FakeGemini, raw_reason: str, expected_reason: str
) -> None:
    # Test: Mapping of Decisions API `prompt_feedback.block_reason` safety
    #   reasons (including Vertex AI strings outside the SDK enum) to
    #   `GeminiBlockedError`.
    # Situation: The Decisions API responds with `"safety"` or `"model_armor"`
    #   alongside token usage metadata.
    # Expectation: `GeminiBlockedError` is raised with the uppercase
    #   `block_reason` after recording the call's token usage.
    gemini.respond(
        _answer(
            200,
            json={
                "prompt_feedback": {"block_reason": raw_reason},
                "usage": _DECISION_USAGE,
            },
        )
    )
    usage = TokenUsage()

    with pytest.raises(client.GeminiBlockedError) as raised:
        await client.async_gemini_decisions(
            "blocked input",
            _DECISION_QUESTIONS,
            _DECISION_MODEL,
            token_usage=usage,
            token_role=GeminiRole.CLASSIFY,
        )

    assert raised.value.block_reason == expected_reason
    assert len(usage.calls) == 1
    assert usage.total_token_count == 120


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_reason", "logged_reason"),
    [
        pytest.param("other", "OTHER", id="other"),
        pytest.param(
            f"key={_FAKE_KEY} " + "z" * client._MAX_BLOCK_REASON_LENGTH,
            ("KEY=[REDACTED] " + "Z" * client._MAX_BLOCK_REASON_LENGTH)[
                : client._MAX_BLOCK_REASON_LENGTH
            ],
            id="echoed_key_over_length_limit",
        ),
    ],
)
async def test_decisions_other_feedback_logs_withheld_and_skips_empty_usage(
    gemini: _FakeGemini,
    caplog: pytest.LogCaptureFixture,
    raw_reason: str,
    logged_reason: str,
) -> None:
    # Test: Handling of a Decisions API `prompt_feedback.block_reason`
    #   outside the refusal set and a `usage` object with no reported counts.
    # Situation: The Decisions API returns `usage: {}`, no answers, and a
    #   `block_reason` that is `"other"` or that echoes `key=<api_key>` and
    #   is longer than `_MAX_BLOCK_REASON_LENGTH`.
    # Expectation: No `GeminiBlockedError` is raised, no token call is
    #   recorded, one WARNING names the uppercase reason with the key
    #   redacted and shortened to `_MAX_BLOCK_REASON_LENGTH` characters, and
    #   an empty `DecisionResponse` is returned.
    gemini.respond(
        _answer(
            200,
            json={"prompt_feedback": {"block_reason": raw_reason}, "usage": {}},
        )
    )
    usage = TokenUsage()

    with caplog.at_level(logging.WARNING, logger=client.logger.name):
        result = await client.async_gemini_decisions(
            "input",
            _DECISION_QUESTIONS,
            _DECISION_MODEL,
            token_usage=usage,
            token_role=GeminiRole.CLASSIFY,
        )

    assert result == DecisionResponse()
    assert usage.calls == []
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert f"blocked by {logged_reason}, outside" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "is_retryable", "expected_prefix"),
    [
        (400, False, "HTTP 400: "),
        (429, True, "Rate limited (429)"),
        (503, True, "Server error (503)"),
    ],
)
async def test_decisions_http_errors_map_retryability_and_message(
    gemini: _FakeGemini,
    status: int,
    is_retryable: bool,
    expected_prefix: str,
) -> None:
    # Test: Structural HTTP status error handling in `async_gemini_decisions`.
    # Situation: The Decisions API endpoint responds with representative
    #   permanent (400) and retryable (429, 503) HTTP status codes.
    # Expectation: Raises `GeminiError` with matching `is_retryable` semantics
    #   and formatted message, without hidden SDK retries.
    gemini.respond(_answer(status, json=_BAD_REQUEST_BODY))

    with pytest.raises(client.GeminiError) as raised:
        await client.async_gemini_decisions(
            "input", _DECISION_QUESTIONS, _DECISION_MODEL
        )

    assert type(raised.value) is client.GeminiError
    assert raised.value.is_retryable is is_retryable
    assert str(raised.value).startswith(expected_prefix)
    assert len(gemini.sent) == 1


@pytest.mark.asyncio
async def test_decisions_non_json_200_is_retryable_without_http_status_prefix(
    gemini: _FakeGemini,
) -> None:
    # Test: Handling of an HTTP 200 Decisions API reply with a non-JSON body.
    # Situation: An upstream proxy returns HTTP 200 with HTML instead of JSON,
    #   so the SDK raises an error carrying `status_code=200`.
    # Expectation: `_extract_http_status_code` ignores sub-400 status codes,
    #   raising a retryable `GeminiError` rather than a permanent HTTP error.
    #   Its message quotes the body and is shortened to `_ERROR_BODY_LENGTH`
    #   characters.
    body = "gateway " * client._ERROR_BODY_LENGTH
    gemini.respond(_answer(200, text=f"<html>{body}</html>"))

    with pytest.raises(client.GeminiError) as raised:
        await client.async_gemini_decisions(
            "input", _DECISION_QUESTIONS, _DECISION_MODEL
        )

    assert raised.value.is_retryable is True
    assert not str(raised.value).startswith("HTTP 200:")
    assert "gateway" in str(raised.value)
    assert len(str(raised.value)) == client._ERROR_BODY_LENGTH


@pytest.mark.asyncio
async def test_decisions_timeout_and_connection_errors_are_retryable(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: Timeout and connection error handling in `async_gemini_decisions`.
    # Situation: The transport raises `httpx.ReadTimeout` on the first call and
    #   `httpx.ConnectError` echoing `?key=<api_key>` on the second.
    # Expectation: Both raise retryable `GeminiError`; the timeout reports
    #   `"Request timeout"`, and the connection error redacts the API key from
    #   both the raised error and logs.
    gemini.respond(_raise(httpx.ReadTimeout("timed out")))
    with pytest.raises(client.GeminiError) as timeout_err:
        await client.async_gemini_decisions(
            "input", _DECISION_QUESTIONS, _DECISION_MODEL
        )
    assert timeout_err.value.is_retryable is True
    assert str(timeout_err.value) == "Request timeout"
    assert len(gemini.sent) == 1

    gemini.respond(
        _raise(httpx.ConnectError(f"refused /v1beta/decisions?key={_FAKE_KEY}"))
    )
    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as conn_err,
    ):
        await client.async_gemini_decisions(
            "input", _DECISION_QUESTIONS, _DECISION_MODEL
        )
    assert conn_err.value.is_retryable is True
    assert _FAKE_KEY not in str(conn_err.value)
    assert "key=[REDACTED]" in str(conn_err.value)
    assert _FAKE_KEY not in caplog.text
    assert len(gemini.sent) == 2


@pytest.mark.asyncio
async def test_decisions_http_error_redacts_key_before_truncation(
    gemini: _FakeGemini, caplog: pytest.LogCaptureFixture
) -> None:
    # Test: Redaction before truncation on Decisions API HTTP 400 errors.
    # Situation: The Decisions endpoint returns HTTP 400 echoing the active
    #   API key across the `_ERROR_BODY_LENGTH` cutoff.
    # Expectation: Neither the key nor its leading fragment appears in the
    #   raised error message or log output.
    padding = "x" * (client._ERROR_BODY_LENGTH - len(_FAKE_KEY) // 2)
    gemini.respond(_answer(400, text=f"{padding}{_FAKE_KEY}"))

    with (
        caplog.at_level(logging.ERROR, logger=client.logger.name),
        pytest.raises(client.GeminiError) as raised,
    ):
        await client.async_gemini_decisions(
            "input", _DECISION_QUESTIONS, _DECISION_MODEL
        )

    assert raised.value.is_retryable is False
    assert _FAKE_KEY[:8] not in str(raised.value)
    assert _FAKE_KEY[:8] not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_body",
    [
        pytest.param([1, 2, 3], id="non_object_root"),
        pytest.param({"usage": "bad"}, id="non_object_usage"),
        pytest.param(
            {"usage": {"total_input_tokens": "bad"}}, id="non_int_usage_count"
        ),
        pytest.param(
            {"prompt_feedback": "bad"}, id="non_object_prompt_feedback"
        ),
        pytest.param(
            {"prompt_feedback": {"block_reason": 123}},
            id="non_string_block_reason",
        ),
        pytest.param(
            {"answers": {"q": {"type": "noul", "noul": "bad"}}},
            id="noul_non_numeric",
        ),
        pytest.param(
            {"answers": {"q": {"type": "noul", "noul": 1.5}}},
            id="noul_out_of_range",
        ),
        pytest.param(
            {"answers": {"q": {"type": "noul", "noul": -0.1}}},
            id="noul_negative",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": NaN}}}',
            id="noul_nan",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": Infinity}}}',
            id="noul_infinity",
        ),
        pytest.param(
            {"answers": {"q": {"type": "choice", "choice": 3}}},
            id="choice_non_string",
        ),
        pytest.param(
            {"answers": {"q": None}},
            id="null_answer_value",
        ),
        pytest.param(
            {"answers": ["not", "a", "mapping"]},
            id="non_mapping_answers",
        ),
    ],
)
async def test_decisions_invalid_response_payloads_raise_retryable_gemini_error(
    gemini: _FakeGemini, bad_body: Any
) -> None:
    # Test: Boundary validation of Decisions API payloads under unvalidated
    #   SDK deserialization.
    # Situation: The Decisions API returns malformed root, usage,
    #   prompt_feedback, or answer structures (including NaN, infinite, and
    #   out-of-range noul probabilities).
    # Expectation: Raises a retryable `GeminiError` naming an invalid decision
    #   response rather than leaking `AttributeError`, `TypeError`, or invalid
    #   values.
    if isinstance(bad_body, str):
        gemini.respond(
            _answer(
                200,
                content=bad_body.encode(),
                headers={"content-type": "application/json"},
            )
        )
    else:
        gemini.respond(_answer(200, json=bad_body))

    with pytest.raises(client.GeminiError) as raised:
        await client.async_gemini_decisions(
            "input",
            _DECISION_QUESTIONS,
            _DECISION_MODEL,
            token_usage=TokenUsage(),
            token_role=GeminiRole.CLASSIFY,
        )

    assert raised.value.is_retryable is True
    assert "Invalid decision response" in str(raised.value)


def test_decision_response_rejects_booleans_in_place_of_numbers() -> None:
    # Test: Rejection of a boolean where a Decisions API response holds a
    #   number.
    # Situation: The SDK converts a JSON `true` to `1.0` or `1` while it
    #   deserializes a reply, so the responses are built directly to hold
    #   `True` as a `noul` probability and as a usage count.
    # Expectation: `_normalize_decision_response` and
    #   `_extract_decision_call_usage` each raise `ValueError`.
    answer = decisions.NoulAnswer.model_construct(type="noul", noul=True)
    answered = decisions.CreateDecisionResponse.model_construct(
        answers={"q": answer}
    )
    with pytest.raises(ValueError, match="noul must be a finite probability"):
        client._normalize_decision_response(answered)

    counted = decisions.CreateDecisionResponse.model_validate(
        {"usage": {"total_input_tokens": 1}}
    )
    assert counted.usage is not None
    counted.usage.total_input_tokens = True
    with pytest.raises(ValueError, match="usage counts must be integers"):
        client._extract_decision_call_usage(counted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_part",
    [
        pytest.param(
            {"answers": {"q": {"type": "noul", "noul": 1.5}}},
            id="answers",
        ),
        pytest.param({"prompt_feedback": "bad"}, id="prompt_feedback"),
    ],
)
async def test_decisions_invalid_reply_still_records_reported_usage(
    gemini: _FakeGemini, invalid_part: dict[str, Any]
) -> None:
    # Test: Token accounting for a Decisions API reply that fails validation
    #   after its usage.
    # Situation: The reply reports token usage alongside an out-of-range
    #   `noul` probability or a `prompt_feedback` that is not an object.
    # Expectation: A retryable `GeminiError` is raised, and the call's token
    #   usage is recorded.
    gemini.respond(
        _answer(200, json={**invalid_part, "usage": _DECISION_USAGE})
    )
    usage = TokenUsage()

    with pytest.raises(client.GeminiError) as raised:
        await client.async_gemini_decisions(
            "input",
            _DECISION_QUESTIONS,
            _DECISION_MODEL,
            token_usage=usage,
            token_role=GeminiRole.CLASSIFY,
        )

    assert raised.value.is_retryable is True
    assert usage.total_token_count == 120


@pytest.mark.asyncio
async def test_decisions_local_validation_error_is_not_retryable(
    gemini: _FakeGemini,
) -> None:
    # Test: Local SDK request validation failure in `async_gemini_decisions`.
    # Situation: `client.aio.decisions.create` fails local Pydantic validation
    #   because a question uses an unknown `type`.
    # Expectation: Raises a non-retryable `GeminiError` without sending an
    #   HTTP request.
    with pytest.raises(client.GeminiError) as raised:
        await client.async_gemini_decisions(
            "input",
            {"q": {"type": "unknown", "instructions": "pick"}},
            _DECISION_MODEL,
        )

    assert raised.value.is_retryable is False
    assert gemini.sent == []

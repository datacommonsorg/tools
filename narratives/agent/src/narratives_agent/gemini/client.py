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
"""Gemini model client built on the official `google-genai` SDK.

The client authenticates in one of two modes. When
`GOOGLE_GENAI_USE_VERTEXAI` is true it calls Vertex AI with Application
Default Credentials against `GOOGLE_CLOUD_PROJECT` and
`GOOGLE_CLOUD_LOCATION`; otherwise it calls the Gemini Developer API with the
key that `get_gemini_api_key()` resolves.

Every Gemini operation is asynchronous and shares the code that builds
requests, parses responses, counts tokens, and reports errors:
`async_gemini_request`, `async_gemini_stream`,
`async_gemini_request_with_thought_streaming`, and `async_gemini_decisions`.
Each accepts an optional `TokenUsage` to which the call's token counts are
added, for the turn's telemetry record. A streamed call that stops before its
end and before its token counts arrive is counted on the `TokenUsage` as an
interrupted call.

Every function reduces the SDK's response to a `GeminiResponse`, a
`DecisionResponse`, or a stream of `StreamChunk` values in the case of
`async_gemini_stream`, so the code in `workflows/` (the agent loop) reads
answer text, function calls, and decision answers as attributes and never
handles an SDK object. A `GeminiResponse` is also accepted back as a message,
so that a tool loop can replay the model's turn, including the thought
signature of each function call, by appending the response to the
conversation it sends next.

Failures are raised as `GeminiError` or one of its subclasses:

- If the prompt or candidate output is blocked by Gemini safety filters or by
  Vertex AI Model Armor floor settings (`promptFeedback.blockReason` or a
  safety `candidates[0].finishReason`), the function raises
  `GeminiBlockedError`, whose `block_reason` lets the caller end the turn as
  `refused` rather than `error`. Output that preceded the block is discarded.
  A `promptFeedback.blockReason` outside that set (for example `OTHER`) is
  not a refusal: the function logs it and returns the empty reply.
- If the request fails before Gemini returns any output, the function raises
  `GeminiError`.
- If a streamed response fails after iteration has started, the generator
  returned by `async_gemini_stream` raises `GeminiStreamError`; a block that
  arrives after that point raises `GeminiBlockedError` from the generator.
- Every `GeminiError` carries `is_retryable`, which is False only for a
  failure known to be permanent (an HTTP 4xx rejection other than 408, 429,
  and 499, missing credentials, an invalid request, or a safety block); every
  other failure is retryable.

Every failure is logged once by this module, and the API key is removed from
both the log message and the exception message.
"""

import asyncio
import copy
import logging
import math
import re
import threading
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from enum import Enum
from http import HTTPStatus
from types import TracebackType
from typing import Any, NamedTuple, overload

import httpx
from google import genai
from google.genai import decisions, errors, types
from pydantic import BaseModel, ValidationError

from narratives_agent.config import get_gemini_api_key, render_prompt
from narratives_agent.config_model import GeminiRole
from narratives_agent.gemini.response import (
    ChoiceAnswer,
    DecisionAnswer,
    DecisionResponse,
    FunctionCall,
    GeminiResponse,
    NoulAnswer,
    StreamChunk,
)
from narratives_agent.settings import get_settings
from narratives_agent.telemetry import (
    TokenCounts,
    TokenUsage,
    normalize_traffic_type,
)

logger = logging.getLogger(__name__)

# Name both Secret Manager and config.json so the error message is actionable
# in both deployed and local environments.
_NO_KEY_ERROR = (
    "No Gemini API key configured: set GEMINI_API_KEY_SECRET, or "
    "gemini.api_key in the agent config for local development"
)

_NO_PROJECT_ERROR = (
    "Vertex AI mode is enabled by GOOGLE_GENAI_USE_VERTEXAI, but the "
    "GOOGLE_CLOUD_PROJECT environment variable is not set"
)

# `promptFeedback.blockReason` values that represent an input content-policy or
# Model Armor refusal:
# - `SAFETY`: Prompt exceeded a Gemini harm-category safety threshold.
# - `PROHIBITED_CONTENT`: Prompt matched Google's non-configurable
#   prohibited-content policy.
# - `BLOCKLIST`: Prompt contains a term from Gemini's Google-maintained
#   terminology blocklist; customer-defined term policies are a Vertex AI
#   Model Armor feature and are reported as `MODEL_ARMOR`.
# - `MODEL_ARMOR`: Prompt was blocked by Vertex AI Model Armor inspection
#   (Vertex AI only).
# - `JAILBREAK`: Prompt was flagged by Vertex AI's jailbreak detector (Vertex
#   AI only).
_BLOCKED_REASONS = frozenset(
    {
        types.BlockedReason.SAFETY,
        types.BlockedReason.PROHIBITED_CONTENT,
        types.BlockedReason.BLOCKLIST,
        types.BlockedReason.MODEL_ARMOR,
        types.BlockedReason.JAILBREAK,
    }
)

# Candidate `finishReason` values indicating that Gemini halted generation on a
# safety, prohibited-content, terminology-blocklist, sensitive-PII, or Model
# Armor filter after the input prompt passed `promptFeedback` screening.
# `RECITATION` is excluded because verbatim training-data recitation on model
# output is a generation failure rather than an unsafe request.
_BLOCKED_FINISH_REASONS = frozenset(
    {
        types.FinishReason.SAFETY,
        types.FinishReason.PROHIBITED_CONTENT,
        types.FinishReason.BLOCKLIST,
        types.FinishReason.SPII,
        types.FinishReason.MODEL_ARMOR,
    }
)

# Decisions API `prompt_feedback.block_reason` values (normalized to uppercase)
# that represent an input content-policy or Model Armor refusal. `MODEL_ARMOR`
# and `JAILBREAK` cover Vertex AI strings outside the SDK's current enum.
_DECISION_BLOCKED_REASONS = frozenset(
    {
        "SAFETY",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "IMAGE_SAFETY",
        "MODEL_ARMOR",
        "JAILBREAK",
    }
)

# The Decisions API requires `v1beta` on the Gemini Developer API (whose
# client defaults to `v1`). On Vertex AI, `api_version` is omitted so the SDK
# uses its default `v1beta1/projects/{project}/locations/{location}` path.
_DECISION_DEVELOPER_API_VERSION = "v1beta"

# Upper bound on a single Gemini call, including a full streamed response.
# `HttpOptions.timeout` is in milliseconds.
_REQUEST_TIMEOUT_MS = 300_000  # 5 minutes

# All Gemini calls share one SDK client so that they reuse open TLS
# connections instead of opening a new one for each call. The keep-alive pool
# is larger than the number of calls an instance makes at the same time,
# so no connection is discarded under load.
_CONNECTION_LIMITS = httpx.Limits(max_keepalive_connections=64)

# Maximum characters of a failure description, which can quote an upstream
# error body, in the raised error's message and the log message.
_ERROR_BODY_LENGTH = 500

# Maximum characters of an unrecognized Decisions API `block_reason` written
# to warning logs.
_MAX_BLOCK_REASON_LENGTH = 64

# Redact `key=...` query parameters from upstream error bodies so API keys
# echoed by intermediate proxies or frontends are never logged or streamed to
# the browser.
_CREDENTIAL_PATTERN = re.compile(r"\bkey=[^&\s\"'<>]*", re.IGNORECASE)
_REDACTED = "[REDACTED]"
_CREDENTIAL_REPLACEMENT = f"key={_REDACTED}"

type Message = GeminiResponse | types.Content | dict[str, Any]
type ResponseSchema = type[BaseModel] | dict[str, Any]


class _ClientKey(NamedTuple):
    """The credential inputs that select a cached SDK client."""

    # Whether to call Vertex AI with Application Default Credentials (`True`)
    # or the Gemini Developer API with `api_key` (`False`).
    use_vertexai: bool
    # GCP project ID for Vertex AI calls; empty in API-key mode.
    project: str = ""
    # GCP location for Vertex AI calls (for example, `"global"`); empty in
    # API-key mode.
    location: str = ""
    # Resolved raw Gemini API key (already read from Secret Manager or
    # `config.json` by `get_gemini_api_key()`); empty in Vertex AI mode.
    api_key: str = ""


_client_lock = threading.Lock()
_cached_client: tuple[_ClientKey, genai.Client] | None = None


# Bounds of the HTTP client-error range, `[400, 500)`, and the server-error
# range, `[500, 600)`.
_HTTP_CLIENT_ERROR_MIN = HTTPStatus.BAD_REQUEST
_HTTP_SERVER_ERROR_MIN = HTTPStatus.INTERNAL_SERVER_ERROR
_HTTP_SERVER_ERROR_MAX = 600
# Client-error statuses that can succeed when sent again: a request that timed
# out at the server, a rate-limited request, and a canceled request (499,
# which Google APIs report for `CANCELLED`).
_RETRYABLE_CLIENT_ERRORS = frozenset(
    {HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS, 499}
)


class GeminiError(Exception):
    """Raised when a Gemini call fails.

    The message is the redacted description of the failure that this module
    logs. It never carries a credential, but it may quote an upstream error
    body, so callers send the user a fixed message rather than this one.

    Attributes:
        is_retryable: False only when the failure is known to be permanent:
            Gemini rejected the request with an HTTP 4xx other than 408, 429,
            and 499, credentials are not configured, the request could not be
            built, or Gemini blocked the request on a safety rule
            (`GeminiBlockedError`). Every other failure is retryable.
    """

    def __init__(self, message: str, *, is_retryable: bool) -> None:
        super().__init__(message)
        self.is_retryable = is_retryable


class GeminiBlockedError(GeminiError):
    """Raised when Gemini blocks the prompt or the candidate on a safety rule.

    `block_reason` holds the SDK enum name (`SAFETY`, `IMAGE_SAFETY`,
    `PROHIBITED_CONTENT`, `BLOCKLIST`, `SPII`, `MODEL_ARMOR`, or `JAILBREAK`)
    so callers can map any blocked call to a `refused` turn with reason
    `safety_blocked`.
    """

    def __init__(self, block_reason: str) -> None:
        super().__init__(
            f"Gemini request blocked by {block_reason}", is_retryable=False
        )
        self.block_reason = block_reason


class GeminiStreamError(GeminiError):
    """Raised by a stream generator when the stream fails after its first chunk.

    `async_gemini_stream` raises `GeminiError` itself for a request that
    fails before its first chunk; this subclass marks a failure that arrives
    once the caller is already iterating, so part of the response may have
    been consumed.
    """


def reset_client() -> None:
    """Discards the cached SDK client so the next call builds a new one."""
    global _cached_client
    with _client_lock:
        _cached_client = None


def _build_client(key: _ClientKey) -> genai.Client:
    """Builds an SDK client for the given credential selection.

    Sets `retry_options` to a single attempt so the SDK does not apply hidden
    retries on resources that otherwise default to multiple attempts; callers
    manage retries explicitly under their own timeout budgets.
    """
    http_options = types.HttpOptions(
        timeout=_REQUEST_TIMEOUT_MS,
        client_args={"limits": _CONNECTION_LIMITS},
        async_client_args={"limits": _CONNECTION_LIMITS},
        retry_options=types.HttpRetryOptions(attempts=1),
    )
    if key.use_vertexai:
        return genai.Client(
            vertexai=True,
            project=key.project,
            location=key.location,
            http_options=http_options,
        )
    return genai.Client(
        vertexai=False, api_key=key.api_key, http_options=http_options
    )


async def _get_client(model: str) -> genai.Client:
    """Returns the shared SDK client.

    The client is rebuilt only when the credential selection changes, so its
    connection pools survive across calls. In API-key mode the key is
    resolved in a worker thread, because a cold cache makes a blocking
    Secret Manager request that would otherwise stall the event loop.

    Args:
        model: The model the caller is about to request; named in the log
            line when credentials are absent.

    Raises:
        GeminiError: If the Vertex AI project or the Gemini API key is not
            configured.
    """
    global _cached_client
    settings = get_settings()
    if settings.google_genai_use_vertexai:
        if not settings.google_cloud_project:
            raise GeminiError(
                _report_failure(_NO_PROJECT_ERROR, model), is_retryable=False
            )
        key = _ClientKey(
            use_vertexai=True,
            project=settings.google_cloud_project,
            location=settings.google_cloud_location,
        )
    else:
        api_key = await asyncio.to_thread(get_gemini_api_key)
        if not api_key:
            raise GeminiError(
                _report_failure(_NO_KEY_ERROR, model), is_retryable=False
            )
        key = _ClientKey(use_vertexai=False, api_key=api_key)

    with _client_lock:
        if _cached_client is None or _cached_client[0] != key:
            # The replaced client is not closed here, because a call in another
            # thread may still be using it. `genai.Client` closes its
            # connection pools when the last reference to it is dropped.
            _cached_client = (key, _build_client(key))
        return _cached_client[1]


def _active_api_key() -> str:
    """Returns the API key of the cached client, or "" in Vertex AI mode."""
    with _client_lock:
        return _cached_client[0].api_key if _cached_client else ""


def _redact(text: str) -> str:
    """Returns `text` with every `key=...` credential replaced.

    The active API key is also replaced wherever it appears, because the SDK
    sends it in the `x-goog-api-key` header, which a proxy may echo in a form
    the `key=` pattern does not match.
    """
    redacted = _CREDENTIAL_PATTERN.sub(_CREDENTIAL_REPLACEMENT, text)
    api_key = _active_api_key()
    if api_key:
        redacted = redacted.replace(api_key, _REDACTED)
    return redacted


def _extract_http_status_code(error: Exception) -> int | None:
    """Returns the HTTP error status code carried by a `google-genai` error.

    Handles both `google.genai.errors.APIError` (`.code`) and exceptions from
    the SDK's generated resources (`.status_code`) structurally without
    importing private SDK modules. Only 4xx/5xx status codes are returned.
    """
    if isinstance(error, errors.APIError):
        return error.code
    if type(error).__module__.startswith("google.genai."):
        status_code = getattr(error, "status_code", None)
        if (
            isinstance(status_code, int)
            and status_code >= _HTTP_CLIENT_ERROR_MIN
        ):
            return status_code
    return None


def _is_timeout_error(error: Exception) -> bool:
    """Reports whether `error` is a timeout or wraps one as its cause."""
    return isinstance(error, (httpx.TimeoutException, TimeoutError)) or (
        isinstance(error.__cause__, (httpx.TimeoutException, TimeoutError))
    )


def _is_retryable_error(error: Exception) -> bool:
    """Reports whether a failed Gemini request can succeed when sent again.

    A local Pydantic `ValidationError` (unbuildable request) or a rejection
    that Gemini reports with an HTTP 4xx other than 408, 429, and 499 (a
    canceled request) is permanent, such as an invalid model or a bad API
    key. Every other failure, including network errors, timeouts, and
    credential refresh failures, is retryable, so an unrecognized failure
    offers a retry.
    """
    if isinstance(error, ValidationError):
        return False
    code = _extract_http_status_code(error)
    if code is None:
        return True
    if code in _RETRYABLE_CLIENT_ERRORS:
        return True
    return not (_HTTP_CLIENT_ERROR_MIN <= code < _HTTP_SERVER_ERROR_MIN)


def _describe_error(error: Exception) -> str:
    """Returns the caller-facing message for a failed Gemini call."""
    code = _extract_http_status_code(error)
    if code is not None:
        if code == HTTPStatus.TOO_MANY_REQUESTS:
            return "Rate limited (429)"
        if _HTTP_SERVER_ERROR_MIN <= code < _HTTP_SERVER_ERROR_MAX:
            return f"Server error ({code})"
        return f"HTTP {code}: {error}"
    if _is_timeout_error(error):
        return "Request timeout"
    if isinstance(error, ValidationError):
        # str(error) quotes the invalid input, which can be user message text,
        # so report only where validation failed.
        locations = [
            ".".join(str(step) for step in detail["loc"])
            for detail in error.errors()
        ]
        return (
            f"Invalid Gemini request: {error.error_count()} validation "
            f"error(s) at {locations}"
        )
    return str(error)


def _report_failure(error: str, model: str) -> str:
    """Logs a failed Gemini call with credentials redacted.

    Returns:
        The redacted message, shortened to `_ERROR_BODY_LENGTH` characters,
        which the caller raises as the message of its `GeminiError`, so the
        log and the exception cannot diverge.
    """
    # Redact before truncating: a cut through the middle of an echoed key
    # would leave a partial key that no longer matches.
    redacted = _redact(error)[:_ERROR_BODY_LENGTH]
    logger.error("Gemini request to %s failed: %s", model, redacted)
    return redacted


def _block_reason(
    response: types.GenerateContentResponse | None,
) -> str | None:
    """Returns the blocked-reason name when `response` was prompt-blocked."""
    if response is None or response.prompt_feedback is None:
        return None
    reason = response.prompt_feedback.block_reason
    if reason in _BLOCKED_REASONS:
        return reason.name
    return None


def _candidate_block_reason(
    response: types.GenerateContentResponse | None,
) -> str | None:
    """Returns the safety finish-reason name when the candidate was blocked."""
    if response is None or not response.candidates:
        return None
    reason = response.candidates[0].finish_reason
    if reason in _BLOCKED_FINISH_REASONS:
        return reason.name
    return None


def _report_blocked(block_reason: str, model: str) -> GeminiBlockedError:
    """Logs a safety-blocked Gemini call and returns the error to raise."""
    logger.warning(
        "Gemini request to %s blocked by %s",
        model,
        block_reason,
    )
    return GeminiBlockedError(block_reason)


def _withheld_reason(
    response: types.GenerateContentResponse | None,
) -> str | None:
    """Returns a `promptFeedback.blockReason` outside `_BLOCKED_REASONS`."""
    if response is None or response.prompt_feedback is None:
        return None
    reason = response.prompt_feedback.block_reason
    if reason is None or reason in _BLOCKED_REASONS:
        return None
    return reason.name


def _report_withheld(block_reason: str, model: str) -> None:
    """Logs a reply withheld for a block reason outside the refusal set.

    Such a response carries no candidate and therefore no finish reason, so
    the block reason is the only record of why the reply is empty; the call
    still returns the empty reply rather than raising, because the reason is
    not an input-policy refusal.
    """
    logger.warning(
        "Gemini request to %s blocked by %s, outside the refusal set; the "
        "reply is empty",
        model,
        block_reason,
    )


def _model_turn(response: GeminiResponse) -> types.Content:
    """Rebuilds a response as the model turn of the next request.

    Each function call becomes one part that carries its thought signature,
    and the answer text, when there is any, follows as one text part.
    """
    parts = [
        types.Part(
            function_call=types.FunctionCall(name=call.name, args=call.args),
            thought_signature=call.thought_signature,
        )
        for call in response.function_calls
    ]
    if response.text:
        parts.append(types.Part(text=response.text))
    return types.Content(role="model", parts=parts)


def _normalize_messages(messages: Sequence[Message]) -> list[types.Content]:
    """Converts each message into an SDK `Content`.

    A `GeminiResponse` is rebuilt as a model turn, so that a tool loop can
    replay the model's turn, with the thought signatures Gemini 3 requires to
    continue it, by passing the response back as a message. A dict is
    validated as the REST-shaped `Content` it represents, and a `Content`
    passes through.
    """
    contents: list[types.Content] = []
    for message in messages:
        if isinstance(message, GeminiResponse):
            contents.append(_model_turn(message))
        elif isinstance(message, types.Content):
            contents.append(message)
        else:
            contents.append(types.Content.model_validate(message))
    return contents


def _normalize_tools(
    tools: Sequence[types.FunctionDeclaration] | None,
) -> types.ToolListUnion | None:
    """Wraps function declarations in a single SDK `Tool`."""
    if not tools:
        return None
    return [types.Tool(function_declarations=list(tools))]


def _thinking_config(
    thinking_level: types.ThinkingLevel | None, include_thoughts: bool
) -> types.ThinkingConfig | None:
    """Returns the thinking settings of a request, or `None` to send none.

    With no level and no thought summaries requested, the model keeps its
    own thinking settings; with summaries alone, it keeps its own level.
    `include_thoughts` is omitted rather than sent as `False`.
    """
    if thinking_level is None and not include_thoughts:
        return None
    return types.ThinkingConfig(
        thinking_level=thinking_level,
        include_thoughts=True if include_thoughts else None,
    )


def _build_config(
    system_instruction: str,
    tools: Sequence[types.FunctionDeclaration] | None,
    temperature: float,
    thinking_level: types.ThinkingLevel | None,
    response_schema: ResponseSchema | None,
    include_thoughts: bool,
) -> types.GenerateContentConfig:
    """Builds the `GenerateContentConfig` shared by every entry point."""
    return types.GenerateContentConfig(
        temperature=temperature,
        system_instruction=(
            render_prompt(system_instruction) if system_instruction else None
        ),
        tools=_normalize_tools(tools),
        thinking_config=_thinking_config(thinking_level, include_thoughts),
        response_mime_type=(
            "application/json" if response_schema is not None else None
        ),
        # The SDK rewrites a dict schema in place while converting it, so it
        # receives a copy and the caller's schema stays reusable.
        response_schema=(
            copy.deepcopy(response_schema)
            if isinstance(response_schema, dict)
            else response_schema
        ),
        # Tools are MCP function declarations executed by the workflows, not
        # Python callables, so the SDK must never try to run them itself.
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            disable=True
        ),
    )


@dataclass(frozen=True)
class _GeminiCall:
    """A validated request, ready to send."""

    client: genai.Client
    model: str
    contents: list[types.Content]
    config: types.GenerateContentConfig


async def _prepare_call(
    messages: Sequence[Message],
    system_instruction: str,
    model: str,
    tools: Sequence[types.FunctionDeclaration] | None,
    temperature: float,
    thinking_level: types.ThinkingLevel | None,
    response_schema: ResponseSchema | None,
    include_thoughts: bool,
) -> _GeminiCall:
    """Resolves the client and builds the request.

    Raises:
        GeminiError: If credentials are missing or the messages or schema do
            not validate.
    """
    client = await _get_client(model)
    try:
        contents = _normalize_messages(messages)
        config = _build_config(
            system_instruction,
            tools,
            temperature,
            thinking_level,
            response_schema,
            include_thoughts,
        )
    except Exception as error:
        # A request that cannot be built fails the same way when repeated.
        raise GeminiError(
            _report_failure(_describe_error(error), model), is_retryable=False
        ) from error
    return _GeminiCall(client, model, contents, config)


def _chunk_parts(response: types.GenerateContentResponse) -> list[types.Part]:
    """Returns the parts of a response's first candidate."""
    if not response.candidates:
        return []
    content = response.candidates[0].content
    if content is None or not content.parts:
        return []
    return list(content.parts)


def _finish_reason(response: types.GenerateContentResponse) -> str | None:
    """Returns the finish-reason name of the first candidate, if reported."""
    if not response.candidates:
        return None
    reason = response.candidates[0].finish_reason
    return reason.name if reason is not None else None


def _function_call(part: types.Part) -> FunctionCall | None:
    """Returns the function call a part carries, with its thought signature."""
    call = part.function_call
    if call is None:
        return None
    return FunctionCall(
        name=call.name or "",
        args=call.args or {},
        thought_signature=part.thought_signature,
    )


@dataclass(frozen=True)
class _CallUsage:
    """Holds the token counts and traffic tier extracted from one call."""

    counts: TokenCounts
    traffic_type: str | None = None


def _extract_traffic_type(
    usage: types.GenerateContentResponseUsageMetadata | None,
) -> str | None:
    """Extracts and normalizes the traffic tier from usage metadata."""
    if usage is None or usage.traffic_type is None:
        return None
    raw_value: object = (
        usage.traffic_type.value
        if isinstance(usage.traffic_type, Enum)
        else usage.traffic_type
    )
    if not isinstance(raw_value, str):
        return None
    return normalize_traffic_type(raw_value)


def _extract_token_counts(
    usage: types.GenerateContentResponseUsageMetadata | None,
) -> TokenCounts | None:
    """Returns token counts for a call, or `None` when it did not report any.

    On Vertex AI, every chunk of a stream before the last can carry a usage
    object with `traffic_type` and without any of the six numeric token counts.
    Such an object is not treated as a report. A count that Gemini reports as
    `0` counts as reported.
    """
    if usage is None:
        return None
    reported = (
        usage.prompt_token_count,
        usage.cached_content_token_count,
        usage.candidates_token_count,
        usage.thoughts_token_count,
        usage.tool_use_prompt_token_count,
        usage.total_token_count,
    )
    if all(count is None for count in reported):
        return None
    return TokenCounts(
        prompt=usage.prompt_token_count or 0,
        candidates=usage.candidates_token_count or 0,
        thoughts=usage.thoughts_token_count or 0,
        total=usage.total_token_count or 0,
        cached_content=usage.cached_content_token_count or 0,
        tool_use_prompt=usage.tool_use_prompt_token_count or 0,
    )


def _extract_call_usage(
    usage: types.GenerateContentResponseUsageMetadata | None,
) -> _CallUsage | None:
    """Returns token counts and traffic tier, or `None` without counts."""
    counts = _extract_token_counts(usage)
    if counts is None:
        return None
    return _CallUsage(
        counts=counts,
        traffic_type=_extract_traffic_type(usage),
    )


@dataclass
class _StreamUsage:
    """Tracks cumulative token counts and traffic tier across stream chunks.

    Preserves the latest normalized `traffic_type` seen on any chunk even when
    a subsequent chunk reports numeric counts without repeating `traffic_type`,
    while exposing a `_CallUsage` only after numeric token counts have arrived.
    """

    counts: TokenCounts | None = None
    traffic_type: str | None = None

    def update(
        self, usage: types.GenerateContentResponseUsageMetadata | None
    ) -> None:
        """Merges token counts and traffic tier from one streamed chunk."""
        tier = _extract_traffic_type(usage)
        if tier is not None:
            self.traffic_type = tier
        counts = _extract_token_counts(usage)
        if counts is not None:
            self.counts = counts

    def to_call_usage(self) -> _CallUsage | None:
        """Returns `_CallUsage` once numeric counts arrived, else `None`."""
        if self.counts is None:
            return None
        return _CallUsage(counts=self.counts, traffic_type=self.traffic_type)


def _normalize_response(
    response: types.GenerateContentResponse,
) -> GeminiResponse:
    """Reduces an SDK response to the fields the agent loop reads.

    Only the first candidate is read. A response without candidates, and a
    candidate whose content is missing or has no parts, both reduce to an
    empty reply. Thought parts contribute nothing to `text`.
    """
    text = ""
    function_calls: list[FunctionCall] = []
    for part in _chunk_parts(response):
        call = _function_call(part)
        if call is not None:
            function_calls.append(call)
        elif part.text and not part.thought:
            text += part.text
    return GeminiResponse(
        text=text,
        function_calls=tuple(function_calls),
        finish_reason=_finish_reason(response),
    )


def _record_usage(
    token_usage: TokenUsage | None,
    call_usage: _CallUsage | None,
    *,
    role: GeminiRole | None,
    model: str,
    round_number: int | None,
) -> None:
    """Adds one call's token usage to the turn's totals, if tracked."""
    if token_usage is not None and call_usage is not None:
        token_usage.add(
            call_usage.counts,
            role=role,
            model=model,
            round_number=round_number,
            traffic_type=call_usage.traffic_type,
        )


def _record_stream_usage(
    token_usage: TokenUsage | None,
    call_usage: _CallUsage | None,
    *,
    is_cut_off: bool,
    role: GeminiRole | None,
    model: str,
    round_number: int | None,
) -> None:
    """Records how one streamed call ended, if the turn tracks its usage.

    Gemini reports the token counts of a streamed call on its last chunk. A
    call whose counts arrived is recorded as any other call, including when
    it stopped afterward. A call that stopped before its end and before any
    counts arrived is counted as interrupted instead, because Gemini may
    bill it and the turn's totals cannot include it.

    Args:
        token_usage: The turn's totals, or `None` when the caller does not
            track usage.
        call_usage: The token counts and traffic type that the stream
            reported, or `None`.
        is_cut_off: Whether the call stopped before Gemini ended the stream.
        role: The role that the call ran in, or `None`.
        model: The model name of the call.
        round_number: The 1-based discovery round of the call, or `None`.
    """
    if token_usage is None:
        return
    if call_usage is None:
        if is_cut_off:
            token_usage.record_interrupted_stream()
        return
    token_usage.add(
        call_usage.counts,
        role=role,
        model=model,
        round_number=round_number,
        traffic_type=call_usage.traffic_type,
    )


@dataclass
class _TextStream:
    """Turns streamed chunks into `StreamChunk` items.

    Answer text is always emitted; thought summaries are emitted only with
    `include_thoughts`.
    """

    include_thoughts: bool
    usage: _StreamUsage = field(default_factory=_StreamUsage)

    def items(self, chunk: types.GenerateContentResponse) -> list[StreamChunk]:
        """Returns the items to emit for one chunk."""
        # Token counts arrive on the final chunk (cumulative for this call);
        # merge each chunk to keep the latest counts and traffic tier.
        self.usage.update(chunk.usage_metadata)
        items: list[StreamChunk] = []
        for part in _chunk_parts(chunk):
            if not part.text:
                continue
            if part.thought:
                if self.include_thoughts:
                    items.append(StreamChunk("thought", part.text))
            else:
                items.append(StreamChunk("text", part.text))
        return items


@dataclass
class _ThoughtStreamCollector:
    """Assembles a complete response from chunks, forwarding thoughts."""

    thought_callback: Callable[[str], None] | None
    text: str = ""
    function_calls: list[FunctionCall] = field(default_factory=list)
    usage: _StreamUsage = field(default_factory=_StreamUsage)
    block_reason: str | None = None
    withheld_reason: str | None = None
    finish_reason: str | None = None

    def add(self, chunk: types.GenerateContentResponse) -> None:
        """Accumulates one chunk and forwards any thought text."""
        self.usage.update(chunk.usage_metadata)
        self.block_reason = (
            _block_reason(chunk)
            or _candidate_block_reason(chunk)
            or self.block_reason
        )
        self.withheld_reason = _withheld_reason(chunk) or self.withheld_reason
        self.finish_reason = _finish_reason(chunk) or self.finish_reason
        for part in _chunk_parts(chunk):
            call = _function_call(part)
            if call is not None:
                self.function_calls.append(call)
            elif part.text:
                if part.thought:
                    if self.thought_callback:
                        self.thought_callback(part.text)
                else:
                    self.text += part.text

    def finish(self) -> GeminiResponse:
        """Returns the assembled response.

        A stream that produced neither a function call nor answer text is an
        empty reply; it keeps the finish reason the model reported so that
        the caller can log why the stream ended without output.
        """
        return GeminiResponse(
            text=self.text,
            function_calls=tuple(self.function_calls),
            finish_reason=self.finish_reason,
        )


async def _close_chunks(
    chunks: AsyncIterator[types.GenerateContentResponse] | None,
) -> None:
    """Closes the SDK's chunk iterator once the caller stops reading it.

    Closing the iterator explicitly releases its HTTP response as soon as
    reading stops, for example when the caller raises between chunks, rather
    than when the garbage collector finalizes the iterator.
    """
    close = getattr(chunks, "aclose", None)
    if close is not None:
        await close()


async def _async_iterate_stream(
    first: types.GenerateContentResponse | None,
    chunks: AsyncIterator[types.GenerateContentResponse],
    stream: _TextStream,
    model: str,
    token_usage: TokenUsage | None,
    *,
    token_role: GeminiRole | None = None,
    token_round: int | None = None,
) -> AsyncGenerator[StreamChunk]:
    """Yields items from a stream whose first chunk was already fetched.

    Token usage is recorded when the stream ends, whether it completes,
    fails, or is closed early by the consumer, so a canceled turn still
    accounts for the tokens that Gemini reported. A stream that fails, or
    that the consumer stops reading, before any token counts arrived is
    counted as an interrupted call. The SDK's chunk iterator is closed at
    the same point.

    Args:
        first: The already-fetched first response chunk, or `None`.
        chunks: Async iterator over subsequent response chunks.
        stream: Stream processor extracting text and tracking usage.
        model: Model name for error reporting and token attribution.
        token_usage: Optional `TokenUsage` accumulating turn token counts.
        token_role: The role that the call runs in, or `None` for a call
            that is not listed among the turn's token calls.
        token_round: Optional 1-based discovery round number.
    """
    # The call is cut off unless Gemini ends the stream. Gemini ends it when
    # the SDK's iterator is exhausted, and when it blocks the response.
    is_cut_off = True
    try:
        if first is not None:
            for item in stream.items(first):
                yield item
        async for chunk in chunks:
            block_reason = _block_reason(chunk) or _candidate_block_reason(
                chunk
            )
            if block_reason is not None:
                stream.usage.update(chunk.usage_metadata)
                is_cut_off = False
                raise _report_blocked(block_reason, model)
            withheld = _withheld_reason(chunk)
            if withheld is not None:
                _report_withheld(withheld, model)
            for item in stream.items(chunk):
                yield item
        is_cut_off = False
    except GeminiBlockedError:
        raise
    except Exception as error:
        raise GeminiStreamError(
            _report_failure(_describe_error(error), model),
            is_retryable=_is_retryable_error(error),
        ) from error
    finally:
        _record_stream_usage(
            token_usage,
            stream.usage.to_call_usage(),
            is_cut_off=is_cut_off,
            role=token_role,
            model=model,
            round_number=token_round,
        )
        await _close_chunks(chunks)


class _StartedStream(AsyncGenerator[StreamChunk]):
    """Wraps a stream generator whose SDK request is already in flight.

    `async_gemini_stream` opens the SDK stream and fetches its first chunk
    before returning. If the caller closes the returned generator before
    reading its first item, Python closes the unstarted inner generator
    without running its `finally` block. In that case, this wrapper runs
    `close_unstarted`, which records the call's usage and closes the SDK
    chunk iterator.
    """

    def __init__(
        self,
        inner: AsyncGenerator[StreamChunk],
        close_unstarted: Callable[[], Awaitable[None]],
    ) -> None:
        self._inner = inner
        self._close_unstarted = close_unstarted
        self._has_started = False
        self._is_closed = False

    async def asend(self, value: None) -> StreamChunk:
        """Advances the inner generator by one item."""
        if self._is_closed:
            raise StopAsyncIteration
        self._has_started = True
        return await self._inner.asend(value)

    @overload
    def athrow(
        self,
        typ: type[BaseException],
        val: BaseException | object = ...,
        tb: TracebackType | None = ...,
        /,
    ) -> Coroutine[Any, Any, StreamChunk]: ...

    @overload
    def athrow(
        self,
        typ: BaseException,
        val: None = ...,
        tb: TracebackType | None = ...,
        /,
    ) -> Coroutine[Any, Any, StreamChunk]: ...

    async def athrow(
        self,
        typ: type[BaseException] | BaseException,
        val: object = None,
        tb: TracebackType | None = None,
        /,
    ) -> StreamChunk:
        """Closes an unstarted stream if needed and forwards the exception."""
        if isinstance(typ, BaseException):
            exc = typ
        elif val is None:
            exc = typ()
        elif isinstance(val, BaseException):
            exc = val
        else:
            exc = typ(val)
        if tb is not None and exc.__traceback__ is not tb:
            exc = exc.with_traceback(tb)
        if not self._has_started and not self._is_closed:
            self._is_closed = True
            await self._close_unstarted()
        return await self._inner.athrow(exc)

    async def aclose(self) -> None:
        """Closes the stream and runs cleanup when iteration has not started."""
        if not self._has_started and not self._is_closed:
            self._is_closed = True
            try:
                await self._inner.aclose()
            finally:
                await self._close_unstarted()
            return
        await self._inner.aclose()
        self._is_closed = True


async def async_gemini_request(
    messages: Sequence[Message],
    system_instruction: str,
    model: str,
    tools: Sequence[types.FunctionDeclaration] | None = None,
    temperature: float = 0.3,
    thinking_level: types.ThinkingLevel | None = None,
    response_schema: ResponseSchema | None = None,
    token_usage: TokenUsage | None = None,
    *,
    token_role: GeminiRole | None = None,
    token_round: int | None = None,
) -> GeminiResponse:
    """Sends a request to Gemini without blocking the event loop.

    Args:
        messages: Conversation history as REST-shaped dicts, `Content`, or
            earlier `GeminiResponse` values replayed as model turns.
        system_instruction: System prompt, rendered with `render_prompt`.
        model: Model name, such as "gemini-3.8-flash".
        tools: Optional function declarations.
        temperature: Sampling temperature.
        thinking_level: Optional thinking level.
        response_schema: Optional Pydantic model or JSON schema for
            structured output.
        token_usage: Optional turn totals to which this call's token counts
            are added.
        token_role: The role that the call runs in, or `None` for a call
            that is not listed among the turn's token calls.
        token_round: Optional 1-based discovery round number.

    Returns:
        The first candidate as a `GeminiResponse`; an empty reply when the
        model returned no candidate or a candidate with no parts.

    Raises:
        GeminiBlockedError: If the prompt or the candidate was blocked. The
            call's token usage is recorded before the error is raised.
        GeminiError: If the request could not be built or failed.
    """
    call = await _prepare_call(
        messages,
        system_instruction,
        model,
        tools,
        temperature,
        thinking_level,
        response_schema,
        include_thoughts=False,
    )
    try:
        response = await call.client.aio.models.generate_content(
            model=model, contents=call.contents, config=call.config
        )
    except Exception as error:
        raise GeminiError(
            _report_failure(_describe_error(error), model),
            is_retryable=_is_retryable_error(error),
        ) from error
    _record_usage(
        token_usage,
        _extract_call_usage(response.usage_metadata),
        role=token_role,
        model=model,
        round_number=token_round,
    )
    block_reason = _block_reason(response) or _candidate_block_reason(response)
    if block_reason is not None:
        raise _report_blocked(block_reason, model)
    withheld = _withheld_reason(response)
    if withheld is not None:
        _report_withheld(withheld, model)
    return _normalize_response(response)


async def async_gemini_stream(
    messages: Sequence[Message],
    system_instruction: str,
    model: str,
    tools: Sequence[types.FunctionDeclaration] | None = None,
    temperature: float = 0.3,
    thinking_level: types.ThinkingLevel | None = None,
    response_schema: ResponseSchema | None = None,
    token_usage: TokenUsage | None = None,
    include_thoughts: bool = False,
    *,
    token_role: GeminiRole | None = None,
    token_round: int | None = None,
) -> AsyncGenerator[StreamChunk]:
    """Starts a streamed request to Gemini without blocking the event loop.

    The coroutine completes once the first chunk has arrived, so a request
    that fails outright or is blocked on its first chunk raises before the
    caller begins iterating.

    Args:
        messages: Conversation history as REST-shaped dicts, `Content`, or
            earlier `GeminiResponse` values replayed as model turns.
        system_instruction: System prompt, rendered with `render_prompt`.
        model: Model name, such as "gemini-3.8-flash".
        tools: Optional function declarations.
        temperature: Sampling temperature.
        thinking_level: Optional thinking level.
        response_schema: Optional Pydantic model or JSON schema for
            structured output.
        token_usage: Optional turn totals to which this call's token counts
            are added when the stream ends. A call that is canceled while it
            waits for its first chunk, or that stops later before any token
            counts arrive, is counted there as an interrupted call.
        include_thoughts: Whether to yield thought summaries as well as text.
        token_role: The role that the call runs in, or `None` for a call
            that is not listed among the turn's token calls.
        token_round: Optional 1-based discovery round number.

    Returns:
        An async generator yielding `StreamChunk` values: answer text with
        `kind == "text"`, and thought summaries with `kind == "thought"` when
        `include_thoughts` is set. During iteration it raises
        `GeminiStreamError` if the stream fails and `GeminiBlockedError` if a
        later chunk is blocked.

    Raises:
        GeminiBlockedError: If the request is blocked on its first chunk.
            The call's token usage is recorded before the error is raised.
        GeminiError: If the request could not be built or fails before its
            first chunk.
    """
    call = await _prepare_call(
        messages,
        system_instruction,
        model,
        tools,
        temperature,
        thinking_level,
        response_schema,
        include_thoughts=include_thoughts,
    )
    chunks: AsyncIterator[types.GenerateContentResponse] | None = None
    try:
        chunks = await call.client.aio.models.generate_content_stream(
            model=model, contents=call.contents, config=call.config
        )
        # The SDK sends the request when the first chunk is requested, so
        # fetch it here to report a failed or blocked request before iteration.
        first = await anext(chunks, None)
    except BaseException as error:
        if not isinstance(error, Exception):
            # The caller canceled the call, or stopped waiting for it, after
            # the request started. A request that fails before its first
            # chunk is an `Exception`, and it is not counted.
            _record_stream_usage(
                token_usage,
                None,
                is_cut_off=True,
                role=token_role,
                model=model,
                round_number=token_round,
            )
        await _close_chunks(chunks)
        if isinstance(error, Exception):
            raise GeminiError(
                _report_failure(_describe_error(error), model),
                is_retryable=_is_retryable_error(error),
            ) from error
        raise
    if first is not None:
        block_reason = _block_reason(first) or _candidate_block_reason(first)
        if block_reason is not None:
            _record_usage(
                token_usage,
                _extract_call_usage(first.usage_metadata),
                role=token_role,
                model=model,
                round_number=token_round,
            )
            await _close_chunks(chunks)
            raise _report_blocked(block_reason, model)
        withheld = _withheld_reason(first)
        if withheld is not None:
            _report_withheld(withheld, model)

    async def close_unstarted() -> None:
        _record_stream_usage(
            token_usage,
            _extract_call_usage(first.usage_metadata)
            if first is not None
            else None,
            is_cut_off=first is not None,
            role=token_role,
            model=model,
            round_number=token_round,
        )
        await _close_chunks(chunks)

    return _StartedStream(
        _async_iterate_stream(
            first,
            chunks,
            _TextStream(include_thoughts=include_thoughts),
            model,
            token_usage,
            token_role=token_role,
            token_round=token_round,
        ),
        close_unstarted,
    )


async def async_gemini_request_with_thought_streaming(
    messages: Sequence[Message],
    system_instruction: str,
    model: str,
    tools: Sequence[types.FunctionDeclaration] | None = None,
    temperature: float = 0.3,
    thinking_level: types.ThinkingLevel | None = None,
    response_schema: ResponseSchema | None = None,
    token_usage: TokenUsage | None = None,
    thought_callback: Callable[[str], None] | None = None,
    *,
    token_role: GeminiRole | None = None,
    token_round: int | None = None,
) -> GeminiResponse:
    """Streams a request without blocking, forwarding thoughts as they arrive.

    Thought summaries reach `thought_callback` while the response streams,
    which shortens time to first output, and the complete response is still
    returned for tool-call processing.

    Args:
        messages: Conversation history as REST-shaped dicts, `Content`, or
            earlier `GeminiResponse` values replayed as model turns.
        system_instruction: System prompt, rendered with `render_prompt`.
        model: Model name, such as "gemini-3.8-flash".
        tools: Optional function declarations.
        temperature: Sampling temperature.
        thinking_level: Optional thinking level.
        response_schema: Optional Pydantic model or JSON schema for
            structured output.
        token_usage: Optional turn totals to which this call's token counts
            are added. A call that is canceled, or that fails after its
            first chunk, before any token counts arrive is counted there as
            an interrupted call.
        thought_callback: Optional callable invoked with each thought chunk.
        token_role: The role that the call runs in, or `None` for a call
            that is not listed among the turn's token calls.
        token_round: Optional 1-based discovery round number.

    Returns:
        The complete response as a `GeminiResponse`, holding every function
        call of the stream and its accumulated answer text; an empty reply,
        with the last finish reason the stream reported, when it produced
        neither.

    Raises:
        GeminiBlockedError: If the prompt or the candidate was blocked at any
            point in the stream. Output that preceded the block is
            discarded, and the call's token usage is recorded before the
            error is raised.
        GeminiError: If the request could not be built or failed.
    """
    call = await _prepare_call(
        messages,
        system_instruction,
        model,
        tools,
        temperature,
        thinking_level,
        response_schema,
        include_thoughts=True,
    )
    collector = _ThoughtStreamCollector(thought_callback)
    chunks: AsyncIterator[types.GenerateContentResponse] | None = None
    # The call is cut off unless Gemini ends the stream, or the request fails
    # before its first chunk arrives.
    is_cut_off = True
    has_first_chunk = False
    try:
        chunks = await call.client.aio.models.generate_content_stream(
            model=model, contents=call.contents, config=call.config
        )
        async for chunk in chunks:
            has_first_chunk = True
            collector.add(chunk)
        is_cut_off = False
    except Exception as error:
        is_cut_off = has_first_chunk
        raise GeminiError(
            _report_failure(_describe_error(error), model),
            is_retryable=_is_retryable_error(error),
        ) from error
    finally:
        _record_stream_usage(
            token_usage,
            collector.usage.to_call_usage(),
            is_cut_off=is_cut_off,
            role=token_role,
            model=model,
            round_number=token_round,
        )
        await _close_chunks(chunks)
    if collector.block_reason is not None:
        # Text or function calls that arrived before the block were stopped
        # by the same filter, so they are discarded rather than returned as
        # a normal reply.
        raise _report_blocked(collector.block_reason, model)
    if collector.withheld_reason is not None:
        _report_withheld(collector.withheld_reason, model)
    return collector.finish()


def _extract_decision_call_usage(
    response: decisions.CreateDecisionResponse,
) -> _CallUsage | None:
    """Extracts token counts from a Decisions API response."""
    usage = response.usage
    if usage is None:
        return None
    if not isinstance(usage, BaseModel):
        raise ValueError("Decision response usage must be an object")
    reported = (
        usage.total_input_tokens,
        usage.total_cached_tokens,
        usage.total_output_tokens,
        usage.total_thought_tokens,
        usage.total_tool_use_tokens,
        usage.total_tokens,
    )
    if all(count is None for count in reported):
        return None
    if any(
        count is not None
        and (isinstance(count, bool) or not isinstance(count, int))
        for count in reported
    ):
        raise ValueError("Decision response usage counts must be integers")
    return _CallUsage(
        counts=TokenCounts(
            prompt=usage.total_input_tokens or 0,
            candidates=usage.total_output_tokens or 0,
            thoughts=usage.total_thought_tokens or 0,
            total=usage.total_tokens or 0,
            cached_content=usage.total_cached_tokens or 0,
            tool_use_prompt=usage.total_tool_use_tokens or 0,
        ),
        traffic_type=None,
    )


def _extract_decision_block_reason(
    response: decisions.CreateDecisionResponse,
) -> str | None:
    """Returns the uppercase block reason when prompt feedback set one."""
    feedback = response.prompt_feedback
    if feedback is None:
        return None
    if not isinstance(feedback, decisions.PromptFeedback):
        raise ValueError("Decision response prompt_feedback must be an object")
    raw_reason = feedback.block_reason
    if raw_reason is None:
        return None
    if not isinstance(raw_reason, str):
        raise ValueError(
            "Decision response prompt_feedback.block_reason must be a string"
        )
    normalized = _redact(raw_reason).strip().upper()
    return normalized or None


def _normalize_decision_response(
    response: decisions.CreateDecisionResponse,
) -> DecisionResponse:
    """Converts a Decisions API response into a typed `DecisionResponse`."""
    raw_answers = response.answers
    if raw_answers is None:
        return DecisionResponse()
    if not isinstance(raw_answers, Mapping):
        raise ValueError("Decision response answers must be a mapping")
    parsed: dict[str, DecisionAnswer] = {}
    for question_id, raw_answer in raw_answers.items():
        if isinstance(raw_answer, decisions.NoulAnswer):
            if (
                isinstance(raw_answer.noul, bool)
                or not isinstance(raw_answer.noul, (int, float))
                or not math.isfinite(raw_answer.noul)
                or not (0.0 <= raw_answer.noul <= 1.0)
            ):
                raise ValueError(
                    f"{question_id}.noul must be a finite probability in [0, 1]"
                )
            parsed[question_id] = NoulAnswer(probability=float(raw_answer.noul))
        elif isinstance(raw_answer, decisions.ChoiceAnswer):
            if not isinstance(raw_answer.choice, str):
                raise ValueError(f"{question_id}.choice must be a string")
            parsed[question_id] = ChoiceAnswer(choice=raw_answer.choice)
        else:
            answer_type = getattr(raw_answer, "type", type(raw_answer).__name__)
            raise ValueError(
                f"Unsupported decision answer type for {question_id!r}: "
                f"{answer_type!r}"
            )
    return DecisionResponse(answers=parsed)


async def async_gemini_decisions(
    input_text: str,
    questions: Mapping[str, Any],
    model: str,
    token_usage: TokenUsage | None = None,
    *,
    token_role: GeminiRole | None = None,
) -> DecisionResponse:
    """Sends a Decisions API request to Gemini without blocking the event loop.

    Args:
        input_text: Plain-text input evaluated against every question in
            parallel.
        questions: Mapping of question IDs to Decisions API question payloads.
        model: Decision model name, such as `"gemini-decision-2"`.
        token_usage: Optional turn totals to which this call's token counts
            are added.
        token_role: The role that the call runs in, or `None` for a call
            that is not listed among the turn's token calls.

    Returns:
        A `DecisionResponse` holding the validated answers, or an empty
        `DecisionResponse` when prompt feedback withheld the response for a
        reason outside `_DECISION_BLOCKED_REASONS`.

    Raises:
        GeminiBlockedError: If `prompt_feedback.block_reason` reports a
            safety, prohibited-content, blocklist, image-safety, Model Armor,
            or jailbreak block. Token usage is recorded before raising.
        GeminiError: If credentials are missing, the request fails, or the
            response carries malformed answer values.
    """
    client = await _get_client(model)
    api_version: str | None = (
        None if client.vertexai else _DECISION_DEVELOPER_API_VERSION
    )
    try:
        response = await client.aio.decisions.create(
            model=model,
            input=input_text,
            questions=dict(questions),
            api_version=api_version,
        )
    except Exception as error:
        raise GeminiError(
            _report_failure(_describe_error(error), model),
            is_retryable=_is_retryable_error(error),
        ) from error

    try:
        if not isinstance(response, decisions.CreateDecisionResponse):
            raise ValueError("Decision response must be an object")
        call_usage = _extract_decision_call_usage(response)
    except ValueError as error:
        raise GeminiError(
            _report_failure(f"Invalid decision response: {error}", model),
            is_retryable=True,
        ) from error

    # Usage is recorded before the rest of the reply is validated, so a
    # reply that reports token counts is counted even when it is rejected.
    _record_usage(
        token_usage,
        call_usage,
        role=token_role,
        model=model,
        round_number=None,
    )
    try:
        block_reason = _extract_decision_block_reason(response)
        if block_reason is None:
            return _normalize_decision_response(response)
    except ValueError as error:
        raise GeminiError(
            _report_failure(f"Invalid decision response: {error}", model),
            is_retryable=True,
        ) from error
    if block_reason in _DECISION_BLOCKED_REASONS:
        raise _report_blocked(block_reason, model)
    _report_withheld(block_reason[:_MAX_BLOCK_REASON_LENGTH], model)
    return DecisionResponse()

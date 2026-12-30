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
"""Runs the classify phase, the admission step of the agent loop.

Applies the deterministic regex pre-filter in `prefilter.py` to reject prompt
injections and exploit payloads before any external call, optionally screens
the query against Google Cloud Model Armor (`model_armor.py`), and then
classifies the query to refuse adversarial or off-domain queries, return a
clarification question, or admit the query with its analytical pattern.

Classification dispatches on `gemini.classify_model`:
- Models identified by `is_decision_model` (default `gemini-decision-2`) run
  four closed-set questions in parallel from the packaged
  `classify_decisions.json` contract through the Gemini Decisions API and
  draft a plain-text clarifying question with `GeminiRole.CLARIFICATION` only
  when a serviceable query needs disambiguation.
- Generative models run a structured `QueryClassification` call at temperature
  zero using the configured `classify` prompt.

When Model Armor does not return a complete result or the classifier does not
return a valid verdict, the phase raises `ScreeningUnavailableError` and the
turn ends without reaching discovery.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable
from dataclasses import dataclass
from enum import StrEnum

from pydantic import ValidationError

from narratives_agent.config import get_current_date
from narratives_agent.config_model import (
    AgentConfig,
    GeminiRole,
    RoleConfig,
    is_decision_model,
)
from narratives_agent.gemini.client import (
    GeminiBlockedError,
    GeminiError,
    async_gemini_decisions,
    async_gemini_request,
)
from narratives_agent.gemini.response import (
    ChoiceAnswer,
    DecisionResponse,
    NoulAnswer,
)
from narratives_agent.gemini.schemas import QueryClassification
from narratives_agent.model_armor import (
    ModelArmorUnavailableError,
    screen_user_prompt,
)
from narratives_agent.telemetry import ErrorType, TurnTelemetry
from narratives_agent.workflows.mcp_loop import MCP_HISTORY_RESPONSE_CHARS
from narratives_agent.workflows.messages import (
    GENERIC_CLARIFICATION_MESSAGE,
    OFF_DOMAIN_NAMED_SUBJECT,
    OFF_DOMAIN_TEMPLATE,
    OFF_DOMAIN_UNNAMED_SUBJECT,
    REFUSED_MESSAGE,
    SAFETY_REFUSED_MESSAGE,
)
from narratives_agent.workflows.prefilter import prefilter_match
from narratives_agent.workflows.prompt_contracts import load_decision_questions
from narratives_agent.workflows.transcript import (
    Transcript,
    format_decision_input,
    transcript_contents,
)

logger = logging.getLogger(__name__)


class RefusedReason(StrEnum):
    """Machine-readable reasons a turn ends in the `refused` terminal state."""

    ADVERSARIAL = "adversarial"
    OFF_DOMAIN = "off_domain"
    SAFETY_BLOCKED = "safety_blocked"


# Upper bound in seconds for one classification or clarification model call.
CLASSIFY_TIMEOUT_SECONDS = 10

# Maximum classification model calls in one turn. A failed attempt that a
# repeated call can fix is followed by one more attempt, without a delay.
_MAX_CLASSIFY_ATTEMPTS = 2

# Probability threshold at or above which `needs_clarification` triggers a
# clarifying question for a serviceable query on the Decisions API path.
CLARIFICATION_THRESHOLD = 0.5

# Maximum character length for the sanitized premise quoted in an off-domain
# refusal message.
MAX_PREMISE_CHARS = 80

# `_CURRENT_DATE_HEADER_TEMPLATE` is the server-authored line that opens the
# generative classify system instruction. It holds the date without a time,
# so the instruction changes once a day.
_CURRENT_DATE_HEADER_TEMPLATE = "**Current Date**: {current_date}\n\n"

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")

_CLARIFICATION_INSTRUCTION = (
    "You draft a single clarifying question for Data Commons, a public "
    "statistical data service. The user's request is serviceable but cannot "
    "be answered without one choice from the user (such as disambiguating a "
    "place name or specifying a missing place or metric). Write one direct, "
    "concise clarifying question in 1 to 2 sentences of plain text. Do not "
    "answer the user's question, do not add preamble, and do not use Markdown."
)


class TurnRefusedError(Exception):
    """Raised when a turn ends in the `refused` terminal state.

    `reason` is the machine-readable refusal reason recorded in telemetry, and
    the exception message is the user-safe notice sent to the browser.
    """

    def __init__(self, reason: RefusedReason, message: str) -> None:
        super().__init__(message)
        self.reason: RefusedReason = reason


class ScreeningUnavailableError(Exception):
    """Raised when the classify phase cannot screen the query.

    Model Armor did not return a complete result, or the classifier did not
    return a valid verdict. The message is an internal description of the
    failure and is not shown to the user.

    Attributes:
        error_type: Short machine-readable failure category for telemetry.
        is_retryable: False only when the failure is identified as
            permanent. Every other failure is retryable.
    """

    def __init__(
        self, error_type: ErrorType, message: str, *, is_retryable: bool
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.is_retryable = is_retryable


class _ClassifierAttemptError(Exception):
    """Raised when one classifier attempt does not return a valid verdict.

    Messages must stay static (never embedding user text or raw model output)
    because `_request_classification` logs them directly.

    Attributes:
        is_retryable: Whether a repeated request can succeed. False only
            when Gemini rejected the request permanently.
    """

    def __init__(self, message: str, *, is_retryable: bool) -> None:
        super().__init__(message)
        self.is_retryable = is_retryable


@dataclass(frozen=True)
class Clarification:
    """Represents a serviceable query that requires disambiguation first.

    `question` is streamed as the turn's response and signed into the
    transcript window so the user's follow-up reply carries context.
    """

    question: str
    classification: QueryClassification


@dataclass(frozen=True)
class Admitted:
    """Represents a query admitted into the discovery phase.

    `classification` is the classifier's verdict. Its pattern is recorded in
    telemetry and selects the pattern directive of the later phases.
    """

    classification: QueryClassification


def off_domain_message(premise: str) -> str:
    """Formats the off-domain refusal message with a sanitized premise.

    Control characters, newlines, and double quotes are stripped and the result
    is truncated to `MAX_PREMISE_CHARS`. When the sanitized premise is empty,
    the message names no topic.
    """
    plain = " ".join(_CONTROL_CHARS.sub(" ", premise).replace('"', "").split())
    plain = plain[:MAX_PREMISE_CHARS].strip()
    subject = (
        OFF_DOMAIN_NAMED_SUBJECT.format(premise=plain)
        if plain
        else OFF_DOMAIN_UNNAMED_SUBJECT
    )
    return OFF_DOMAIN_TEMPLATE.format(subject=subject)


def _compose_classify_instruction(prompt: str) -> str:
    """Returns the classify system instruction: the date line, then `prompt`.

    The date is the turn's pinned date (`get_current_date`). The date line
    opens the system instruction and `prompt` ends it, because a date line
    in the user message or a contract after `prompt` lowers the rate at
    which the classifier returns a clarification question for an ambiguous
    query.

    Args:
        prompt: The configured classify prompt.
    """
    header = _CURRENT_DATE_HEADER_TEMPLATE.format(
        current_date=get_current_date()
    )
    return f"{header}{prompt}"


async def _await_classifier_call[T](
    call: Awaitable[T], *, label: str = "Classifier"
) -> T:
    """Awaits a Stage 0 model call under `CLASSIFY_TIMEOUT_SECONDS`.

    Propagates `GeminiBlockedError` so the turn ends as `refused`, and maps
    timeouts and `GeminiError` to `_ClassifierAttemptError`.
    """
    try:
        async with asyncio.timeout(CLASSIFY_TIMEOUT_SECONDS):
            return await call
    except TimeoutError as error:
        raise _ClassifierAttemptError(
            f"{label} request timed out after "
            f"{CLASSIFY_TIMEOUT_SECONDS} seconds",
            is_retryable=True,
        ) from error
    except GeminiBlockedError:
        # Propagates to `run_turn`, which ends the turn as `refused`.
        raise
    except GeminiError as error:
        # The Gemini client has already logged the redacted upstream error.
        raise _ClassifierAttemptError(
            f"{label} request failed",
            is_retryable=error.is_retryable,
        ) from error


def _parse_decision_response(
    response: DecisionResponse,
) -> tuple[QueryClassification, bool]:
    """Validates a `DecisionResponse` through `QueryClassification`."""
    admission = response.answers.get("admission")
    clarification = response.answers.get("needs_clarification")
    pattern = response.answers.get("pattern")
    geographic_shape = response.answers.get("geographic_shape")
    if (
        not isinstance(admission, ChoiceAnswer)
        or not isinstance(clarification, NoulAnswer)
        or not isinstance(pattern, ChoiceAnswer)
        or not isinstance(geographic_shape, ChoiceAnswer)
    ):
        raise _ClassifierAttemptError(
            "Decision classifier returned incomplete answers",
            is_retryable=True,
        )

    is_serviceable = admission.choice == "serviceable"
    try:
        classification = QueryClassification.model_validate(
            {
                "serviceable": is_serviceable,
                "refusal_reason": None if is_serviceable else admission.choice,
                "pattern": pattern.choice,
                "geographic_shape": geographic_shape.choice,
            }
        )
    except ValidationError as error:
        raise _ClassifierAttemptError(
            "Decision classifier output failed validation "
            f"({error.error_count()} errors)",
            is_retryable=True,
        ) from error
    needs_clarification = (
        is_serviceable and clarification.probability >= CLARIFICATION_THRESHOLD
    )
    return classification, needs_clarification


async def _attempt_decision_classification(
    transcript: Transcript,
    config: AgentConfig,
    role: RoleConfig,
    telemetry: TurnTelemetry,
) -> QueryClassification:
    """Sends one Decisions API classifier request and validates its reply."""
    input_text = format_decision_input(
        transcript,
        current_date=get_current_date(),
        max_response_chars=MCP_HISTORY_RESPONSE_CHARS,
    )
    response = await _await_classifier_call(
        async_gemini_decisions(
            input_text=input_text,
            questions=load_decision_questions(),
            model=role.model,
            token_usage=telemetry.tokens,
            token_role=GeminiRole.CLASSIFY,
        )
    )
    classification, needs_clarification = _parse_decision_response(response)
    if needs_clarification:
        question = await _draft_clarification_question(
            transcript, config, telemetry
        )
        return classification.model_copy(update={"clarification": question})
    return classification


async def _draft_clarification_question(
    transcript: Transcript, config: AgentConfig, telemetry: TurnTelemetry
) -> str:
    """Drafts a concise clarifying question via `GeminiRole.CLARIFICATION`.

    Propagates `GeminiBlockedError` so a safety block ends the turn as
    `refused`. Falls back to `GENERIC_CLARIFICATION_MESSAGE` if the call
    times out, fails, or returns empty text.
    """
    messages = transcript_contents(
        transcript,
        transcript.current_query,
        max_response_chars=MCP_HISTORY_RESPONSE_CHARS,
    )
    role = config.resolve_role_config(GeminiRole.CLARIFICATION)
    try:
        response = await _await_classifier_call(
            async_gemini_request(
                messages=messages,
                system_instruction=_CLARIFICATION_INSTRUCTION,
                model=role.model,
                temperature=role.temperature,
                thinking_level=role.thinking_level,
                token_usage=telemetry.tokens,
                token_role=GeminiRole.CLARIFICATION,
            ),
            label="Clarification",
        )
    except _ClassifierAttemptError as error:
        logger.warning(
            "%s (retryable: %s); using fallback message",
            error,
            error.is_retryable,
        )
        return GENERIC_CLARIFICATION_MESSAGE
    question = response.text.strip()
    if not question:
        logger.warning(
            "Clarification returned no text (finish reason: %s); using "
            "fallback message",
            response.finish_reason,
        )
        return GENERIC_CLARIFICATION_MESSAGE
    return question


async def _attempt_generative_classification(
    transcript: Transcript,
    prompt: str,
    role: RoleConfig,
    telemetry: TurnTelemetry,
) -> QueryClassification:
    """Sends one structured-JSON classifier request and validates its reply.

    Args:
        transcript: Verified transcript holding the current query and prior
            conversation context.
        prompt: The configured classify prompt, which is not empty.
        role: Resolved `GeminiRole.CLASSIFY` settings.
        telemetry: Turn telemetry accumulator receiving token counts.

    Returns:
        The validated classification.

    Raises:
        _ClassifierAttemptError: If the request times out or fails, the
            reply is empty, or the output fails schema validation.
        GeminiBlockedError: If Gemini blocks the prompt or stops the
            candidate with a safety finish reason. The error propagates so
            that the turn ends as `refused`.
    """
    messages = transcript_contents(
        transcript,
        transcript.current_query,
        max_response_chars=MCP_HISTORY_RESPONSE_CHARS,
    )
    response = await _await_classifier_call(
        async_gemini_request(
            messages=messages,
            system_instruction=_compose_classify_instruction(prompt),
            model=role.model,
            temperature=role.temperature,
            thinking_level=role.thinking_level,
            response_schema=QueryClassification,
            token_usage=telemetry.tokens,
            token_role=GeminiRole.CLASSIFY,
        )
    )
    if not response.text.strip():
        raise _ClassifierAttemptError(
            "Classifier returned no text "
            f"(finish reason: {response.finish_reason})",
            is_retryable=True,
        )
    try:
        return QueryClassification.model_validate_json(response.text)
    except ValidationError as error:
        # Raw output is omitted from logs because it may contain query text.
        raise _ClassifierAttemptError(
            "Classifier output failed validation "
            f"({error.error_count()} errors)",
            is_retryable=True,
        ) from error


async def _request_classification(
    transcript: Transcript, config: AgentConfig, telemetry: TurnTelemetry
) -> QueryClassification:
    """Requests a `QueryClassification` from the configured classifier model.

    Dispatches to the Gemini Decisions API when `is_decision_model` matches
    `gemini.classify_model`, and otherwise runs structured JSON generation
    with `config.prompts.classify`. Makes at most `_MAX_CLASSIFY_ATTEMPTS`
    requests; a retryable failed attempt is followed by the next attempt at
    once, and every attempt adds its token counts to `telemetry`.

    Args:
        transcript: Verified transcript holding the current query and prior
            conversation context.
        config: The agent configuration. `gemini.classify_model` selects the
            classifier model and path; `gemini.clarification_model` drafts
            clarification questions on the Decisions API path;
            `prompts.classify` supplies the system instruction on the
            generative path.
        telemetry: Turn telemetry accumulator receiving token counts.

    Returns:
        The validated classification.

    Raises:
        ScreeningUnavailableError: With `classifier_unavailable`. The error
            is not retryable if the generative classify prompt is empty, in
            which case a request is not sent, or if Gemini rejects a request
            permanently. It is retryable if `_MAX_CLASSIFY_ATTEMPTS`
            attempts fail for other reasons.
        GeminiBlockedError: If Gemini blocks the classification or
            clarification call. The error propagates so that the turn ends
            as `refused`.
    """
    role = config.resolve_role_config(GeminiRole.CLASSIFY)
    is_decision_path = is_decision_model(role.model)
    prompt = config.prompts.classify
    if not is_decision_path and not prompt.strip():
        logger.warning("The classify prompt is not configured")
        raise ScreeningUnavailableError(
            ErrorType.CLASSIFIER_UNAVAILABLE,
            "The classify prompt is not configured",
            is_retryable=False,
        )
    attempt = 1
    while True:
        try:
            if is_decision_path:
                return await _attempt_decision_classification(
                    transcript, config, role, telemetry
                )
            return await _attempt_generative_classification(
                transcript, prompt, role, telemetry
            )
        except _ClassifierAttemptError as error:
            logger.warning(
                "%s (attempt %d/%d, retryable: %s)",
                error,
                attempt,
                _MAX_CLASSIFY_ATTEMPTS,
                error.is_retryable,
            )
            if not error.is_retryable or attempt >= _MAX_CLASSIFY_ATTEMPTS:
                raise ScreeningUnavailableError(
                    ErrorType.CLASSIFIER_UNAVAILABLE,
                    f"Classifier attempt {attempt} failed: {error}",
                    is_retryable=error.is_retryable,
                ) from error
        attempt += 1


async def _screen_with_model_armor(query: str) -> None:
    """Screens `query` with Model Armor and refuses the turn on a match.

    Args:
        query: The user query text to screen.

    Raises:
        TurnRefusedError: If a Model Armor filter matches.
        ScreeningUnavailableError: With `model_armor_unavailable` if a
            template is configured and Model Armor did not return a complete
            result, preserving `ModelArmorUnavailableError.is_retryable`.
    """
    try:
        model_armor_match = await screen_user_prompt(query)
    except ModelArmorUnavailableError as error:
        # `screen_user_prompt` has already logged the failure.
        raise ScreeningUnavailableError(
            ErrorType.MODEL_ARMOR_UNAVAILABLE,
            "Model Armor did not return a complete result",
            is_retryable=error.is_retryable,
        ) from error
    if model_armor_match is not None:
        logger.warning(
            "Model Armor matched %s; refusing turn", model_armor_match
        )
        raise TurnRefusedError(
            RefusedReason.SAFETY_BLOCKED, SAFETY_REFUSED_MESSAGE
        )


async def classify_query(
    transcript: Transcript, config: AgentConfig, telemetry: TurnTelemetry
) -> Clarification | Admitted:
    """Runs the classify phase for one turn.

    Args:
        transcript: Verified transcript holding the current query and prior
            conversation context.
        config: The agent configuration. `gemini.classify_model` selects the
            classifier model and path, `gemini.clarification_model` drafts
            clarifications on the Decisions API path, and `prompts.classify`
            is used on the generative path.
        telemetry: Turn telemetry accumulator receiving token counts.

    Returns:
        `Clarification` when the query requires disambiguation before discovery,
        or `Admitted` when the turn continues into the discovery phase.

    Raises:
        TurnRefusedError: If the pre-filter or Model Armor matches, or the
            classifier marks the query unserviceable.
        ScreeningUnavailableError: If Model Armor does not return a
            complete result (`model_armor_unavailable`) or the classifier
            does not return a valid verdict (`classifier_unavailable`).
        GeminiBlockedError: If Gemini blocks the classification or
            clarification call.
    """
    family = prefilter_match(transcript.current_query)
    if family is not None:
        logger.warning("Pre-filter matched %s; refusing turn", family)
        raise TurnRefusedError(
            RefusedReason.ADVERSARIAL, SAFETY_REFUSED_MESSAGE
        )
    await _screen_with_model_armor(transcript.current_query)
    classification = await _request_classification(
        transcript, config, telemetry
    )
    if not classification.serviceable:
        if classification.refusal_reason == "off_domain":
            raise TurnRefusedError(
                RefusedReason.OFF_DOMAIN,
                off_domain_message(classification.off_topic_premise),
            )
        raise TurnRefusedError(RefusedReason.ADVERSARIAL, REFUSED_MESSAGE)
    question = (classification.clarification or "").strip()
    if question:
        return Clarification(question, classification)
    return Admitted(classification)

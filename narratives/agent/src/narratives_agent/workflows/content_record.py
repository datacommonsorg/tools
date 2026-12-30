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
"""Builds the opt-in `chat_turn_content` record of a chat turn.

The record holds the text of one turn that the user saw, with the turn ID,
the conversation ID, and the turn index that join it to the turn's
`chat_turn` record. The agent loop writes it only when `telemetry.content`
is `"included"`. It is a record of its own, so a log sink can route or
retain it apart from `chat_turn` by `event`, and its text does not take
space from the lists of `chat_turn` on a shared line.
"""

from dataclasses import dataclass, field, replace

from narratives_agent.logging_setup import MAX_RECORD_LINE_BYTES
from narratives_agent.telemetry import (
    Severity,
    StructuredRecord,
    serialize_record_json,
)
from narratives_agent.workflows.transcript import Transcript
from narratives_agent.workflows.turn_record import TurnRecord

__all__ = [
    "CHAT_TURN_CONTENT_EVENT",
    "CHAT_TURN_CONTENT_SCHEMA_VERSION",
    "ContentRecord",
    "build_content_record",
]

CHAT_TURN_CONTENT_EVENT = "chat_turn_content"
# The version changes when a key is renamed or removed, or when the type or
# the meaning of a key changes. Adding a key does not change it.
CHAT_TURN_CONTENT_SCHEMA_VERSION = 1

_CHAT_TURN_CONTENT_MESSAGE = "chat turn content"

# The fields that a record over the size limit loses text from, in order.
# The answer is the longest text and the query is the shortest, and a
# shortened answer is still identified by its query.
_SHORTENED_FIELDS = (
    "answer_text",
    "follow_up_questions",
    "chart_titles",
    "title",
    "query",
)


@dataclass(frozen=True, kw_only=True)
class ContentRecord(StructuredRecord):
    """Holds the `chat_turn_content` record of one turn.

    Every text is from the current turn and was sent to the browser. The
    record does not hold the model's thoughts, a prompt, an earlier turn, a
    tool argument, or a tool result.

    Attributes:
        turn_id: The ID of the turn, as in its `chat_turn` record.
        conversation_id: The ID of the turn's conversation.
        turn_index: The index of the turn in its conversation.
        query: The user's query.
        answer_text: The text blocks of the answer joined by blank lines, or
            the clarification question, or `None` when the turn did not emit
            any answer text.
        title: The answer's title, or `None` when the turn did not emit one.
        chart_titles: The titles of the charts in the answer, in order.
        follow_up_questions: The follow-up questions, in order.
        is_content_truncated: Whether the server shortened at least one of
            the fields above to keep the line within
            `MAX_RECORD_LINE_BYTES`.
    """

    severity: Severity = field(default="INFO", init=False)
    message: str = field(default=_CHAT_TURN_CONTENT_MESSAGE, init=False)
    event: str = field(default=CHAT_TURN_CONTENT_EVENT, init=False)
    schema_version: int = field(
        default=CHAT_TURN_CONTENT_SCHEMA_VERSION, init=False
    )
    turn_id: str
    conversation_id: str
    turn_index: int
    query: str
    answer_text: str | None
    title: str | None
    chart_titles: tuple[str, ...]
    follow_up_questions: tuple[str, ...]
    is_content_truncated: bool


def _is_within_line_limit(record: ContentRecord) -> bool:
    """Returns whether the line of `record` fits `MAX_RECORD_LINE_BYTES`."""
    line = serialize_record_json(record)
    return len(line.encode("utf-8")) <= MAX_RECORD_LINE_BYTES


def _keep_prefix(record: ContentRecord, name: str, kept: int) -> ContentRecord:
    """Returns `record` with field `name` cut to `kept` characters or items."""
    prefix = getattr(record, name)[:kept]
    return replace(record, is_content_truncated=True, **{name: prefix})


def _fit_line_limit(record: ContentRecord) -> ContentRecord:
    """Returns `record` with its line within `MAX_RECORD_LINE_BYTES`.

    A record that fits is returned as it is. Otherwise the fields of
    `_SHORTENED_FIELDS` are shortened in order, and a field is emptied
    before the next one is shortened. A text loses whole characters from
    its end, and a list loses whole items from its end.
    `is_content_truncated` is `True` only on a record that lost text, so a
    record one byte over the limit loses a character even though writing
    `true` instead of `false` would save that byte.
    """
    for name in _SHORTENED_FIELDS:
        if _is_within_line_limit(record):
            break
        # A binary search finds the longest prefix that fits. The line grows
        # with each character or item kept, and the whole value is not kept.
        fewest, most = 0, len(getattr(record, name) or "") - 1
        if most < 0:
            continue
        while fewest < most:
            kept = (fewest + most + 1) // 2
            if _is_within_line_limit(_keep_prefix(record, name, kept)):
                fewest = kept
            else:
                most = kept - 1
        record = _keep_prefix(record, name, fewest)
    return record


def build_content_record(
    record: TurnRecord, transcript: Transcript
) -> ContentRecord:
    """Builds the `chat_turn_content` record of a turn that has ended.

    Args:
        record: The turn's record. The function reads only the text that
            the turn sent to the browser.
        transcript: The verified transcript that the turn ran with. The
            function reads the current query, the conversation ID, and the
            turn's index from it, and does not read an earlier turn.

    Returns:
        The record, which `telemetry.write_structured_record` writes. Its
        line is within `MAX_RECORD_LINE_BYTES`.
    """
    return _fit_line_limit(
        ContentRecord(
            turn_id=record.telemetry.turn_id,
            conversation_id=transcript.conversation_id,
            turn_index=transcript.next_turn_index,
            query=transcript.current_query,
            answer_text=record.answer_text,
            title=record.title,
            chart_titles=tuple(
                turn_chart.chart.title for turn_chart in record.charts
            ),
            follow_up_questions=record.follow_up_questions,
            is_content_truncated=False,
        )
    )

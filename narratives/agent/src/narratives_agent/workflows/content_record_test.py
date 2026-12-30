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
"""Tests for the size limit of the `chat_turn_content` record.

Verifies that:
1. A record at the size limit is written whole, and a record one byte over
   it loses one character and is flagged as truncated.
2. A record over the limit loses text in a fixed order, a text keeps the
   longest prefix of whole characters that fits, and a list keeps the most
   whole items that fit.

`chat_pipeline_test.py` tests which turns write the record and which text
of a turn the record holds.
"""

from dataclasses import replace
from typing import Any

import pytest

from narratives_agent.logging_setup import MAX_RECORD_LINE_BYTES
from narratives_agent.telemetry import TurnTelemetry, serialize_record_json
from narratives_agent.workflows.charts import PlaceList, ResolvedLineChart
from narratives_agent.workflows.content_record import (
    ContentRecord,
    build_content_record,
)
from narratives_agent.workflows.transcript import Transcript
from narratives_agent.workflows.turn_record import TurnChart, TurnRecord

# Text that fits on the line many times over, by field name.
_SHORT_FIELDS: dict[str, Any] = {
    "query": "Current question",
    "answer_text": "Answer",
    "title": "Title",
    "chart_titles": ("Chart",),
    "follow_up_questions": ("Follow-up?",),
}


def _build_record(**fields: Any) -> ContentRecord:
    """Builds the record of a turn that sent `fields` over `_SHORT_FIELDS`."""
    text = {**_SHORT_FIELDS, **fields}
    record = TurnRecord(telemetry=TurnTelemetry())
    record.answer_text = text["answer_text"]
    record.title = text["title"]
    record.charts = tuple(
        TurnChart(
            chart=ResolvedLineChart(
                title=title,
                unit=None,
                variable_dcids=("Count_Person",),
                facet_ids=(("Count_Person", "f1"),),
                scope=PlaceList(("country/FRA",)),
            ),
            origin="model",
        )
        for title in text["chart_titles"]
    )
    record.follow_up_questions = text["follow_up_questions"]
    transcript = Transcript(
        turns=[],
        compacted_summary=None,
        conversation_id="0123456789abcdef0123456789abcdef",
        current_query=text["query"],
        current_idempotency_key="key-current",
    )
    return build_content_record(record, transcript)


def _measure_line_bytes(record: ContentRecord) -> int:
    """Returns the size of the line that the server writes for `record`."""
    return len(serialize_record_json(record).encode("utf-8"))


def test_a_record_one_byte_over_the_limit_loses_one_character() -> None:
    # Test: The record at the size limit and one byte over it.
    # Situation: The answer of the first turn makes the line exactly
    #   `MAX_RECORD_LINE_BYTES` long. The answer of the second turn has one
    #   more character.
    # Expectation: The first record holds the whole answer and is not
    #   flagged. The second record is flagged and its answer lost one
    #   character, although the flag alone made the line one byte shorter.
    without_answer = _measure_line_bytes(_build_record(answer_text=""))
    answer = "a" * (MAX_RECORD_LINE_BYTES - without_answer)

    at_limit = _build_record(answer_text=answer)
    over_limit = _build_record(answer_text=answer + "a")

    assert _measure_line_bytes(at_limit) == MAX_RECORD_LINE_BYTES
    assert at_limit.answer_text == answer
    assert at_limit.is_content_truncated is False
    assert over_limit.answer_text == answer
    assert over_limit.is_content_truncated is True


@pytest.mark.parametrize(
    ("long_fields", "emptied", "shortened"),
    [
        pytest.param(
            {"answer_text": "\N{GRINNING FACE}" * 3000},
            (),
            "answer_text",
            id="answer first",
        ),
        pytest.param(
            {
                "answer_text": "a" * 20000,
                "follow_up_questions": ("f" * 6000,) * 3,
            },
            ("answer_text",),
            "follow_up_questions",
            id="follow-up questions lose whole items",
        ),
        pytest.param(
            {
                "answer_text": "a" * 20000,
                "follow_up_questions": ("f" * 6000,) * 3,
                "chart_titles": ("c" * 5000,) * 3,
            },
            ("answer_text", "follow_up_questions"),
            "chart_titles",
            id="chart titles lose whole items",
        ),
        pytest.param(
            {
                "answer_text": None,
                "title": "t" * 20000,
            },
            ("answer_text", "follow_up_questions", "chart_titles"),
            "title",
            id="title after chart titles",
        ),
        pytest.param(
            {"query": "\N{CJK UNIFIED IDEOGRAPH-6570}" * 4000},
            ("answer_text", "follow_up_questions", "chart_titles", "title"),
            "query",
            id="query last",
        ),
    ],
)
def test_a_record_over_the_limit_loses_text_in_order(
    long_fields: dict[str, Any], emptied: tuple[str, ...], shortened: str
) -> None:
    # Test: The order in which a record over the size limit loses text.
    # Situation: An oversized answer of characters outside the Basic
    #   Multilingual Plane, oversized follow-up questions, oversized chart
    #   titles, an oversized title with `answer_text` unset (`None`), and a
    #   query of non-Latin characters that does not fit on its own.
    # Expectation: The record is flagged and fits. The fields before
    #   `shortened` in the order are empty (with `None` left as `None`), the
    #   fields after it are whole, and `shortened` holds the longest prefix
    #   of whole characters or whole items that fits.
    text = {**_SHORT_FIELDS, **long_fields}

    record = _build_record(**long_fields)

    assert record.is_content_truncated is True
    assert _measure_line_bytes(record) <= MAX_RECORD_LINE_BYTES
    for name, original in text.items():
        kept = getattr(record, name)
        if name in emptied:
            empty = None if original is None else type(original)()
            assert kept == empty, name
        elif name != shortened:
            assert kept == original, name
    kept = getattr(record, shortened)
    assert 0 < len(kept) < len(text[shortened])
    one_more = replace(record, **{shortened: text[shortened][: len(kept) + 1]})
    assert one_more != record
    assert _measure_line_bytes(one_more) > MAX_RECORD_LINE_BYTES

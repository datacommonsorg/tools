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
"""Loads code-owned prompt contracts and composes phase system instructions.

System prompts in `defaults/prompts/` hold operator-overridable domain and
geographic guidance. The rules the server depends on (the tool surface, the
fetch and specification workflow, the output formats, and the Stage 0
Decisions API question definitions) live in packaged files under
`narratives_agent/workflows/contracts/` so an instance override cannot drop
or contradict them.
"""

import json
from collections.abc import Mapping
from functools import cache
from importlib.resources import files
from types import MappingProxyType
from typing import Any, Literal

from narratives_agent.config import strip_prompt_comments
from narratives_agent.gemini.schemas import QueryClassification
from narratives_agent.workflows.pattern_guidance import append_pattern_guidance

__all__ = [
    "ContractAddendumName",
    "ContractName",
    "compose_system_instruction",
    "load_decision_questions",
    "load_decision_questions_raw",
    "load_prompt_contract",
]

# The packaged phase contracts under `narratives_agent.workflows.contracts`.
type ContractName = Literal["discovery", "synthesis"]
# The packaged addenda appended after a phase contract when they apply to the
# turn: the synthesis title line, chosen by whether the turn has data.
type ContractAddendumName = Literal["synthesis_title", "synthesis_no_title"]

_CONTRACTS_PACKAGE = "narratives_agent.workflows.contracts"
_DECISIONS_CONTRACT_FILE = "classify_decisions.json"


def _read_contract_file(filename: str) -> str:
    """Reads a packaged file from `narratives_agent.workflows.contracts`."""
    resource = files(_CONTRACTS_PACKAGE).joinpath(filename)
    try:
        return resource.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError) as exc:
        raise RuntimeError(
            f"Contract {filename!r} could not be read from "
            f"{_CONTRACTS_PACKAGE}."
        ) from exc


@cache
def load_prompt_contract(name: ContractName | ContractAddendumName) -> str:
    """Returns the comment-stripped text of the packaged contract `name`.

    Args:
        name: The stem of the markdown contract file under
            `narratives_agent.workflows.contracts`.

    Returns:
        The non-empty contract text with HTML comments stripped.

    Raises:
        RuntimeError: If the contract file is missing, unreadable, or empty
            once HTML comments are stripped.
    """
    filename = f"{name}.md"
    contract = strip_prompt_comments(_read_contract_file(filename))
    if not contract:
        raise RuntimeError(
            f"Prompt contract {filename!r} in {_CONTRACTS_PACKAGE} is empty."
        )
    return contract


@cache
def load_decision_questions_raw() -> str:
    """Returns the raw JSON text of the packaged Stage 0 decision contract.

    Raises:
        RuntimeError: If `classify_decisions.json` is missing, unreadable,
            or empty.
    """
    raw = _read_contract_file(_DECISIONS_CONTRACT_FILE)
    if not raw.strip():
        raise RuntimeError(
            f"Decision contract {_DECISIONS_CONTRACT_FILE!r} in "
            f"{_CONTRACTS_PACKAGE} is empty."
        )
    return raw


@cache
def load_decision_questions() -> Mapping[str, Any]:
    """Returns the packaged Stage 0 Decisions API question payloads.

    The mapping and every object nested in it are read-only, because one
    cached instance serves every turn.
    """
    questions: Mapping[str, Any] = json.loads(
        load_decision_questions_raw(), object_hook=MappingProxyType
    )
    return questions


def compose_system_instruction(
    guidance: str,
    contract: ContractName,
    classification: QueryClassification | None = None,
    *,
    has_cohort_table: bool = True,
    addendum: ContractAddendumName | None = None,
) -> str:
    """Composes guidance, a code-owned contract, and pattern guidance.

    Args:
        guidance: The configured prompt body for the phase.
        contract: Which packaged contract to append after `guidance`.
        classification: The classify phase's verdict, or `None` for a call
            that does not have a classification.
        has_cohort_table: Whether a fetched table covers a cohort of child
            places, passed to `append_pattern_guidance`; synthesis sets it.
        addendum: Which packaged addendum, if any, to append right after the
            contract, such as the synthesis title line.

    Returns:
        The composed system instruction with `guidance` first, the packaged
        contract and its addendum second, and the pattern directive last
        when `classification` is present.

    Raises:
        RuntimeError: If the packaged file for `contract` or `addendum` is
            missing, unreadable, or empty once HTML comments are stripped.
    """
    contract_text = load_prompt_contract(contract)
    if addendum is not None:
        contract_text = f"{contract_text}\n\n{load_prompt_contract(addendum)}"
    composed = f"{guidance}\n\n{contract_text}" if guidance else contract_text
    return append_pattern_guidance(
        composed, classification, contract, has_cohort_table=has_cohort_table
    )

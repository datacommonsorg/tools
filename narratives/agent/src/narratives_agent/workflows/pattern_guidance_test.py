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
"""Tests for the pattern directives in `pattern_guidance`."""

import re
from typing import get_args

import pytest

from narratives_agent.analytics.digest import RefusalReason
from narratives_agent.gemini.schemas import (
    GeographicShape,
    QueryClassification,
    QueryPattern,
)
from narratives_agent.workflows import pattern_guidance
from narratives_agent.workflows.charts import ChartKind
from narratives_agent.workflows.fetch import build_fetch_declarations
from narratives_agent.workflows.mcp_loop import (
    DISCOVERY_TOOL_NAMES,
    SERVER_FUNCTION_NAMES,
)
from narratives_agent.workflows.pattern_guidance import DirectivePhase
from narratives_agent.workflows.specification import (
    SUBMIT_SPECIFICATION,
    build_specification_declarations,
)

# Arguments of MCP discovery tools whose schemas come from the MCP server at
# runtime.
_MCP_TOOL_ARGUMENTS = frozenset({"places", "include_topics"})

# Lowercase system-capability phrases that must not appear in directives.
_CAPABILITY_NOTE_PHRASES = (
    "release",
    "is available",
    "are available",
    "not available",
    "the server",
    "cannot compute",
)

_PHASES: tuple[DirectivePhase, ...] = get_args(DirectivePhase.__value__)


def _make_classification(
    pattern: str, shape: str = "single_place"
) -> QueryClassification:
    """Returns a serviceable classification with the given pattern and shape."""
    return QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": pattern,
            "geographic_shape": shape,
            "requires_computation": False,
        }
    )


@pytest.mark.parametrize("phase", _PHASES)
@pytest.mark.parametrize("pattern", get_args(QueryPattern))
def test_every_pattern_has_its_own_directive(
    pattern: str, phase: DirectivePhase
) -> None:
    # Test: Directive selection by pattern, for each phase.
    # Situation: A classification carries each pattern of the vocabulary with
    #   a single-place shape.
    # Expectation: A non-empty directive is returned, it differs from every
    #   other pattern's directive for the same phase, and it carries no
    #   comparison sentence.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification(pattern), phase
    )

    others = {
        pattern_guidance.build_pattern_directive(
            _make_classification(other), phase
        )
        for other in get_args(QueryPattern)
        if other != pattern
    }
    assert directive
    assert directive not in others
    assert pattern_guidance._COMPARISON_DIRECTIVE.get_phase_text(phase) not in (
        directive
    )


@pytest.mark.parametrize("phase", _PHASES)
@pytest.mark.parametrize("shape", get_args(GeographicShape))
def test_only_the_comparison_shape_adds_the_comparison_sentence(
    shape: str, phase: DirectivePhase
) -> None:
    # Test: The geographic shape's effect on the directive.
    # Situation: A trend classification carries each geographic shape.
    # Expectation: The directive ends with the phase's comparison sentence
    #   for the `comparison` shape only, and starts with the pattern's
    #   directive for the phase in every case.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("trend_delta", shape), phase
    )

    expected = pattern_guidance._DIRECTIVES["trend_delta"].get_phase_text(phase)
    comparison = pattern_guidance._COMPARISON_DIRECTIVE.get_phase_text(phase)
    assert directive.startswith(expected)
    assert directive.endswith(comparison) is (shape == "comparison")


def test_the_directive_is_appended_as_a_final_section() -> None:
    # Test: Composition of the system instruction.
    # Situation: A prompt body is combined with a ranking classification for
    #   each phase, and then with no classification.
    # Expectation: The classification appends the phase's half of the
    #   directive after the prompt body under its heading, and no
    #   classification leaves the body as it was.
    prompt = "### Role\n\nYou are Data Agent."
    ranking = pattern_guidance._DIRECTIVES["top_n_ranking"]

    discovery = pattern_guidance.append_pattern_guidance(
        prompt, _make_classification("top_n_ranking"), "discovery"
    )
    synthesis = pattern_guidance.append_pattern_guidance(
        prompt, _make_classification("top_n_ranking"), "synthesis"
    )

    for guided, expected in (
        (discovery, ranking.discovery),
        (synthesis, ranking.synthesis),
    ):
        assert guided.startswith(prompt)
        assert pattern_guidance._DIRECTIVE_HEADING in guided
        assert guided.endswith(expected)
    assert (
        pattern_guidance.append_pattern_guidance(prompt, None, "discovery")
        == prompt
    )


@pytest.mark.parametrize(
    ("pattern", "guard"),
    [
        ("clustering", "Never sort places into groups"),
        ("forecasting", "Never extrapolate"),
    ],
)
def test_unimplemented_patterns_forbid_improvising(
    pattern: str, guard: str
) -> None:
    # Test: Directives for the methods the agent loop does not perform.
    # Situation: A classification carries `clustering` or `forecasting`.
    # Expectation: The discovery half tells the loop not to attempt the
    #   method, and the synthesis half forbids improvising groups or
    #   future figures, so the answer does not invent a projection or a
    #   clustering.
    discovery = pattern_guidance.build_pattern_directive(
        _make_classification(pattern), "discovery"
    )
    synthesis = pattern_guidance.build_pattern_directive(
        _make_classification(pattern), "synthesis"
    )

    assert discovery.startswith("Do not attempt")
    assert guard in synthesis


@pytest.mark.parametrize("phase", _PHASES)
@pytest.mark.parametrize("pattern", get_args(QueryPattern))
def test_directives_carry_no_capability_notes(
    pattern: str, phase: DirectivePhase
) -> None:
    # Test: The absence of implementation notes in the directives.
    # Situation: Each pattern's directive for each phase with the comparison
    #   sentence appended, the longest text a phase receives as part of its
    #   system instruction.
    # Expectation: No directive remarks on the release, on which scripts
    #   are available, or on the server, because the model repeats such
    #   remarks to the reader as caveats that have nothing to do with the
    #   data. The check is a tripwire on the phrases that leaked, not a
    #   semantic test.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification(pattern, "comparison"), phase
    ).lower()

    for phrase in _CAPABILITY_NOTE_PHRASES:
        assert phrase not in directive


@pytest.mark.parametrize("shape", ["comparison", "single_place"])
def test_correlation_directives_without_a_cohort_carry_no_capability_notes(
    shape: str,
) -> None:
    # Test: The absence of implementation notes in the two directives that
    #   replace the `correlation` synthesis directive.
    # Situation: A `correlation` classification about named places and
    #   about one place, in the synthesis phase, when no fetched table
    #   covers a cohort.
    # Expectation: Neither directive carries a phrase of the capability
    #   notes that the model repeats to the reader.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation", shape),
        "synthesis",
        has_cohort_table=False,
    ).lower()

    for phrase in _CAPABILITY_NOTE_PHRASES:
        assert phrase not in directive


def _collect_declared_scripts() -> set[str]:
    """Returns the script names the `submit_specification` schema accepts."""
    (submit,) = [
        declaration
        for declaration in build_specification_declarations()
        if declaration.name == SUBMIT_SPECIFICATION
    ]
    schema = submit.parameters_json_schema
    assert isinstance(schema, dict)
    properties = schema.get("properties")
    assert isinstance(properties, dict)
    steps = properties.get("steps")
    assert isinstance(steps, dict)
    step = steps.get("items")
    assert isinstance(step, dict)
    discriminator = step.get("discriminator")
    assert isinstance(discriminator, dict)
    mapping = discriminator.get("mapping")
    assert isinstance(mapping, dict)
    return set(mapping)


def _collect_schema_names(schema: object, names: set[str]) -> None:
    """Collects every property name and string enum or const in a schema."""
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "properties" and isinstance(value, dict):
                names.update(k for k in value if isinstance(k, str))
            elif key == "enum" and isinstance(value, list):
                names.update(item for item in value if isinstance(item, str))
            elif key == "const" and isinstance(value, str):
                names.add(value)
            _collect_schema_names(value, names)
    elif isinstance(schema, list):
        for item in schema:
            _collect_schema_names(item, names)


def _collect_declared_vocabulary() -> set[str]:
    """Returns every name a directive may put in backticks.

    The vocabulary is read from the code that defines each name: the server
    functions and their argument schemas (which hold the scripts, their
    parameters, and their enum values), the MCP discovery tools, the
    refusal reasons the digest reports, and the chart kinds synthesis
    accepts.
    """
    names: set[str] = set(SERVER_FUNCTION_NAMES | DISCOVERY_TOOL_NAMES)
    for declaration in (
        build_fetch_declarations() + build_specification_declarations()
    ):
        _collect_schema_names(declaration.parameters_json_schema, names)
    names.update(get_args(RefusalReason.__value__))
    names.update(get_args(ChartKind.__value__))
    names.update(_MCP_TOOL_ARGUMENTS)
    return names


def _collect_directive_texts(phase: DirectivePhase) -> list[str]:
    """Returns every directive text of a phase.

    The comparison directive and the two synthesis directives that replace
    the `correlation` one without a cohort are included.
    """
    texts = [
        directive.get_phase_text(phase)
        for directive in pattern_guidance._DIRECTIVES.values()
    ]
    texts.append(pattern_guidance._COMPARISON_DIRECTIVE.get_phase_text(phase))
    if phase == "synthesis":
        texts.append(pattern_guidance._NAMED_PLACE_CORRELATION_SYNTHESIS)
        texts.append(pattern_guidance._SINGLE_PLACE_CORRELATION_SYNTHESIS)
    return texts


@pytest.mark.parametrize("phase", _PHASES)
def test_every_backticked_name_in_a_directive_exists(
    phase: DirectivePhase,
) -> None:
    # Test: The names the directives put in backticks.
    # Situation: Every pattern directive and the comparison sentence, for
    #   each phase.
    # Expectation: Each backticked name is a server function, an MCP
    #   discovery tool or one of its arguments, a script or a parameter or
    #   enum value of the specification schema, a refusal reason, or a
    #   chart kind, so the model is never told about a tool, argument, or
    #   refusal that does not exist.
    named = {
        name
        for text in _collect_directive_texts(phase)
        for name in re.findall(r"`([^`]+)`", text)
    }

    unknown = named - _collect_declared_vocabulary()

    assert not unknown, f"Directives name undeclared terms: {sorted(unknown)}"


@pytest.mark.parametrize("pattern", get_args(QueryPattern))
def test_every_discovery_directive_names_a_declared_server_function(
    pattern: str,
) -> None:
    # Test: The discovery directives match the tool surface the discovery
    #   loop declares.
    # Situation: A classification carries each pattern of the vocabulary.
    # Expectation: The discovery half names at least one of the five server
    #   functions, so the model is pointed at a fetch or a terminal call
    #   that exists.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification(pattern), "discovery"
    )

    assert any(f"`{name}`" in directive for name in SERVER_FUNCTION_NAMES)


@pytest.mark.parametrize("pattern", get_args(QueryPattern))
def test_every_discovery_directive_names_an_accepted_script(
    pattern: str,
) -> None:
    # Test: The scripts the discovery directives name are the ones the
    #   specification accepts.
    # Situation: A classification carries each pattern of the vocabulary,
    #   `data_availability` included, since it anchors its survey in one
    #   fetched table.
    # Expectation: The discovery half names at least one script from the
    #   `submit_specification` schema's `script` enum.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification(pattern), "discovery"
    )

    assert any(
        f"`{script}`" in directive for script in _collect_declared_scripts()
    )


def test_synthesis_directives_name_no_tools_or_scripts() -> None:
    # Test: What the synthesis half keeps away from the synthesis model.
    # Situation: Every pattern's synthesis directive and the synthesis
    #   comparison sentence.
    # Expectation: None names a server function, a discovery tool, or a
    #   script, and none opens with a fetch instruction. The synthesis model
    #   cannot call tools, and when it was handed the discovery
    #   instructions it narrated them as its own work ("I'm ranking the
    #   counties with rank_cohort") instead of reading the digest.
    forbidden = SERVER_FUNCTION_NAMES | DISCOVERY_TOOL_NAMES
    forbidden |= _collect_declared_scripts()

    for text in _collect_directive_texts("synthesis"):
        named = set(re.findall(r"`([^`]+)`", text))
        assert not named & forbidden, f"Synthesis directive names {named}"
        assert not text.startswith("Fetch")


def test_the_comparison_sentence_asks_for_one_fetch() -> None:
    # Test: The comparison directive's retrieval instruction.
    # Situation: A single-point classification of comparison shape, in the
    #   discovery phase.
    # Expectation: The appended sentence tells the loop to fetch every named
    #   place in one `fetch_observations` call, so the places share a facet.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("single_point", "comparison"), "discovery"
    )

    assert "one `fetch_observations` call" in directive


def test_the_ranking_directive_relates_only_a_second_variable() -> None:
    # Test: The two paths of the top-N discovery directive.
    # Situation: The `top_n_ranking` discovery directive.
    # Expectation: Its first sentence answers a one-variable ranking with
    #   `rank_cohort` and names no relation; `relate_cohorts` appears only
    #   after the sentence about a second variable, which fetches both
    #   variables across the cohort with `fetch_child_observations`.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("top_n_ranking"), "discovery"
    )
    one_variable, _, two_variables = directive.partition(
        "When the question asks for a second variable"
    )

    assert "`rank_cohort`" in one_variable
    assert "`relate_cohorts`" not in one_variable
    assert "`relate_cohorts`" in two_variables
    assert "`fetch_child_observations` in the same round" in two_variables


@pytest.mark.parametrize("phase", _PHASES)
@pytest.mark.parametrize("pattern", get_args(QueryPattern))
def test_no_directive_fetches_a_table_without_a_step(
    pattern: str, phase: DirectivePhase
) -> None:
    # Test: Tables fetched with no step.
    # Situation: The directive of every pattern, for each phase.
    # Expectation: No directive tells the loop to leave a fetched table
    #   without a step, because only step results reach the answer.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification(pattern), phase
    )

    assert "no step" not in directive


def test_the_ranking_directive_analyzes_the_parent_place() -> None:
    # Test: The parent-place benchmark of the top-N discovery directive.
    # Situation: The `top_n_ranking` discovery directive.
    # Expectation: The sentence that fetches the parent place's series
    #   specifies `analyze_timeseries` on that table, so its figure and
    #   chart reach the answer, and keeps it out of the ranking.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("top_n_ranking"), "discovery"
    )
    _, _, parent = directive.partition("Once the cohort table is fetched")
    parent, _, _ = parent.partition("When the question asks for a second")

    assert "specify `analyze_timeseries` on that table" in parent
    assert "never include it in the ranking" in parent


def test_the_ranking_directive_charts_the_first_five_places() -> None:
    # Test: The line chart of the top-N synthesis directive.
    # Situation: The `top_n_ranking` synthesis directive.
    # Expectation: It charts the first five places of each table, directly
    #   after it, not only the places the headline names, which are the top
    #   place and its ties, and keeps a parent's total or count off the chart.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("top_n_ranking"), "synthesis"
    )

    assert "Directly after each table, chart a `line` of its first five" in (
        directive
    )
    assert "never a total or count" in directive
    assert "the places the headline names" not in directive


def test_the_ranking_directive_requires_the_parent_figure() -> None:
    # Test: The parent place's figure in the top-N synthesis directive.
    # Situation: The `top_n_ranking` synthesis directive.
    # Expectation: The headline must give the parent place's figure once,
    #   with its own citation marker, whenever the figure exists in the
    #   digest, so the parent's source is cited in the text.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("top_n_ranking"), "synthesis"
    )

    assert (
        "When the parent place's figure exists in the digest, give it once "
        "in the headline with its own citation marker."
    ) in directive


def test_the_forecasting_directive_analyzes_the_projection() -> None:
    # Test: The official projection in the forecasting discovery directive.
    # Situation: The `forecasting` discovery directive.
    # Expectation: It specifies `analyze_timeseries` on the projection as
    #   well as on the history, so a fetched projection reaches the answer.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("forecasting"), "discovery"
    )

    assert (
        "`analyze_timeseries` on it and on the projection when you fetched one"
    ) in directive


@pytest.mark.parametrize("phase", _PHASES)
def test_the_correlation_directive_relates_and_never_divides(
    phase: DirectivePhase,
) -> None:
    # Test: The correlation directive.
    # Situation: The `correlation` directive for each phase.
    # Expectation: The discovery half specifies `relate_cohorts` and directs
    #   partial single-indicator analysis plus recording the unavailable
    #   indicator in `missing` when only one indicator has observations;
    #   neither half names a ratio, the quotient of two indicators that the
    #   relation replaces.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation"), phase
    )

    if phase == "discovery":
        assert "`relate_cohorts`" in directive
        assert "When only one of the two indicators has observations" in (
            directive
        )
        assert "record the unavailable indicator in `missing`" in directive
    assert "ratio" not in directive


@pytest.mark.parametrize(
    "shape",
    [shape for shape in get_args(GeographicShape) if shape != "single_place"],
)
def test_a_correlation_without_a_cohort_is_written_as_a_comparison(
    shape: str,
) -> None:
    # Test: The synthesis directive of a correlation over named places.
    # Situation: A `correlation` classification of each shape that covers
    #   several places, in the synthesis phase, when no fetched table
    #   covers a cohort.
    # Expectation: The directive sends the answer to "Comparing several
    #   places" and never asks for a `scatter` chart, which the chart
    #   resolver rejects without a cohort; the comparison sentence is still
    #   appended for the `comparison` shape.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation", shape),
        "synthesis",
        has_cohort_table=False,
    )

    assert directive.startswith(
        pattern_guidance._NAMED_PLACE_CORRELATION_SYNTHESIS
    )
    assert '"Comparing several places"' in directive
    assert "`scatter`" not in directive
    comparison = pattern_guidance._COMPARISON_DIRECTIVE.get_phase_text(
        "synthesis"
    )
    assert directive.endswith(comparison) is (shape == "comparison")


def test_a_single_place_correlation_is_written_as_two_histories() -> None:
    # Test: The synthesis directive of a correlation within one place.
    # Situation: A `correlation` classification of the `single_place`
    #   shape, in the synthesis phase, when no fetched table covers a
    #   cohort, as when a question relates two indicators of one country
    #   over time.
    # Expectation: The directive sends the answer to the one-place layout
    #   of "Relationships between two measures", with a block per
    #   indicator, and states the non-causation requirement for placing two
    #   histories side by side. It does not send the answer to "Comparing
    #   several places", names no leading place, and asks for no `scatter`
    #   chart.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation", "single_place"),
        "synthesis",
        has_cohort_table=False,
    )

    assert directive == pattern_guidance._SINGLE_PLACE_CORRELATION_SYNTHESIS
    assert (
        '"Relationships between two measures" describes for one place over time'
    ) in directive
    assert "each indicator's own section heading, short list, and chart" in (
        directive
    )
    assert (
        "placing the two histories side by side does not measure a "
        "statistical correlation and does not establish causation or show "
        "that one measure causes the other"
    ) in directive
    assert '"Comparing several places"' not in directive
    assert "leading place" not in directive
    assert "`scatter`" not in directive


@pytest.mark.parametrize(
    ("shape", "has_cohort_table"),
    [
        ("child_places", True),
        ("comparison", False),
        ("single_place", False),
    ],
)
def test_correlation_directives_enforce_non_causation_and_phrasing(
    shape: str,
    has_cohort_table: bool,
) -> None:
    # Test: Non-causation and measured phrasing rules across all three
    #   correlation synthesis directives.
    # Situation: A `correlation` classification rendered for cohort,
    #   named-place comparison, and single-place-over-time synthesis.
    # Expectation: Each directive states that the comparison or histories
    #   do not measure a statistical correlation or establish causation even
    #   when asked only to compare, directs measured tendency wording, and
    #   forbids strong coupling idioms such as `"go hand in hand"` and
    #   `"closely tied"`.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation", shape),
        "synthesis",
        has_cohort_table=has_cohort_table,
    )

    assert (
        "does not measure a statistical correlation and does not establish "
        "causation or show that one measure causes the other, even when the "
        "question asks only to compare them."
    ) in directive
    assert (
        "Use measured tendency wording and avoid strong coupling idioms such "
        'as "go hand in hand" or "closely tied".'
    ) in directive


def test_a_correlation_over_a_cohort_keeps_its_scatter_directive() -> None:
    # Test: The synthesis directive of a correlation over a cohort.
    # Situation: A `correlation` classification in the synthesis phase,
    #   when a fetched table covers a cohort.
    # Expectation: The directive is the pattern's own synthesis directive,
    #   which pairs the tables in a `scatter` chart.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation"),
        "synthesis",
        has_cohort_table=True,
    )

    assert directive == pattern_guidance._DIRECTIVES["correlation"].synthesis
    assert "`scatter`" in directive


@pytest.mark.parametrize(
    ("shape", "has_cohort_table"),
    [
        ("child_places", True),
        ("child_places", False),
        ("comparison", False),
    ],
    ids=["cohort", "named_places", "named_comparison"],
)
def test_multi_place_correlation_directives_cover_calculated_and_absent_r(
    shape: str, has_cohort_table: bool
) -> None:
    # Test: Calculated, absent, and constant correlation guidance for cohorts
    #   and named places.
    # Situation: `correlation` synthesis directives with and without a cohort.
    # Expectation: Both direct reporting a calculated Pearson coefficient and
    #   its square with non-causation, keep the side-by-side fallback gated on
    #   having no coefficient, and state constant-measure caveats plainly (only
    #   the cohort directive drops group comparison and tables). Named-place
    #   directives preserve the bottom-place fallback without repeating
    #   direction.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation", shape),
        "synthesis",
        has_cohort_table=has_cohort_table,
    )
    with_r, found, without_r = directive.partition(
        "When the digest gives none, "
    )

    assert found
    assert "Pearson correlation coefficient and its square" in with_r
    assert "unless there is virtually no correlation" in with_r
    assert "does not establish causation" in with_r
    assert "Without a calculated correlation, claim no strength" in without_r
    assert "same value in every place" in without_r
    drops_groups = "give no group comparison and no group tables" in without_r
    assert drops_groups is has_cohort_table
    if not has_cohort_table:
        assert (
            "or the place at the bottom when nothing breaks the pattern, "
            "without stating the direction again."
        ) in with_r


def test_a_single_place_correlation_reports_no_coefficient() -> None:
    # Test: Correlation wording for two histories of a single place.
    # Situation: `correlation` synthesis directive for `single_place` without a
    #   cohort table.
    # Expectation: Never asks for a Pearson coefficient and forbids claiming
    #   strength or direction of association.
    directive = pattern_guidance.build_pattern_directive(
        _make_classification("correlation", "single_place"),
        "synthesis",
        has_cohort_table=False,
    )

    assert "Pearson" not in directive
    assert "Claim no strength or direction of association" in directive


@pytest.mark.parametrize("phase", _PHASES)
@pytest.mark.parametrize("pattern", get_args(QueryPattern))
def test_only_a_correlation_synthesis_depends_on_the_cohort(
    pattern: str, phase: DirectivePhase
) -> None:
    # Test: Which directives the cohort flag changes.
    # Situation: Every pattern in each phase, built with and without a
    #   cohort table.
    # Expectation: The two directives differ only for the `correlation`
    #   synthesis directive, so no other pattern or phase changes.
    classification = _make_classification(pattern)

    with_cohort = pattern_guidance.build_pattern_directive(
        classification, phase, has_cohort_table=True
    )
    without_cohort = pattern_guidance.build_pattern_directive(
        classification, phase, has_cohort_table=False
    )

    changes = with_cohort != without_cohort
    assert changes is (pattern == "correlation" and phase == "synthesis")

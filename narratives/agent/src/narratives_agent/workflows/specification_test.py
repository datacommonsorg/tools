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
"""Tests for the analysis specification in `specification`.

Covers Pydantic step validation, the generated Gemini declarations, script
literal alignment with `analytics.metrics`, validation against `TurnCache`,
`UnavailableReport` rendering, and `build_default_specification`.
"""

from typing import get_args

import pytest
from pydantic import BaseModel, ValidationError

from narratives_agent.analytics.metrics import ScriptMetrics, ScriptName
from narratives_agent.analytics.provenance import Provenance
from narratives_agent.analytics.ranking import DEFAULT_MAX_ENTRIES_PER_END
from narratives_agent.analytics.tables import ObservationRow, ObservationTable
from narratives_agent.gemini.schemas import QueryClassification
from narratives_agent.json_value import JsonObject, JsonValue
from narratives_agent.workflows.fetch_requests import NAMED_PLACE_SERIES_LIMIT
from narratives_agent.workflows.specification import (
    _MAX_SPECIFICATION_STEPS,
    MAX_COMPOSITION_PLACES,
    MAX_FOCAL_PLACES,
    MAX_RANK_ENTRIES_PER_END,
    MAX_RELATED_TOPICS,
    MAX_STANDALONE_SERIES_PLACES,
    REPORT_UNAVAILABLE,
    SUBMIT_SPECIFICATION,
    AnalysisSpecification,
    ComputeDerivedMetricStep,
    RankCohortStep,
    ReduceSeriesStep,
    RelateCohortsStep,
    SpecificationStep,
    UnavailableReport,
    _Step,
    build_default_specification,
    build_specification_declarations,
    get_step_output_kind,
    list_reference_table_ids,
    list_step_inputs,
    list_step_table_ids,
    validate_specification,
)
from narratives_agent.workflows.turn_cache import CachedTable, TurnCache

# The step models, in the order the `SpecificationStep` union lists them.
_STEP_MODELS: tuple[type[_Step], ...] = get_args(get_args(SpecificationStep)[0])


def _build_table(
    table_id: str,
    places: tuple[str, ...] = ("a", "b", "c"),
    *,
    variable_dcid: str = "Count_Person",
    unit: str | None = "Person",
    child_place_type: str | None = None,
    places_with_data: tuple[str, ...] | None = None,
) -> CachedTable:
    """Builds a cached table requesting `places`, with one 2023 row each.

    `places_with_data`, when given, limits the rows to those places.
    """
    with_data = places if places_with_data is None else places_with_data
    table = ObservationTable(
        variable_dcid=variable_dcid,
        variable_name=variable_dcid,
        unit=unit,
        scaling_factor=None,
        provenance=Provenance(),
        rows=tuple(
            ObservationRow(place, place.upper(), "2023", float(index + 1))
            for index, place in enumerate(with_data)
        ),
        requested_places=places,
        place_names={place: place.upper() for place in places},
        parent_place_dcid="country/USA" if child_place_type else None,
        child_place_type=child_place_type,
    )
    return CachedTable(table_id=table_id, table=table)


def _build_cache(*entries: CachedTable) -> TurnCache:
    """Stores the cached tables in a fresh cache, in order."""
    cache = TurnCache()
    for entry in entries:
        cache.store_fetched(entry)
    return cache


def _build_specification(
    *steps: JsonObject, **extra: JsonValue
) -> AnalysisSpecification:
    """Validates a specification from step objects and top-level fields."""
    payload: JsonObject = {"steps": list(steps), **extra}
    return AnalysisSpecification.model_validate(payload)


def _build_classification(pattern: str) -> QueryClassification:
    """Builds a serviceable classification with the given pattern."""
    return QueryClassification.model_validate(
        {
            "serviceable": True,
            "pattern": pattern,
            "geographic_shape": "child_places",
            "requires_computation": True,
        }
    )


def _list_scripts_and_tables(
    specification: AnalysisSpecification | None,
) -> list[tuple[str, str]]:
    """Lists each step's script and first input, in step order."""
    assert specification is not None
    return [
        (step.script, list_step_inputs(step)[0][1])
        for step in specification.steps
    ]


def _build_state_cohorts() -> TurnCache:
    """Caches two state cohort tables of different variables."""
    return _build_cache(
        _build_table("t1", child_place_type="State"),
        _build_table(
            "t2", variable_dcid="Count_Household", child_place_type="State"
        ),
    )


def test_step_scripts_match_the_analytics_script_names() -> None:
    # Test: Alignment of the step models with `analytics.metrics`.
    # Situation: The `script` literal of each step model, `ScriptName`, and
    #   the scripts the `ScriptMetrics` records declare.
    # Expectation: The step models cover every `ScriptName`, and every
    #   metrics record's script plus `align_cohort` and `reduce_series`,
    #   which produce cohorts rather than metrics.
    step_scripts = {
        get_args(model.model_fields["script"].annotation)[0]
        for model in _STEP_MODELS
    }
    metrics_scripts = {
        metrics.script for metrics in get_args(ScriptMetrics.__value__)
    }
    assert step_scripts == set(get_args(ScriptName.__value__))
    assert step_scripts == metrics_scripts | {"align_cohort", "reduce_series"}


def test_the_declarations_name_the_two_functions_and_their_fields() -> None:
    # Test: `build_specification_declarations`.
    # Situation: Generating the declarations of `submit_specification` and
    #   `report_unavailable`.
    # Expectation: Both are present, in that order, `steps` is the only
    #   required field of the first and `reason` of the second.
    declarations = build_specification_declarations()
    assert [declaration.name for declaration in declarations] == [
        SUBMIT_SPECIFICATION,
        REPORT_UNAVAILABLE,
    ]
    specification_schema = declarations[0].parameters_json_schema
    unavailable_schema = declarations[1].parameters_json_schema
    assert isinstance(specification_schema, dict)
    assert isinstance(unavailable_schema, dict)
    assert specification_schema.get("required") == ["steps"]
    assert unavailable_schema.get("required") == ["reason"]


def test_the_declarations_carry_only_model_facing_descriptions() -> None:
    # Test: The descriptions `build_parameters_schema` keeps.
    # Situation: The `submit_specification` schema, whose models carry
    #   developer docstrings with `Attributes:` sections.
    # Expectation: The schema has no top-level description, and a step
    #   model under `$defs` keeps only its one-line summary.
    schema = build_specification_declarations()[0].parameters_json_schema
    assert isinstance(schema, dict)
    assert "description" not in schema
    definitions = schema["$defs"]
    assert isinstance(definitions, dict)
    assert definitions["RankCohortStep"]["description"] == (
        "Ranks the places of a cohort at its reference date."
    )


def test_every_model_field_carries_a_description() -> None:
    # Test: The model-facing field descriptions.
    # Situation: Every field of `_Step`, each step model,
    #   `AnalysisSpecification`, and `UnavailableReport`.
    # Expectation: Each has a non-empty description, so the text the model
    #   reads cannot silently disappear.
    models: tuple[type[BaseModel], ...] = (
        _Step,
        *_STEP_MODELS,
        AnalysisSpecification,
        UnavailableReport,
    )
    for model in models:
        for field_name, field_info in model.model_fields.items():
            assert field_info.description, (
                f"{model.__name__}.{field_name} is missing a description"
            )


def test_specification_missing_field_scopes_gaps_to_current_turn() -> None:
    # Test: Model-facing description of `AnalysisSpecification.missing`.
    # Situation: The `submit_specification` declaration schema generated for
    #   the discovery loop.
    # Expectation: The `missing` property description scopes entries to the
    #   current turn and prohibits carrying over unavailable indicators from
    #   earlier turns.
    schema = build_specification_declarations()[0].parameters_json_schema
    assert isinstance(schema, dict)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    missing_description = properties["missing"]["description"]
    assert isinstance(missing_description, str)
    assert "current turn" in missing_description
    assert "earlier turns" in missing_description


def test_steps_validate_into_their_script_models_with_defaults() -> None:
    # Test: The discriminated union of steps.
    # Situation: A derived metric over `t2` and `t1`, then a ranking of its
    #   output that omits its direction and coverage.
    # Expectation: Each step validates into its script's model with the
    #   script's defaults applied, the fetched tables come back in order of
    #   first reference, and the scripts are listed in step order.
    specification = _build_specification(
        {
            "step_id": "s1",
            "script": "compute_derived_metric",
            "left": "t2",
            "right": "t1",
            "operation": "per_capita",
            "scale": 100000,
        },
        {"step_id": "s2", "script": "rank_cohort", "table": "s1", "n": 5},
        findings=["Texas leads."],
        focal_places=["geoId/48"],
    )
    first, second = specification.steps
    assert isinstance(first, ComputeDerivedMetricStep)
    assert first.min_coverage == 0.0
    assert isinstance(second, RankCohortStep)
    assert second.direction == "desc"
    assert second.min_coverage == 0.5
    assert specification.list_referenced_table_ids() == ("t2", "t1")
    assert specification.list_script_names() == [
        "compute_derived_metric",
        "rank_cohort",
    ]


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (
            {
                "step_id": "s1",
                "script": "relate_cohorts",
                "target": "t1",
                "by": "t2",
            },
            (("target", "t1"), ("by", "t2")),
        ),
        (
            {
                "step_id": "s1",
                "script": "compute_composition",
                "components": ["t1", "t2"],
                "total": "t3",
            },
            (("components", "t1"), ("components", "t2"), ("total", "t3")),
        ),
        (
            {
                "step_id": "s1",
                "script": "summarize_distribution",
                "table": "t1",
                "weights": "t2",
            },
            (("table", "t1"), ("weights", "t2")),
        ),
        (
            {"step_id": "s1", "script": "rank_cohort", "table": "t1"},
            (("table", "t1"),),
        ),
    ],
    ids=["relation", "composition with total", "weighted", "single table"],
)
def test_step_inputs_are_listed_in_the_order_the_script_takes_them(
    step: JsonObject, expected: tuple[tuple[str, str], ...]
) -> None:
    # Test: `list_step_inputs`.
    # Situation: A relation, a composition with a total, a weighted
    #   distribution, and a ranking.
    # Expectation: The pairs follow the script's argument order, with the
    #   optional total and weights last.
    (parsed,) = _build_specification(step).steps
    assert list_step_inputs(parsed) == expected


def test_find_step_returns_the_step_with_an_id_or_none() -> None:
    # Test: `AnalysisSpecification.find_step`.
    # Situation: A two-step specification, asked for each step id and for
    #   an id no step has.
    # Expectation: Each id returns its step, and the unknown id None.
    specification = AnalysisSpecification.model_validate(
        {
            "steps": [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {"step_id": "s2", "script": "rank_cohort", "table": "s1"},
            ]
        }
    )
    first, second = specification.steps

    assert specification.find_step("s1") is first
    assert specification.find_step("s2") is second
    assert specification.find_step("s3") is None


def test_list_step_table_ids_follows_steps_to_the_tables_they_read() -> None:
    # Test: `list_step_table_ids`.
    # Situation: A ranking of an aligned cohort of `t1`, a relation of a
    #   per-capita table `s3` (derived from `t2` and `t1`) to `t1`, and a
    #   weighted distribution of `t2` by `t1`.
    # Expectation: The ranking reads `t1` through its alignment step, the
    #   relation reads `s3` itself rather than the tables it was derived
    #   from, and the distribution reads both of its tables in input order.
    specification = AnalysisSpecification.model_validate(
        {
            "steps": [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {"step_id": "s2", "script": "rank_cohort", "table": "s1"},
                {
                    "step_id": "s3",
                    "script": "compute_derived_metric",
                    "left": "t2",
                    "right": "t1",
                    "operation": "per_capita",
                },
                {
                    "step_id": "s4",
                    "script": "relate_cohorts",
                    "target": "s3",
                    "by": "t1",
                },
                {
                    "step_id": "s5",
                    "script": "summarize_distribution",
                    "table": "t2",
                    "weights": "t1",
                },
            ]
        }
    )
    steps = {step.step_id: step for step in specification.steps}

    assert list_step_table_ids(specification, steps["s2"]) == ("t1",)
    assert list_step_table_ids(specification, steps["s4"]) == ("s3", "t1")
    assert list_step_table_ids(specification, steps["s5"]) == ("t2", "t1")


def test_list_reference_table_ids_resolves_one_reference() -> None:
    # Test: `list_reference_table_ids`.
    # Situation: The last step of a specification reads a fetched table, an
    #   alignment step, and a derived table, and an alignment step reads
    #   itself.
    # Expectation: The fetched and derived references name themselves, the
    #   alignment step names the table it aligned, and the self-reference
    #   names itself rather than being followed without end.
    specification = AnalysisSpecification.model_validate(
        {
            "steps": [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {
                    "step_id": "s2",
                    "script": "compute_derived_metric",
                    "left": "t2",
                    "right": "t1",
                },
                {"step_id": "s3", "script": "align_cohort", "table": "s3"},
                {
                    "step_id": "s4",
                    "script": "compute_composition",
                    "components": ["t2", "s1", "s2"],
                },
            ]
        }
    )
    _, _, self_reading, reader = specification.steps

    assert list_reference_table_ids(specification, "t2", reader) == ("t2",)
    assert list_reference_table_ids(specification, "s1", reader) == ("t1",)
    assert list_reference_table_ids(specification, "s2", reader) == ("s2",)
    assert list_reference_table_ids(specification, "s3", self_reading) == (
        "s3",
    )


def test_table_id_listing_rejects_a_step_of_another_specification() -> None:
    # Test: The `reader` and `step` checks of the table id listings.
    # Situation: A step of one specification is passed with another.
    # Expectation: Both `list_reference_table_ids` and
    #   `list_step_table_ids` raise a `ValueError` that names the step.
    specification = AnalysisSpecification.model_validate(
        {"steps": [{"step_id": "s1", "script": "rank_cohort", "table": "t1"}]}
    )
    (foreign,) = AnalysisSpecification.model_validate(
        {"steps": [{"step_id": "s1", "script": "rank_cohort", "table": "t2"}]}
    ).steps

    with pytest.raises(ValueError, match="Step s1 is not a step"):
        list_reference_table_ids(specification, "t2", foreign)
    with pytest.raises(ValueError, match="Step s1 is not a step"):
        list_step_table_ids(specification, foreign)


@pytest.mark.parametrize(
    ("script", "fields", "expected"),
    [
        ("align_cohort", {"table": "t1"}, "cohort"),
        (
            "reduce_series",
            {"table": "t1", "metric": "absolute_change"},
            "window_cohort",
        ),
        ("compute_derived_metric", {"left": "t1", "right": "t2"}, "table"),
        ("analyze_timeseries", {"table": "t1"}, "result"),
    ],
)
def test_each_step_reports_what_later_steps_can_read(
    script: str, fields: JsonObject, expected: str
) -> None:
    # Test: `get_step_output_kind`.
    # Situation: An alignment, a reduction, a derived metric, and a series
    #   summary.
    # Expectation: They make a cohort, a window cohort, a table, and only a
    #   result available.
    (step,) = _build_specification(
        {"step_id": "s1", "script": script, **fields}
    ).steps
    assert get_step_output_kind(step) == expected


@pytest.mark.parametrize(
    ("document", "fragment"),
    [
        (
            {"steps": [{"step_id": "s1", "script": "regress", "table": "t1"}]},
            "script",
        ),
        (
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "script": "rank_cohort",
                        "table": "t1",
                        "top_n": 5,
                    }
                ]
            },
            "top_n",
        ),
        ({"steps": []}, "at least 1"),
        (
            {
                "steps": [
                    {
                        "step_id": f"s{index}",
                        "script": "analyze_timeseries",
                        "table": "t1",
                    }
                    for index in range(1, _MAX_SPECIFICATION_STEPS + 2)
                ]
            },
            f"at most {_MAX_SPECIFICATION_STEPS}",
        ),
        (
            {
                "steps": [
                    {
                        "step_id": "step1",
                        "script": "analyze_timeseries",
                        "table": "t1",
                    }
                ]
            },
            "step_id",
        ),
        (
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "script": "analyze_timeseries",
                        "table": "x1",
                    }
                ]
            },
            "table",
        ),
        (
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "script": "rank_cohort",
                        "table": "t1",
                        "direction": "down",
                    }
                ]
            },
            "direction",
        ),
        (
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "script": "compute_derived_metric",
                        "left": "t1",
                        "right": "t2",
                        "operation": "product",
                    }
                ]
            },
            "operation",
        ),
        (
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "script": "compute_composition",
                        "components": ["t1"],
                        "mode": "shares",
                    }
                ]
            },
            "mode",
        ),
        (
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "script": "rank_cohort",
                        "table": "t1",
                        "min_coverage": 1.5,
                    }
                ]
            },
            "min_coverage",
        ),
    ],
    ids=[
        "unknown script",
        "unknown parameter",
        "no steps",
        "too many steps",
        "bad step id",
        "bad reference",
        "bad direction",
        "bad operation",
        "bad mode",
        "coverage above one",
    ],
)
def test_malformed_specifications_are_rejected(
    document: JsonObject, fragment: str
) -> None:
    # Test: Pydantic rejection of malformed model output.
    # Situation: An unknown script, a parameter the script does not take, no
    #   steps, more than the step limit, a step id that is not `s<n>`, a
    #   reference that is neither `t<n>` nor `s<n>`, a direction, operation,
    #   or mode outside its `Literal`, and a coverage above one.
    # Expectation: Each raises `ValidationError` naming the field.
    with pytest.raises(ValidationError) as raised:
        AnalysisSpecification.model_validate(document)
    assert fragment in str(raised.value)


def test_a_consistent_chain_passes_validation() -> None:
    # Test: `validate_specification` on a valid chain.
    # Situation: An alignment of `t1` feeds a ranking and a distribution; a
    #   derived metric of `t1` and `t2`, two variables, feeds a series
    #   summary and a composition of `t2` whose total is the aligned cohort.
    # Expectation: No problem is reported.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    specification = _build_specification(
        {"step_id": "s1", "script": "align_cohort", "table": "t1"},
        {"step_id": "s2", "script": "rank_cohort", "table": "s1"},
        {"step_id": "s3", "script": "summarize_distribution", "table": "s1"},
        {
            "step_id": "s4",
            "script": "compute_derived_metric",
            "left": "t1",
            "right": "t2",
        },
        {"step_id": "s5", "script": "analyze_timeseries", "table": "s4"},
        {
            "step_id": "s6",
            "script": "compute_composition",
            "components": ["t2", "s4"],
            "total": "s1",
        },
    )
    assert validate_specification(specification, cache) is None


def test_a_relation_accepts_an_aligned_cohort_and_a_table() -> None:
    # Test: The inputs `relate_cohorts` accepts.
    # Situation: An alignment of `t1` is related as the target to `t2`, a
    #   table of another variable.
    # Expectation: No problem is reported, and both fetched tables are
    #   listed as referenced.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    specification = _build_specification(
        {"step_id": "s1", "script": "align_cohort", "table": "t1"},
        {
            "step_id": "s2",
            "script": "relate_cohorts",
            "target": "s1",
            "by": "t2",
        },
    )
    assert validate_specification(specification, cache) is None
    assert specification.list_referenced_table_ids() == ("t1", "t2")


@pytest.mark.parametrize(
    ("steps", "fragments"),
    [
        (
            [{"step_id": "s1", "script": "rank_cohort", "table": "t3"}],
            [
                "s1.table references t3, which is not a cached table; the "
                "cached tables are t1, t2."
            ],
        ),
        (
            [
                {"step_id": "s1", "script": "rank_cohort", "table": "s2"},
                {"step_id": "s2", "script": "align_cohort", "table": "t1"},
            ],
            ["s1.table references s2, which is not the output of an earlier"],
        ),
        (
            [{"step_id": "s1", "script": "rank_cohort", "table": "s1"}],
            ["s1.table references the step itself"],
        ),
        (
            [
                {"step_id": "s1", "script": "rank_cohort", "table": "t1"},
                {
                    "step_id": "s2",
                    "script": "summarize_distribution",
                    "table": "s1",
                },
            ],
            ["s2.table references s1, whose script produces only a result"],
        ),
        (
            [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {
                    "step_id": "s2",
                    "script": "analyze_timeseries",
                    "table": "s1",
                },
                {
                    "step_id": "s3",
                    "script": "compute_derived_metric",
                    "left": "s1",
                    "right": "t2",
                },
            ],
            [
                "s2.table references the aligned cohort s1, but "
                "analyze_timeseries",
                "s3.left references the aligned cohort s1, but "
                "compute_derived_metric",
            ],
        ),
        (
            [
                {"step_id": "s1", "script": "rank_cohort", "table": "t1"},
                {"step_id": "s1", "script": "rank_cohort", "table": "t2"},
            ],
            ["step_id s1 is used more than once", "step 2 must be s2"],
        ),
        (
            [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {"step_id": "s2", "script": "rank_cohort", "table": "t2"},
            ],
            ["s1 (align_cohort) is not used by a later step"],
        ),
    ],
    ids=[
        "dangling table",
        "forward reference",
        "self reference",
        "result as input",
        "cohort into table-only scripts",
        "duplicate step id",
        "unused alignment",
    ],
)
def test_inconsistent_references_are_reported(
    steps: list[JsonObject], fragments: list[str]
) -> None:
    # Test: Reference and step-id problems.
    # Situation: A table that was never fetched, a reference to a later
    #   step, a step that references itself, a result-only step used as an
    #   input, an aligned cohort fed to the two table-only scripts, a
    #   repeated step id, and an alignment no step reads.
    # Expectation: Every problem is reported, one per line, naming the step
    #   field and the reference, with the cached table ids listed for a
    #   dangling table.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    problems = validate_specification(_build_specification(*steps), cache)
    assert problems is not None
    for fragment in fragments:
        assert fragment in problems
    assert len(problems.splitlines()) == len(fragments)


@pytest.mark.parametrize(
    ("steps", "problem"),
    [
        (
            [
                {
                    "step_id": "s1",
                    "script": "relate_cohorts",
                    "target": "t1",
                    "by": "t1",
                },
            ],
            "s1 (relate_cohorts) uses one table as both target and by "
            "(t1 and t1); name two different tables.",
        ),
        (
            [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {
                    "step_id": "s2",
                    "script": "relate_cohorts",
                    "target": "s1",
                    "by": "t1",
                },
            ],
            "s2 (relate_cohorts) uses one table as both target and by "
            "(s1 and t1); name two different tables.",
        ),
        (
            [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {
                    "step_id": "s2",
                    "script": "relate_cohorts",
                    "target": "s1",
                    "by": "t2",
                },
            ],
            "s2 (relate_cohorts) reads Count_Person from both t1 and t2; "
            "name tables of different variables.",
        ),
        (
            [
                {
                    "step_id": "s1",
                    "script": "relate_cohorts",
                    "target": "t1",
                    "by": "t2",
                },
            ],
            "s1 (relate_cohorts) reads Count_Person from both t1 and t2; "
            "name tables of different variables.",
        ),
    ],
    ids=[
        "one table",
        "a table and its alignment",
        "one variable through an alignment",
        "two tables of one variable",
    ],
)
def test_a_relation_of_a_variable_to_itself_is_reported(
    steps: list[JsonObject], problem: str
) -> None:
    # Test: The distinct-inputs check of `relate_cohorts`.
    # Situation: Both cached tables measure `Count_Person`. A relation names
    #   one table twice, a table and its own alignment, an alignment of `t1`
    #   and `t2`, and `t1` and `t2` directly.
    # Expectation: Exactly one problem is reported for each, naming the
    #   step, its two references, and the correction.
    cache = _build_cache(_build_table("t1"), _build_table("t2"))
    problems = validate_specification(_build_specification(*steps), cache)
    assert problems == problem


@pytest.mark.parametrize(
    ("steps", "problem"),
    [
        (
            [
                {
                    "step_id": "s1",
                    "script": "compute_derived_metric",
                    "left": "t1",
                    "right": "t1",
                },
            ],
            "s1 (compute_derived_metric) uses one table as both left and "
            "right (t1 and t1); name two different tables.",
        ),
        (
            [
                {
                    "step_id": "s1",
                    "script": "compute_derived_metric",
                    "left": "t1",
                    "right": "t3",
                },
            ],
            "s1 (compute_derived_metric) reads Count_Person from both t1 and "
            "t3; name tables of different variables.",
        ),
        (
            [
                {
                    "step_id": "s1",
                    "script": "compute_composition",
                    "components": ["t1", "t2", "t1"],
                },
            ],
            "s1 (compute_composition) lists one table twice in components "
            "(t1 and t1); name different tables.",
        ),
        (
            [
                {
                    "step_id": "s1",
                    "script": "compute_composition",
                    "components": ["t1", "t2"],
                    "total": "t2",
                },
            ],
            "s1 (compute_composition) uses one table as both components and "
            "total (t2 and t2); name two different tables.",
        ),
        (
            [
                {"step_id": "s1", "script": "align_cohort", "table": "t1"},
                {
                    "step_id": "s2",
                    "script": "compute_composition",
                    "components": ["s1", "t1"],
                },
            ],
            "s2 (compute_composition) lists one table twice in components "
            "(s1 and t1); name different tables.",
        ),
        (
            [
                {
                    "step_id": "s1",
                    "script": "compute_composition",
                    "components": ["t1", "t2"],
                    "total": "t3",
                },
            ],
            "s1 (compute_composition) reads Count_Person from both t1 and "
            "t3; name tables of different variables.",
        ),
    ],
    ids=[
        "derived from one table",
        "derived from one variable",
        "a repeated component",
        "the total among the components",
        "a component and its alignment",
        "a total of a component's variable",
    ],
)
def test_derived_and_composition_steps_need_distinct_inputs(
    steps: list[JsonObject], problem: str
) -> None:
    # Test: The distinct-inputs check of `compute_derived_metric` and
    #   `compute_composition`.
    # Situation: `t1` and `t3` measure `Count_Person` and `t2`
    #   `Count_Household`. Each step repeats a table, directly or through an
    #   alignment, or reads `Count_Person` twice.
    # Expectation: Exactly one problem is reported for each, naming the
    #   step, the repeated references, and the correction.
    cache = _build_cache(
        _build_table("t1"),
        _build_table("t2", variable_dcid="Count_Household"),
        _build_table("t3"),
    )
    problems = validate_specification(_build_specification(*steps), cache)
    assert problems == problem


@pytest.mark.parametrize(
    ("parameters", "problem"),
    [
        (
            {"operation": "difference", "scale": 100},
            "s1.scale applies only to per_capita and ratio, not difference.",
        ),
        (
            {"operation": "ratio", "scale": 0},
            "s1.scale must be a finite number above zero.",
        ),
        (
            {"operation": "per_capita", "scale": -1000},
            "s1.scale must be a finite number above zero.",
        ),
        (
            {"derived_variable_dcid": "bad id"},
            "s1.derived_variable_dcid must be a valid DCID.",
        ),
        (
            {
                "operation": "ratio",
                "scale": 100,
                "derived_variable_dcid": "Ratio_Person_Household",
            },
            None,
        ),
    ],
    ids=[
        "scale of an unscaled operation",
        "zero scale",
        "negative scale",
        "invalid derived variable id",
        "valid scale and id",
    ],
)
def test_derived_metric_parameters_are_checked_before_the_run(
    parameters: JsonObject, problem: str | None
) -> None:
    # Test: The `compute_derived_metric` parameter check.
    # Situation: A derived step over two variables sets a scale on an
    #   operation without one, a scale of zero, a negative scale, an id that
    #   is not a DCID, and a valid scale and id.
    # Expectation: Each invalid parameter is reported by field, without the
    #   value the model sent; the valid step passes.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    step: JsonObject = {
        "step_id": "s1",
        "script": "compute_derived_metric",
        "left": "t1",
        "right": "t2",
        **parameters,
    }
    problems = validate_specification(_build_specification(step), cache)
    assert problems == problem


@pytest.mark.parametrize(
    ("step", "extra", "problem"),
    [
        (
            {
                "step_id": "s1",
                "script": "rank_cohort",
                "table": "t1",
                "focal_places": ["geoId/06", "geo Id/48"],
            },
            {},
            "s1.focal_places must hold DCIDs, but entry 2 of 2 is not a "
            "valid DCID.",
        ),
        (
            {
                "step_id": "s1",
                "script": "analyze_timeseries",
                "table": "t1",
                "places": ["bad\nplace"],
            },
            {},
            "s1.places must hold DCIDs, but entry 1 of 1 is not a valid DCID.",
        ),
        (
            {"step_id": "s1", "script": "rank_cohort", "table": "t1"},
            {"focal_places": ["", "geoId/06"]},
            "focal_places must hold DCIDs, but entry 1 of 2 is not a valid "
            "DCID.",
        ),
    ],
    ids=["step focal places", "step places", "specification focal places"],
)
def test_an_invalid_place_is_reported_by_position(
    step: JsonObject, extra: JsonObject, problem: str
) -> None:
    # Test: Place DCID validation at the model-output boundary.
    # Situation: A step focal place with a space, a step place with a
    #   newline, and an empty specification-level focal place.
    # Expectation: The single problem names the field and the entry's
    #   position and never repeats the string the model sent.
    cache = _build_cache(_build_table("t1"))
    problems = validate_specification(
        _build_specification(step, **extra), cache
    )
    assert problems == problem


@pytest.mark.parametrize(
    ("step", "problem"),
    [
        (
            {
                "step_id": "s1",
                "script": "rank_cohort",
                "table": "t1",
                "target_date": "2023/01",
            },
            "s1.target_date must be a YYYY, YYYY-MM, or YYYY-MM-DD date.",
        ),
        (
            {
                "step_id": "s1",
                "script": "relate_cohorts",
                "target": "t1",
                "by": "t2",
                "by_date": "2021-02-29",
            },
            "s1.by_date must be a YYYY, YYYY-MM, or YYYY-MM-DD date.",
        ),
        (
            {
                "step_id": "s1",
                "script": "analyze_timeseries",
                "table": "t1",
                "start_date": "2020",
                "end_date": "2019-06",
            },
            "s1.start_date is after s1.end_date.",
        ),
        (
            {
                "step_id": "s1",
                "script": "compute_derived_metric",
                "left": "t1",
                "right": "t2",
                "end_date": "last year",
            },
            "s1.end_date must be a YYYY, YYYY-MM, or YYYY-MM-DD date.",
        ),
    ],
    ids=["slash date", "no such day", "inverted window", "words"],
)
def test_an_invalid_date_is_reported_by_field(
    step: JsonObject, problem: str
) -> None:
    # Test: Date validation at the model-output boundary.
    # Situation: A ranking date with slashes, a relation date on a day that
    #   does not exist, a series window whose start follows its end, and a
    #   derived-metric bound written in words.
    # Expectation: The single problem names the step field and never
    #   repeats the date the model sent.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    problems = validate_specification(_build_specification(step), cache)
    assert problems == problem


def test_the_full_unavailable_report_renders_every_part_in_order() -> None:
    # Test: `UnavailableReport.format_note` with every field set.
    # Situation: A reason, two searched indicators, one place, and one
    #   related indicator.
    # Expectation: The note states the reason, then the searches, the
    #   places, and the related data, each list in full.
    report = UnavailableReport(
        searched_indicators=["happiness index", "Count_Smile"],
        searched_places=["country/FRA"],
        reason="Data Commons has no happiness index.",
        related_available=["Life expectancy"],
    )
    assert report.format_note() == (
        "Data Commons has no happiness index. Searched: happiness index, "
        "Count_Smile. Places: country/FRA. Related data available: Life "
        "expectancy."
    )


def test_a_bare_unavailable_report_renders_its_reason() -> None:
    # Test: `UnavailableReport.format_note` with only a reason.
    # Situation: A report whose lists are empty.
    # Expectation: The note is the reason alone.
    assert UnavailableReport(reason="Nothing.").format_note() == "Nothing."


def test_an_unavailable_report_needs_a_reason() -> None:
    # Test: The `reason` constraint of `UnavailableReport`.
    # Situation: A report with an empty reason.
    # Expectation: Validation fails.
    with pytest.raises(ValidationError):
        UnavailableReport(reason="")


@pytest.mark.parametrize(
    ("pattern", "script"),
    [
        ("top_n_ranking", "rank_cohort"),
        ("distribution", "summarize_distribution"),
        ("single_point", "rank_cohort"),
        ("trend_delta", "rank_cohort"),
        ("composition", "rank_cohort"),
        ("sequential_stages", "rank_cohort"),
        ("exploratory", "rank_cohort"),
    ],
)
def test_the_default_specification_runs_one_step_per_table(
    pattern: str, script: str
) -> None:
    # Test: `build_default_specification` per pattern.
    # Situation: Two state cohort tables are cached, under each pattern
    #   other than a correlation.
    # Expectation: Each table gets one step in fetch order, running the
    #   pattern's script: a distribution summary for a distribution
    #   question, and a ranking of the child-place cohort for every other
    #   pattern, including a composition or stages question, whose fetched
    #   tables may hold only some components.
    cache = _build_state_cohorts()
    specification = build_default_specification(
        _build_classification(pattern), cache
    )
    assert _list_scripts_and_tables(specification) == [
        (script, "t1"),
        (script, "t2"),
    ]
    assert specification is not None
    assert validate_specification(specification, cache) is None


def test_the_default_keeps_every_non_empty_table_in_fetch_order() -> None:
    # Test: The default for a ranking question.
    # Situation: Under `top_n_ranking`, the cache holds a county income
    #   cohort (`t1`), ten named counties (`t2`), an empty table (`t3`), and
    #   a county diabetes cohort (`t4`).
    # Expectation: `t1`, `t2`, and `t4` are ranked in that order, and `t3`
    #   has no step. `t2` is ranked because ten places can be ranked.
    tail = tuple(f"geoId/{index:05d}" for index in range(10))
    cache = _build_cache(
        _build_table(
            "t1",
            ("a", "b", "c", "d"),
            variable_dcid="Median_Income_Household",
            child_place_type="County",
        ),
        _build_table("t2", tail, variable_dcid="Percent_Person_WithDiabetes"),
        _build_table("t3", (), variable_dcid="Percent_Person_WithDiabetes"),
        _build_table(
            "t4",
            ("a", "b", "c"),
            variable_dcid="Percent_Person_WithDiabetes",
            child_place_type="County",
        ),
    )
    specification = build_default_specification(
        _build_classification("top_n_ranking"), cache
    )
    assert _list_scripts_and_tables(specification) == [
        ("rank_cohort", "t1"),
        ("rank_cohort", "t2"),
        ("rank_cohort", "t4"),
    ]


@pytest.mark.parametrize(
    ("pattern", "table", "script"),
    [
        ("distribution", _build_table("t1", ("a", "b")), "analyze_timeseries"),
        (
            "trend_delta",
            _build_table("t1", ("a", "b"), child_place_type="County"),
            "rank_cohort",
        ),
        (
            "trend_delta",
            _build_table("t1", ("a", "b", "c")),
            "analyze_timeseries",
        ),
        (
            "single_point",
            _build_table(
                "t1",
                tuple(f"p{index}" for index in range(NAMED_PLACE_SERIES_LIMIT)),
            ),
            "analyze_timeseries",
        ),
        (
            "single_point",
            _build_table(
                "t1",
                tuple(
                    f"p{index}" for index in range(NAMED_PLACE_SERIES_LIMIT + 1)
                ),
            ),
            "rank_cohort",
        ),
    ],
    ids=[
        "distribution of two places",
        "trend of a county cohort",
        "trend of three named places",
        "single point at the series limit",
        "single point above the series limit",
    ],
)
def test_the_pattern_script_applies_only_to_a_table_of_its_shape(
    pattern: str, table: CachedTable, script: str
) -> None:
    # Test: The shape checks of the default specification.
    # Situation: Two places under `distribution`; a county cohort and three
    #   named places under `trend_delta`; and `NAMED_PLACE_SERIES_LIMIT`
    #   named places and one more under `single_point`.
    # Expectation: Two places get a series summary rather than a
    #   distribution; a county cohort is ranked; three named places keep
    #   their series summary; and named places are ranked only above the
    #   limit at which a fetch treats them as a cohort.
    specification = build_default_specification(
        _build_classification(pattern), _build_cache(table)
    )
    assert _list_scripts_and_tables(specification) == [(script, "t1")]


def test_the_default_keeps_the_earliest_tables_within_the_step_limit() -> None:
    # Test: The step limit of the default specification.
    # Situation: One more non-empty table than the step limit is cached and
    #   no classification is available.
    # Expectation: The earliest-fetched tables are ranked and the latest is
    #   dropped.
    cache = _build_cache(
        *(
            _build_table(f"t{index}", variable_dcid=f"Var_{index}")
            for index in range(1, _MAX_SPECIFICATION_STEPS + 2)
        )
    )
    specification = build_default_specification(None, cache)
    assert _list_scripts_and_tables(specification) == [
        ("rank_cohort", f"t{index}")
        for index in range(1, _MAX_SPECIFICATION_STEPS + 1)
    ]


def test_a_correlation_default_relates_two_tables_of_one_cohort() -> None:
    # Test: The correlation default.
    # Situation: Under `correlation`, two state cohort tables of different
    #   variables are cached.
    # Expectation: The tables are related first, with the earlier table as
    #   `by` and the default group size, followed by a ranking of each.
    cache = _build_state_cohorts()
    specification = build_default_specification(
        _build_classification("correlation"), cache
    )
    assert specification is not None
    assert validate_specification(specification, cache) is None
    relation = specification.steps[0]
    assert isinstance(relation, RelateCohortsStep)
    assert (relation.target, relation.by, relation.n) == (
        "t2",
        "t1",
        DEFAULT_MAX_ENTRIES_PER_END,
    )
    assert _list_scripts_and_tables(specification)[1:] == [
        ("rank_cohort", "t1"),
        ("rank_cohort", "t2"),
    ]


def test_a_correlation_default_keeps_the_relation_within_the_limit() -> None:
    # Test: The step limit with a relation.
    # Situation: Under `correlation`, as many state cohort tables as the step
    #   limit are cached.
    # Expectation: The relation keeps the first step and the earliest tables
    #   fill the rest.
    cache = _build_cache(
        *(
            _build_table(
                f"t{index}",
                variable_dcid=f"Var_{index}",
                child_place_type="State",
            )
            for index in range(1, _MAX_SPECIFICATION_STEPS + 1)
        )
    )
    specification = build_default_specification(
        _build_classification("correlation"), cache
    )
    assert specification is not None
    assert specification.list_script_names()[0] == "relate_cohorts"
    assert _list_scripts_and_tables(specification)[1:] == [
        ("rank_cohort", f"t{index}")
        for index in range(1, _MAX_SPECIFICATION_STEPS)
    ]


def test_a_correlation_default_relates_only_one_cohort() -> None:
    # Test: Tables of different cohorts under `correlation`.
    # Situation: A state cohort and a county cohort are cached.
    # Expectation: No relation is built; each table is ranked.
    cache = _build_cache(
        _build_table("t1", child_place_type="State"),
        _build_table(
            "t2", variable_dcid="Count_Household", child_place_type="County"
        ),
    )
    specification = build_default_specification(
        _build_classification("correlation"), cache
    )
    assert _list_scripts_and_tables(specification) == [
        ("rank_cohort", "t1"),
        ("rank_cohort", "t2"),
    ]


def test_a_correlation_default_never_relates_a_variable_to_itself() -> None:
    # Test: Same-variable tables under `correlation`.
    # Situation: The cache holds diabetes (`t1`), diabetes refetched from
    #   another facet (`t2`), and income (`t3`), all across the states.
    # Expectation: The relation pairs `t1` with `t3`, the earliest two tables
    #   of different variables.
    cache = _build_cache(
        _build_table("t1", variable_dcid="Diabetes", child_place_type="State"),
        _build_table("t2", variable_dcid="Diabetes", child_place_type="State"),
        _build_table("t3", variable_dcid="Income", child_place_type="State"),
    )
    specification = build_default_specification(
        _build_classification("correlation"), cache
    )
    assert specification is not None
    relation = specification.steps[0]
    assert isinstance(relation, RelateCohortsStep)
    assert (relation.target, relation.by) == ("t3", "t1")


def test_a_correlation_default_relates_named_places_with_partial_data() -> None:
    # Test: The cohort identity of named places.
    # Situation: Under `correlation`, diabetes (`t1`) and income (`t2`) are
    #   fetched for the same four named places; income has no data for one.
    # Expectation: The two share a cohort by their requested places, so they
    #   are related, leaving the gap to the relation's coverage check.
    places = ("a", "b", "c", "d")
    cache = _build_cache(
        _build_table("t1", places, variable_dcid="Diabetes"),
        _build_table(
            "t2",
            places,
            variable_dcid="Income",
            places_with_data=("a", "b", "c"),
        ),
    )
    specification = build_default_specification(
        _build_classification("correlation"), cache
    )
    assert specification is not None
    relation = specification.steps[0]
    assert isinstance(relation, RelateCohortsStep)
    assert (relation.target, relation.by) == ("t2", "t1")


@pytest.mark.parametrize(
    ("first_places", "second_places", "is_related"),
    [
        (("a", "b"), ("b", "c"), False),
        (("a", "b", "c"), ("b", "c", "d"), True),
    ],
    ids=["one shared place", "two shared places"],
)
def test_a_correlation_default_needs_two_shared_places(
    first_places: tuple[str, ...],
    second_places: tuple[str, ...],
    is_related: bool,
) -> None:
    # Test: The shared-place minimum of the default relation.
    # Situation: Under `correlation`, two state cohort tables of different
    #   variables have data for one common place, and for two.
    # Expectation: One shared place, which `relate_cohorts` always refuses,
    #   gets no relation step; two shared places are related.
    cache = _build_cache(
        _build_table("t1", first_places, child_place_type="State"),
        _build_table(
            "t2",
            second_places,
            variable_dcid="Count_Household",
            child_place_type="State",
        ),
    )
    specification = build_default_specification(
        _build_classification("correlation"), cache
    )
    assert specification is not None
    has_relation = specification.list_script_names()[0] == "relate_cohorts"
    assert has_relation is is_related


def test_the_default_without_a_relation_ranks_each_table() -> None:
    # Test: `should_relate=False`.
    # Situation: Under `correlation`, two state cohort tables of different
    #   variables are cached.
    # Expectation: Only the per-table steps are built.
    specification = build_default_specification(
        _build_classification("correlation"),
        _build_state_cohorts(),
        should_relate=False,
    )
    assert _list_scripts_and_tables(specification) == [
        ("rank_cohort", "t1"),
        ("rank_cohort", "t2"),
    ]


def test_the_default_leaves_out_excluded_tables() -> None:
    # Test: `excluded_table_ids`.
    # Situation: Under `correlation`, three state cohort tables of different
    #   variables are cached and `t1` is excluded.
    # Expectation: The relation pairs `t2` with `t3`, and only those two are
    #   ranked.
    cache = _build_cache(
        _build_table("t1", variable_dcid="Diabetes", child_place_type="State"),
        _build_table("t2", variable_dcid="Income", child_place_type="State"),
        _build_table("t3", variable_dcid="Poverty", child_place_type="State"),
    )
    specification = build_default_specification(
        _build_classification("correlation"),
        cache,
        excluded_table_ids=frozenset({"t1"}),
    )
    assert specification is not None
    relation = specification.steps[0]
    assert isinstance(relation, RelateCohortsStep)
    assert (relation.target, relation.by) == ("t3", "t2")
    assert _list_scripts_and_tables(specification)[1:] == [
        ("rank_cohort", "t2"),
        ("rank_cohort", "t3"),
    ]


def test_the_default_is_none_when_every_table_is_excluded() -> None:
    # Test: `excluded_table_ids` covering every table.
    # Situation: Both cached tables are excluded.
    # Expectation: There is no default.
    specification = build_default_specification(
        None, _build_state_cohorts(), excluded_table_ids=frozenset({"t1", "t2"})
    )
    assert specification is None


def test_the_default_without_a_classification_follows_the_shape() -> None:
    # Test: The default without a classification.
    # Situation: The only cached table covers two named places.
    # Expectation: The table gets a series summary.
    specification = build_default_specification(
        None, _build_cache(_build_table("t1", ("a", "b")))
    )
    assert _list_scripts_and_tables(specification) == [
        ("analyze_timeseries", "t1")
    ]


def test_a_composition_default_ranks_each_table() -> None:
    # Test: The composition fallback.
    # Situation: Under `composition`, two tables of three named places each
    #   are cached.
    # Expectation: Each table is ranked; no composition is attempted.
    specification = build_default_specification(
        _build_classification("composition"),
        _build_cache(
            _build_table("t1", unit="Person"),
            _build_table("t2", unit="USDollar"),
        ),
    )
    assert _list_scripts_and_tables(specification) == [
        ("rank_cohort", "t1"),
        ("rank_cohort", "t2"),
    ]


def test_the_default_is_none_when_no_table_has_rows() -> None:
    # Test: The default over empty tables.
    # Situation: The only cached table has no rows.
    # Expectation: There is no default.
    cache = _build_cache(_build_table("t1", ()))
    assert build_default_specification(None, cache) is None


def _build_places(count: int) -> tuple[str, ...]:
    """Returns `count` distinct place DCIDs."""
    return tuple(f"geoId/{index:02d}" for index in range(count))


def _build_reduction(step_id: str = "s1", table: str = "t1") -> JsonObject:
    """Builds a `reduce_series` step of the change over the window."""
    return {
        "step_id": step_id,
        "script": "reduce_series",
        "table": table,
        "metric": "absolute_change",
    }


def test_a_reduction_validates_with_its_defaults() -> None:
    # Test: The `reduce_series` step model.
    # Situation: A reduction naming only its table and metric.
    # Expectation: It validates into `ReduceSeriesStep` with no places, an
    #   open window, and the default coverage.
    (step,) = _build_specification(_build_reduction()).steps
    assert isinstance(step, ReduceSeriesStep)
    assert step.metric == "absolute_change"
    assert (step.places, step.start_date, step.end_date) == (None, None, None)
    assert step.min_coverage == 0.5


@pytest.mark.parametrize(
    "consumer",
    [
        {"step_id": "s2", "script": "rank_cohort", "table": "s1"},
        {"step_id": "s2", "script": "summarize_distribution", "table": "s1"},
        {
            "step_id": "s2",
            "script": "summarize_distribution",
            "table": "s1",
            "weights": "t2",
        },
        {
            "step_id": "s2",
            "script": "relate_cohorts",
            "target": "s1",
            "by": "t2",
        },
        {
            "step_id": "s2",
            "script": "relate_cohorts",
            "target": "t2",
            "by": "s1",
        },
    ],
    ids=[
        "ranking",
        "distribution",
        "distribution weighted by a table",
        "relation target",
        "relation by",
    ],
)
def test_a_window_cohort_feeds_the_single_value_cohort_inputs(
    consumer: JsonObject,
) -> None:
    # Test: The inputs that accept a `reduce_series` output.
    # Situation: A reduction of `t1` read by the table of a ranking or a
    #   distribution, or by either side of a relation to `t2`.
    # Expectation: No problem is reported.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    specification = _build_specification(_build_reduction(), consumer)
    assert validate_specification(specification, cache) is None


@pytest.mark.parametrize(
    ("consumer", "fragment"),
    [
        (
            {"step_id": "s2", "script": "align_cohort", "table": "s1"},
            "s2.table references the window cohort s1",
        ),
        (
            _build_reduction("s2", "s1"),
            "s2.table references the window cohort s1",
        ),
        (
            {"step_id": "s2", "script": "analyze_timeseries", "table": "s1"},
            "s2.table references the window cohort s1",
        ),
        (
            {
                "step_id": "s2",
                "script": "compute_derived_metric",
                "left": "s1",
                "right": "t2",
            },
            "s2.left references the window cohort s1",
        ),
        (
            {
                "step_id": "s2",
                "script": "compute_composition",
                "components": ["s1", "t2"],
            },
            "s2.components references the window cohort s1",
        ),
        (
            {
                "step_id": "s2",
                "script": "summarize_distribution",
                "table": "t2",
                "weights": "s1",
            },
            "s2.weights references the window cohort s1",
        ),
    ],
    ids=[
        "alignment",
        "reduction",
        "series summary",
        "derived metric",
        "composition",
        "distribution weights",
    ],
)
def test_a_window_cohort_is_refused_by_other_inputs(
    consumer: JsonObject, fragment: str
) -> None:
    # Test: The inputs that refuse a `reduce_series` output.
    # Situation: A reduction of `t1` read by an alignment, another
    #   reduction, a series summary, a derived metric, a composition, or the
    #   weights of a distribution.
    # Expectation: A problem names the step field and the window cohort and
    #   lists the inputs that accept it; an alignment or reduction that
    #   reads it is also reported as unused.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    problems = validate_specification(
        _build_specification(_build_reduction(), consumer), cache
    )
    assert problems is not None
    assert problems.splitlines()[0] == (
        f"{fragment}; a reduce_series output can only be the table of "
        "rank_cohort or summarize_distribution, or the target or by of "
        "relate_cohorts."
    )


@pytest.mark.parametrize(
    ("consumer", "date_field"),
    [
        (
            {
                "step_id": "s2",
                "script": "rank_cohort",
                "table": "s1",
                "target_date": "2024",
            },
            "s2.table references the window cohort s1, which spans a date "
            "window, so s2.target_date must be omitted.",
        ),
        (
            {
                "step_id": "s2",
                "script": "summarize_distribution",
                "table": "s1",
                "target_date": "2024",
            },
            "s2.table references the window cohort s1, which spans a date "
            "window, so s2.target_date must be omitted.",
        ),
        (
            {
                "step_id": "s2",
                "script": "relate_cohorts",
                "target": "s1",
                "by": "t2",
                "target_date": "2024",
            },
            "s2.target references the window cohort s1, which spans a date "
            "window, so s2.target_date must be omitted.",
        ),
        (
            {
                "step_id": "s2",
                "script": "relate_cohorts",
                "target": "t2",
                "by": "s1",
                "by_date": "2024",
            },
            "s2.by references the window cohort s1, which spans a date "
            "window, so s2.by_date must be omitted.",
        ),
    ],
    ids=["ranking", "distribution", "relation target", "relation by"],
)
def test_a_window_cohort_input_takes_no_single_date(
    consumer: JsonObject, date_field: str
) -> None:
    # Test: The single date of an input that reads a window cohort.
    # Situation: A ranking, a distribution, or a relation reads a
    #   reduction of `t1` and names a single date for that input.
    # Expectation: The one problem names the input and the date field to
    #   omit.
    cache = _build_cache(
        _build_table("t1"), _build_table("t2", variable_dcid="Count_Household")
    )
    problems = validate_specification(
        _build_specification(_build_reduction(), consumer), cache
    )
    assert problems == date_field


def test_an_unused_reduction_is_reported() -> None:
    # Test: A `reduce_series` step no later step reads.
    # Situation: A reduction of `t1` followed by a ranking of `t1` itself.
    # Expectation: The one problem names the reduction and the scripts that
    #   can read it.
    cache = _build_cache(_build_table("t1"))
    problems = validate_specification(
        _build_specification(
            _build_reduction(),
            {"step_id": "s2", "script": "rank_cohort", "table": "t1"},
        ),
        cache,
    )
    assert problems == (
        "s1 (reduce_series) is not used by a later step; a reduction "
        "produces no result on its own, so reference it from rank_cohort, "
        "summarize_distribution, or relate_cohorts, or remove it."
    )


def test_a_reduction_of_a_table_beside_its_own_table_is_reported() -> None:
    # Test: Distinct inputs followed through a reduction.
    # Situation: A relation reads a reduction of `t1` as its target and
    #   `t1` itself as its `by`.
    # Expectation: The problem names both references as one table.
    cache = _build_cache(_build_table("t1"))
    problems = validate_specification(
        _build_specification(
            _build_reduction(),
            {
                "step_id": "s2",
                "script": "relate_cohorts",
                "target": "s1",
                "by": "t1",
            },
        ),
        cache,
    )
    assert problems == (
        "s2 (relate_cohorts) uses one table as both target and by (s1 and "
        "t1); name two different tables."
    )


@pytest.mark.parametrize(
    ("step", "fragment"),
    [
        (
            {
                "step_id": "s1",
                "script": "rank_cohort",
                "table": "t1",
                "n": MAX_RANK_ENTRIES_PER_END + 1,
            },
            "n",
        ),
        (
            {
                "step_id": "s1",
                "script": "relate_cohorts",
                "target": "t1",
                "by": "t2",
                "n": MAX_RANK_ENTRIES_PER_END + 1,
            },
            "n",
        ),
        (
            {
                "step_id": "s1",
                "script": "rank_cohort",
                "table": "t1",
                "focal_places": list(_build_places(MAX_FOCAL_PLACES + 1)),
            },
            "focal_places",
        ),
        (
            {
                "step_id": "s1",
                "script": "summarize_distribution",
                "table": "t1",
                "focal_places": list(_build_places(MAX_FOCAL_PLACES + 1)),
            },
            "focal_places",
        ),
        (
            {
                "step_id": "s1",
                "script": "analyze_timeseries",
                "table": "t1",
                "places": list(_build_places(MAX_STANDALONE_SERIES_PLACES + 1)),
            },
            "places",
        ),
        (
            {
                "step_id": "s1",
                "script": "compute_composition",
                "components": ["t1", "t2"],
                "places": list(_build_places(MAX_COMPOSITION_PLACES + 1)),
            },
            "places",
        ),
        (
            {
                "step_id": "s1",
                "script": "analyze_timeseries",
                "table": "t1",
                "places": [],
            },
            "places",
        ),
        (
            {**_build_reduction(), "places": []},
            "places",
        ),
    ],
    ids=[
        "ranking n",
        "relation n",
        "ranking focal places",
        "distribution focal places",
        "series places",
        "composition places",
        "empty series places",
        "empty reduction places",
    ],
)
def test_step_lists_and_counts_are_capped_by_the_schema(
    step: JsonObject, fragment: str
) -> None:
    # Test: The schema bounds on step counts and place lists.
    # Situation: One more entry per end than `MAX_RANK_ENTRIES_PER_END`, one
    #   more focal place than `MAX_FOCAL_PLACES`, one more place than the
    #   series or composition cap, or an empty place list.
    # Expectation: Each raises `ValidationError` naming the field.
    with pytest.raises(ValidationError) as raised:
        _build_specification(step)
    assert fragment in str(raised.value)


def test_the_specification_focal_places_are_capped() -> None:
    # Test: The schema bound on the specification's own focal places.
    # Situation: One more focal place than `MAX_FOCAL_PLACES`, and exactly
    #   that many.
    # Expectation: The first raises `ValidationError` naming the field; the
    #   second validates.
    step: JsonObject = {"step_id": "s1", "script": "rank_cohort", "table": "t1"}
    with pytest.raises(ValidationError, match="focal_places"):
        _build_specification(
            step, focal_places=list(_build_places(MAX_FOCAL_PLACES + 1))
        )
    capped = _build_specification(
        step, focal_places=list(_build_places(MAX_FOCAL_PLACES))
    )
    assert len(capped.focal_places) == MAX_FOCAL_PLACES


def test_the_specification_related_topics_are_capped() -> None:
    # Test: The schema bound on the specification's related topics.
    # Situation: One more related topic than `MAX_RELATED_TOPICS`, and
    #   exactly that many.
    # Expectation: The first raises `ValidationError` naming the field; the
    #   second validates.
    step: JsonObject = {"step_id": "s1", "script": "rank_cohort", "table": "t1"}
    topics: list[JsonValue] = [
        f"topic {number} in Japan" for number in range(10)
    ]
    with pytest.raises(ValidationError, match="related"):
        _build_specification(step, related=topics[: MAX_RELATED_TOPICS + 1])
    capped = _build_specification(step, related=topics[:MAX_RELATED_TOPICS])
    assert len(capped.related) == MAX_RELATED_TOPICS


@pytest.mark.parametrize(
    ("place_count", "places", "is_valid"),
    [
        (MAX_STANDALONE_SERIES_PLACES, None, True),
        (MAX_STANDALONE_SERIES_PLACES + 1, None, False),
        (MAX_STANDALONE_SERIES_PLACES + 1, ["geoId/00", "geoId/01"], True),
    ],
    ids=["at the cap", "above the cap", "above the cap with places"],
)
def test_a_series_summary_without_places_is_capped(
    place_count: int, places: list[str] | None, is_valid: bool
) -> None:
    # Test: The place cap of `analyze_timeseries` against the cache.
    # Situation: A series summary of `t1`, which covers ten or eleven
    #   places, without places or with two of them.
    # Expectation: Ten places, or two named places, pass; eleven places
    #   without `places` report the count, the cap, and the reduction to
    #   use instead.
    cache = _build_cache(_build_table("t1", _build_places(place_count)))
    step: JsonObject = {
        "step_id": "s1",
        "script": "analyze_timeseries",
        "table": "t1",
    }
    if places is not None:
        step["places"] = list(places)
    problems = validate_specification(_build_specification(step), cache)
    if is_valid:
        assert problems is None
    else:
        assert problems == (
            "s1 (analyze_timeseries) on t1 covers 11 places, more than the "
            "10 it summarizes without places; for a change across a cohort, "
            "use reduce_series followed by rank_cohort or "
            "summarize_distribution, or pass at most 10 place DCIDs in "
            "s1.places."
        )


def test_the_series_cap_counts_places_with_data() -> None:
    # Test: The places the series cap counts.
    # Situation: `t1` requests eleven places and has data for ten.
    # Expectation: No problem is reported, because the summary covers only
    #   the places with data.
    places = _build_places(MAX_STANDALONE_SERIES_PLACES + 1)
    cache = _build_cache(
        _build_table("t1", places, places_with_data=places[:-1])
    )
    specification = _build_specification(
        {"step_id": "s1", "script": "analyze_timeseries", "table": "t1"}
    )
    assert validate_specification(specification, cache) is None


@pytest.mark.parametrize(
    ("derived_places", "is_valid"),
    [(None, False), (["geoId/00", "geoId/01"], True)],
    ids=["all shared places", "named places"],
)
def test_the_series_cap_follows_a_derived_table(
    derived_places: list[str] | None, is_valid: bool
) -> None:
    # Test: The place cap of a series summary of a derived table.
    # Situation: `t1` and `t2` share eleven places, and a series summary
    #   reads the per-capita table derived from them, restricted to two
    #   places or not.
    # Expectation: Without places the derived table covers the eleven shared
    #   places and the summary is reported; restricted to two it passes.
    places = _build_places(MAX_STANDALONE_SERIES_PLACES + 1)
    cache = _build_cache(
        _build_table("t1", places),
        _build_table("t2", places, variable_dcid="Count_Household"),
    )
    derived: JsonObject = {
        "step_id": "s1",
        "script": "compute_derived_metric",
        "left": "t1",
        "right": "t2",
    }
    if derived_places is not None:
        derived["places"] = list(derived_places)
    problems = validate_specification(
        _build_specification(
            derived,
            {"step_id": "s2", "script": "analyze_timeseries", "table": "s1"},
        ),
        cache,
    )
    if is_valid:
        assert problems is None
    else:
        assert problems is not None
        assert problems.startswith(
            "s2 (analyze_timeseries) on s1 covers 11 places"
        )


def test_the_composition_cap_follows_an_alignment() -> None:
    # Test: The place cap of a composition of aligned inputs.
    # Situation: `t1` and `t2` share eleven places, and a composition reads
    #   an alignment of `t1` and the table `t2` without places.
    # Expectation: The one problem names the step, the shared count, and
    #   the cap, and repeats no place DCID.
    places = _build_places(MAX_COMPOSITION_PLACES + 1)
    cache = _build_cache(
        _build_table("t1", places),
        _build_table("t2", places, variable_dcid="Count_Household"),
    )
    problems = validate_specification(
        _build_specification(
            {"step_id": "s1", "script": "align_cohort", "table": "t1"},
            {
                "step_id": "s2",
                "script": "compute_composition",
                "components": ["s1", "t2"],
            },
        ),
        cache,
    )
    assert problems == (
        "s2 (compute_composition) covers 11 places, more than the 10 it "
        "breaks down without places; pass at most 10 place DCIDs in "
        "s2.places."
    )
    assert not any(place in problems for place in places)


def test_the_composition_cap_counts_only_shared_places() -> None:
    # Test: The places the composition cap counts.
    # Situation: `t1` covers eleven places and `t2` covers ten of them.
    # Expectation: No problem is reported, because the composition breaks
    #   down only the ten places every input covers.
    places = _build_places(MAX_COMPOSITION_PLACES + 1)
    cache = _build_cache(
        _build_table("t1", places),
        _build_table("t2", places[:-1], variable_dcid="Count_Household"),
    )
    specification = _build_specification(
        {
            "step_id": "s1",
            "script": "compute_composition",
            "components": ["t1", "t2"],
        }
    )
    assert validate_specification(specification, cache) is None


def test_a_table_with_many_places_with_data_is_a_cohort() -> None:
    # Test: `_is_fetched_cohort` for a table that requests no places.
    # Situation: A trend question's default specification over a table that
    #   requests no places and has data for eleven.
    # Expectation: The table is ranked rather than summarized as series,
    #   because its places with data exceed the named-place series limit.
    places = _build_places(NAMED_PLACE_SERIES_LIMIT + 1)
    table = ObservationTable(
        variable_dcid="Count_Person",
        variable_name="Count_Person",
        unit="Person",
        scaling_factor=None,
        provenance=Provenance(),
        rows=tuple(
            ObservationRow(place, place, "2023", 1.0) for place in places
        ),
        requested_places=(),
        place_names={place: place for place in places},
    )
    cache = _build_cache(CachedTable(table_id="t1", table=table))
    specification = build_default_specification(
        _build_classification("trend_delta"), cache
    )
    assert _list_scripts_and_tables(specification) == [("rank_cohort", "t1")]

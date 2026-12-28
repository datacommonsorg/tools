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
"""Tests for the digest types in `analytics.digest`.

Covers citation labels for single and composite provenance, the `has_data`
invariant, `OkScriptResult` metrics-to-script pairing validation, JSON
serialization without NaN or Infinity, assembly of the ordered sources list
from per-result sources, and the prompt rendering.
"""

import json
import math
from dataclasses import replace

import pytest

from narratives_agent.analytics.digest import (
    PLACE_NAME_CAP,
    AnalysisDigest,
    CoverageReport,
    OkScriptResult,
    RefusedScriptResult,
    conjugate_have,
    format_percent,
    format_place_names,
    format_scaling_factor,
)
from narratives_agent.analytics.metrics import (
    PlaceSeriesSummary,
    RankEntry,
    RankingMetrics,
    ScriptMetrics,
    TimeseriesMetrics,
)
from narratives_agent.analytics.provenance import Provenance, Source
from narratives_agent.json_value import json_safe

_WDI = Source(
    name="World Development Indicators",
    url="https://wdi.example",
)
_CENSUS = Source(
    name="Census",
    url="https://census.example",
)
_WIKIDATA = Source(
    name="Wikidata",
    url="https://wikidata.example",
)


def _default_timeseries_metrics() -> TimeseriesMetrics:
    """Returns a minimal `TimeseriesMetrics` instance for digest tests."""
    return TimeseriesMetrics(
        place_count=0,
        series=(),
        missing_places=(),
        cross_place_comparison=None,
    )


def _rank_entry(value: float, percentile: float) -> RankEntry:
    """Returns a single top-ranked entry for place `a`."""
    return RankEntry(
        rank=1,
        is_tied=False,
        place_dcid="a",
        place_name="A",
        value=value,
        percentile=percentile,
    )


def _ranking_metrics(top: RankEntry) -> RankingMetrics:
    """Returns a one-place `RankingMetrics` instance with `top` ranked first."""
    return RankingMetrics(
        reference_date="2022",
        direction="desc",
        max_entries_per_end=1,
        cohort_size=1,
        top_n=(top,),
        bottom_n=(),
        focal_entries=(),
        missing_focal_places=(),
    )


def _ok(
    step_id: str,
    provenance: Provenance,
    *,
    metrics: ScriptMetrics | None = None,
) -> OkScriptResult:
    """Builds a minimal `analyze_timeseries` result for one step."""
    return OkScriptResult(
        step_id=step_id,
        script="analyze_timeseries",
        variables=("Count_Person",),
        variable_names={"Count_Person": "Total population"},
        provenance=provenance,
        variable_provenance={
            "Count_Person": Provenance(
                sources=provenance.sources,
                facet_ids=provenance.facet_ids,
            )
        },
        metrics=(
            metrics if metrics is not None else _default_timeseries_metrics()
        ),
    )


def _refused(step_id: str, provenance: Provenance) -> RefusedScriptResult:
    """Builds a minimal refused `analyze_timeseries` result for one step."""
    return RefusedScriptResult(
        step_id=step_id,
        script="analyze_timeseries",
        refusal_reason="no_observations",
        variables=("Count_Person",),
        variable_names={"Count_Person": "Total population"},
        provenance=provenance,
        variable_provenance={
            "Count_Person": Provenance(
                sources=provenance.sources,
                facet_ids=provenance.facet_ids,
            )
        },
    )


def test_citation_label_renders_single_and_composite_citations() -> None:
    # Test: 1-based bracketed citation labels returned by `citation_label`.
    # Situation: A digest with two sources is queried with an empty
    #   `Provenance`, a single-source `Provenance`, a two-source composite
    #   `Provenance`, and again after copying the digest with `sources=()`.
    # Expectation: Returns `""`, `"[1]"`, `"[1, 2]"`, and still resolves
    #   `"[1, 2]"` by populating `sources` from `results`.
    r1 = _ok("s1", Provenance(sources=(_WDI,)))
    r2 = _ok("s2", Provenance(sources=(_CENSUS,)))
    digest = AnalysisDigest.from_results((r1, r2))
    composite = Provenance(
        sources=(_WDI, _CENSUS),
        methodology="Ratio of variable A to variable B joined on (place, date)",
    )
    assert digest.citation_label(Provenance()) == ""
    assert digest.citation_label(r1.provenance) == "[1]"
    assert digest.citation_label(composite) == "[1, 2]"
    assert replace(digest, sources=()).citation_label(composite) == "[1, 2]"


def test_ok_result_rejects_metrics_of_another_script() -> None:
    # Test: `OkScriptResult.__post_init__` metrics-to-script pairing.
    # Situation: Callers attempt to build an ok result for a script with no
    #   metrics class (`align_cohort`), and an ok result whose metrics belong
    #   to a different script.
    # Expectation: Both raise `ValueError` naming the script and the metrics
    #   class.
    provenance = Provenance(sources=(_WDI,))
    with pytest.raises(ValueError, match=r"align_cohort.*TimeseriesMetrics"):
        OkScriptResult(
            step_id="s1",
            script="align_cohort",
            variables=("Count_Person",),
            variable_names={"Count_Person": "Total population"},
            provenance=provenance,
            variable_provenance={"Count_Person": provenance},
            metrics=_default_timeseries_metrics(),
        )
    with pytest.raises(ValueError, match=r"analyze_timeseries.*RankingMetrics"):
        _ok("s1", provenance, metrics=_ranking_metrics(_rank_entry(1.0, 100.0)))


def test_result_variants_fix_their_status_fields() -> None:
    # Test: Discriminant fields of the two `ScriptResult` variants.
    # Situation: One `OkScriptResult` and one `RefusedScriptResult` are built.
    # Expectation: The ok result reports `status="ok"` and no refusal reason;
    #   the refused result reports `status="refused"` and no metrics.
    provenance = Provenance(sources=(_WDI,))
    ok = _ok("s1", provenance)
    refused = _refused("s2", provenance)
    assert (ok.status, ok.refusal_reason) == ("ok", None)
    assert (refused.status, refused.metrics) == ("refused", None)


def test_has_data_requires_an_ok_result() -> None:
    # Test: `AnalysisDigest.has_data` property.
    # Situation: One digest contains only a refused result, and a second
    #   digest contains an ok result.
    # Expectation: `has_data` is `False` for the first digest and `True` for
    #   the second.
    provenance = Provenance(sources=(_WDI,))
    refused = AnalysisDigest(
        results=(_refused("s1", provenance),),
        sources=(_WDI,),
    )
    populated = AnalysisDigest(
        results=(_ok("s1", provenance),),
        sources=(_WDI,),
    )
    assert refused.has_data is False
    assert populated.has_data is True


def test_digest_sources_must_match_the_results() -> None:
    # Test: Consistency between `AnalysisDigest.sources` and its results.
    # Situation: A digest is built with a `sources` tuple that omits a source
    #   its result cites, and a valid digest is asked for the citation of a
    #   source that none of its results cite.
    # Expectation: The mismatched digest raises `ValueError` at construction,
    #   and `citation_label` raises `ValueError` for the unknown source.
    result = _ok("s1", Provenance(sources=(_WDI, _CENSUS)))
    with pytest.raises(ValueError, match=r"sources"):
        AnalysisDigest(results=(result,), sources=(_CENSUS,))
    digest = AnalysisDigest.from_results((_ok("s1", Provenance((_WDI,))),))
    with pytest.raises(ValueError, match=r"Census"):
        digest.citation_label(Provenance(sources=(_CENSUS,)))


def test_from_results_orders_sources_by_first_appearance() -> None:
    # Test: Assembly of the digest's `sources` list.
    # Situation: A first result cites `_CENSUS` and a second result cites
    #   `(_WDI, _CENSUS)`.
    # Expectation: `sources` lists `_CENSUS` first and `_WDI` second, in
    #   first-appearance order without duplicates, and `citation_label`
    #   numbers them `[1]` and `[2, 1]`.
    first = _ok("s1", Provenance(sources=(_CENSUS,)))
    second = _ok("s2", Provenance(sources=(_WDI, _CENSUS)))
    digest = AnalysisDigest.from_results((first, second))
    assert digest.sources == (_CENSUS, _WDI)
    assert digest.citation_label(first.provenance) == "[1]"
    assert digest.citation_label(second.provenance) == "[2, 1]"


def test_to_dict_serializes_without_nan_or_infinity() -> None:
    # Test: Strict JSON serialization of `AnalysisDigest.to_dict()`.
    # Situation: `to_dict()` is called on a digest holding an ok result whose
    #   metrics contain `NaN`, `Infinity`, and a tuple, with a
    #   `CoverageReport`, plus a refused result.
    # Expectation: `json.dumps(..., allow_nan=False)` succeeds, non-finite
    #   floats serialize as `null`, the `CoverageReport` serializes as a plain
    #   dictionary, and each result reports its `status`, `refusal_reason`,
    #   and `metrics`.
    coverage = CoverageReport(
        contributing_places=9,
        requested_places=10,
        coverage_ratio=0.9,
        reference_date="2022",
        missing_places=("country/X",),
        mixed_vintages=True,
    )
    result = OkScriptResult(
        step_id="s1",
        script="rank_cohort",
        variables=("Count_Person",),
        variable_names={"Count_Person": "Total population"},
        provenance=Provenance(sources=(_WDI,)),
        variable_provenance={"Count_Person": Provenance(sources=(_WDI,))},
        coverage=coverage,
        metrics=_ranking_metrics(_rank_entry(math.nan, math.inf)),
    )
    refused = _refused("s2", Provenance(sources=(_WDI,)))
    digest = AnalysisDigest.from_results((result, refused))
    payload = digest.to_dict()
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["has_data"] is True
    ok_json, refused_json = decoded["results"]
    assert ok_json["status"] == "ok"
    assert ok_json["refusal_reason"] is None
    assert ok_json["metrics"]["top_n"] == [
        {
            "rank": 1,
            "is_tied": False,
            "place_dcid": "a",
            "place_name": "A",
            "value": None,
            "percentile": None,
        }
    ]
    assert ok_json["coverage"]["missing_places"] == ["country/X"]
    assert refused_json["status"] == "refused"
    assert refused_json["refusal_reason"] == "no_observations"
    assert refused_json["metrics"] is None


def test_format_for_prompt_renders_results_sources_and_missing_notes() -> None:
    # Test: Text rendering of `AnalysisDigest.format_for_prompt()`.
    # Situation: `format_for_prompt()` is called on a digest with one `"ok"`
    #   result (including unit, coverage, methodology, metrics, and a caveat),
    #   one `"refused"` result, two sources, and one missing-data note.
    # Expectation: Renders each step block with its header, metadata,
    #   methodology, compact JSON metrics, and caveats, followed by the
    #   numbered `"Sources:"` and `"Missing data:"` sections.
    coverage = CoverageReport(
        contributing_places=9,
        requested_places=10,
        coverage_ratio=0.9,
        reference_date="2022",
    )
    ranked = OkScriptResult(
        step_id="s1",
        script="rank_cohort",
        variables=("Count_Person",),
        variable_names={"Count_Person": "Total population"},
        unit="Person",
        provenance=Provenance(
            sources=(_WDI,),
            methodology="Ranked 9 places on 2022",
        ),
        variable_provenance={"Count_Person": Provenance(sources=(_WDI,))},
        coverage=coverage,
        metrics=_ranking_metrics(_rank_entry(1.0, 100.0)),
        caveats=("9 of 10 places reported a value.",),
    )
    refused = _refused("s2", Provenance(sources=(_CENSUS,)))
    digest = AnalysisDigest.from_results(
        (ranked, refused),
        missing_notes=("No data for median income by county.",),
    )
    text = digest.format_for_prompt()
    assert text == (
        "Step s1: rank_cohort on Total population (Count_Person)\n"
        "  unit: Person; coverage: 9 of 10 places on 2022; cite: [1]\n"
        "  method: Ranked 9 places on 2022\n"
        '  metrics: {"reference_date":"2022","direction":"desc",'
        '"max_entries_per_end":1,"cohort_size":1,"top_n":[{"rank":1,'
        '"is_tied":false,"place_dcid":"a",'
        '"place_name":"A","value":1,"percentile":100}],"bottom_n":[],'
        '"focal_entries":[],"missing_focal_places":[]}\n'
        "  caveat: 9 of 10 places reported a value.\n"
        "\n"
        "Step s2: analyze_timeseries on Total population (Count_Person) "
        "[refused: no_observations]\n"
        "  cite: [2]\n"
        "\n"
        "Sources:\n"
        "[1] World Development Indicators (https://wdi.example)\n"
        "[2] Census (https://census.example)\n"
        "\n"
        "Missing data:\n"
        "- No data for median income by county."
    )


def test_format_results_for_prompt_omits_sources_and_missing_notes() -> None:
    # Test: Text rendering of `AnalysisDigest.format_results_for_prompt()`.
    # Situation: `format_results_for_prompt()` is called on a digest with a
    #   sourced `"refused"` result and one missing-data note, and on a
    #   digest with no results.
    # Expectation: Renders the step block with its citation exactly as
    #   `format_for_prompt()` does, without the `"Sources:"` and
    #   `"Missing data:"` sections; the empty digest renders as `""`.
    digest = AnalysisDigest.from_results(
        (_refused("s2", Provenance(sources=(_CENSUS,))),),
        missing_notes=("No data for median income by county.",),
    )
    text = digest.format_results_for_prompt()
    assert text == (
        "Step s2: analyze_timeseries on Total population (Count_Person) "
        "[refused: no_observations]\n"
        "  cite: [1]"
    )
    assert digest.format_for_prompt().startswith(text + "\n\nSources:\n")
    assert AnalysisDigest.from_results(()).format_results_for_prompt() == ""


def test_format_for_prompt_preserves_precision_and_cleans_float_noise() -> None:
    # Test: Float normalization in `format_for_prompt()` versus raw floats in
    #   `to_dict()`.
    # Situation: A digest is built from time-series and ranking results whose
    #   metrics cover sub-1 values vulnerable to double rounding, a long
    #   decimal above 1, IEEE-754 binary noise, whole-number floats below
    #   `1e15` (including a 15-digit integer), negative zero, a non-integer
    #   float at or above `1e9`, and a float above `1e15`.
    # Expectation: `format_for_prompt()` preserves precision without rounding
    #   to 2 decimals or 3 significant digits, strips floating-point noise,
    #   converts whole-number floats below `1e15` to integers without
    #   truncating digits, turns `-0.0` into `0`, leaves non-integer floats
    #   >= `1e9` untruncated, and preserves `1e+21`, booleans, and strings,
    #   whereas `to_dict()` preserves raw floating-point values.
    # The field values exercise normalization and are not mutually consistent.
    summary = PlaceSeriesSummary(
        place_dcid="a",
        place_name="Alpha",
        point_count=2,
        start_date="2020",
        start_value=0.02818185351838144,
        end_date="2021",
        end_value=30188424.0,
        min_date="2020",
        min_value=-25.000000000000007,
        max_date="2021",
        max_value=1e21,
        local_extrema=(),
        absolute_change=1.6000000000000014,
        percent_change=84.0412195122,
        cagr=-0.0,
        max_period_increase=None,
        max_period_decrease=None,
    )
    precision_summary = PlaceSeriesSummary(
        place_dcid="b",
        place_name="Beta",
        point_count=2,
        start_date="2020",
        start_value=0.3847712972,
        end_date="2021",
        end_value=123456789012345.0,
        min_date="2020",
        min_value=0.87489,
        max_date="2021",
        max_value=0.87454,
        local_extrema=(),
        absolute_change=12_345_678_901_234.5,
        percent_change=33.333333333333336,
        cagr=0.5,
        max_period_increase=None,
        max_period_decrease=None,
    )
    metrics = TimeseriesMetrics(
        place_count=2,
        series=(summary, precision_summary),
        missing_places=(),
        cross_place_comparison=None,
    )
    result = _ok("s1", Provenance(sources=(_WDI,)), metrics=metrics)
    ranking = OkScriptResult(
        step_id="s2",
        script="rank_cohort",
        variables=("Count_Person",),
        variable_names={"Count_Person": "Total population"},
        provenance=Provenance(sources=(_WDI,)),
        variable_provenance={"Count_Person": Provenance(sources=(_WDI,))},
        metrics=_ranking_metrics(
            replace(_rank_entry(2.345678, 0.5), is_tied=True)
        ),
    )
    digest = AnalysisDigest.from_results((result, ranking))

    text = digest.format_for_prompt()

    assert (
        '  metrics: {"place_count":2,"series":[{"place_dcid":"a",'
        '"place_name":"Alpha","point_count":2,"start_date":"2020",'
        '"start_value":0.0281818535184,"end_date":"2021","end_value":30188424,'
        '"min_date":"2020","min_value":-25,"max_date":"2021",'
        '"max_value":1e+21,"local_extrema":[],"absolute_change":1.6,'
        '"percent_change":84.0412195122,"cagr":0,"max_period_increase":null,'
        '"max_period_decrease":null},{"place_dcid":"b","place_name":"Beta",'
        '"point_count":2,"start_date":"2020","start_value":0.3847712972,'
        '"end_date":"2021","end_value":123456789012345,"min_date":"2020",'
        '"min_value":0.87489,"max_date":"2021","max_value":0.87454,'
        '"local_extrema":[],"absolute_change":12345678901234.5,'
        '"percent_change":33.3333333333,"cagr":0.5,'
        '"max_period_increase":null,"max_period_decrease":null}],'
        '"missing_places":[],"cross_place_comparison":null}'
    ) in text
    assert (
        '"top_n":[{"rank":1,"is_tied":true,"place_dcid":"a","place_name":"A",'
        '"value":2.345678,"percentile":0.5}]'
    ) in text
    serialized = digest.to_dict()
    results_list = serialized["results"]
    assert isinstance(results_list, list)
    first_result = results_list[0]
    assert isinstance(first_result, dict)
    metrics_dict = first_result["metrics"]
    assert isinstance(metrics_dict, dict)
    series_list = metrics_dict["series"]
    assert isinstance(series_list, list)
    first_series = series_list[0]
    assert isinstance(first_series, dict)
    assert first_series["absolute_change"] == 1.6000000000000014

    scaled = replace(_ok("s1", Provenance(sources=(_WDI,))), scaling_factor=1e6)
    scaled_digest = AnalysisDigest.from_results((scaled,))
    assert "scaling factor: 1000000;" in scaled_digest.format_for_prompt()


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1_000_000.0, "1000000"), (0.01, "0.01"), (1e21, "1e+21")],
    ids=["whole-number", "fraction", "beyond-integer-range"],
)
def test_format_scaling_factor_renders_integers_and_fractions(
    value: float, expected: str
) -> None:
    # Test: `format_scaling_factor` output for each kind of factor.
    # Situation: The factor is a whole number below `1e15`, a fraction, or a
    #   whole number above `1e15`.
    # Expectation: Whole numbers below `1e15` render as plain integers, and
    #   the others render in compact `g` notation.
    assert format_scaling_factor(value) == expected


@pytest.mark.parametrize(
    ("share", "expected"),
    [(0.5, "50%"), (0.125, "12.5%"), (0.334, "33.4%"), (0.9995, "99.95%")],
    ids=["whole", "one-decimal", "rounded-share", "near-whole"],
)
def test_format_percent_keeps_decimals_only_when_needed(
    share: float, expected: str
) -> None:
    # Test: `format_percent` output for coverage thresholds.
    # Situation: A whole percentage, a percentage with one decimal, a share
    #   with a long float form, and a share just below a whole percentage.
    # Expectation: Decimals appear only when the value is not whole, up to
    #   two, so 0.9995 is not printed as 100%.
    assert format_percent(share) == expected


def test_conjugate_have_matches_the_place_count() -> None:
    # Test: `conjugate_have` agreement.
    # Situation: Counts of 0, 1, and 2 places.
    # Expectation: Only a count of 1 takes "has".
    assert [conjugate_have(count) for count in (0, 1, 2)] == [
        "have",
        "has",
        "have",
    ]


@pytest.mark.parametrize(
    ("requested_places", "reference_date", "expected"),
    [
        (1, "2022", "1 of 1 place on 2022"),
        (10, None, "1 of 10 places"),
    ],
    ids=["one-place", "no-reference-date"],
)
def test_coverage_describe_handles_one_place_and_no_reference_date(
    requested_places: int, reference_date: str | None, expected: str
) -> None:
    # Test: `CoverageReport.describe()` wording.
    # Situation: The cohort has a single place, or no reference date could be
    #   selected.
    # Expectation: A single place uses the singular `"place"`, and a missing
    #   reference date omits the `" on <date>"` suffix.
    coverage = CoverageReport(
        contributing_places=1,
        requested_places=requested_places,
        coverage_ratio=1 / requested_places,
        reference_date=reference_date,
    )
    assert coverage.describe() == expected


@pytest.mark.parametrize(
    "missing_places",
    [(), ("geoId/01", "geoId/02")],
    ids=["no-missing-places", "with-missing-places"],
)
def test_coverage_describe_reads_a_window_reference_date(
    missing_places: tuple[str, ...],
) -> None:
    # Test: `CoverageReport.describe()` on a date-window reference date.
    # Situation: A coverage report of 210 of 246 places whose reference date
    #   is the window `2020..2024`, with no missing places and with two.
    # Expectation: The window reads `"from 2020 to 2024"` in place of
    #   `"on <date>"`, and the missing places do not change the wording.
    coverage = CoverageReport(
        contributing_places=210,
        requested_places=246,
        coverage_ratio=210 / 246,
        reference_date="2020..2024",
        missing_places=missing_places,
    )
    assert coverage.describe() == "210 of 246 places from 2020 to 2024"


@pytest.mark.parametrize(
    "url",
    ["https://wdi.example", ""],
    ids=["url-equals-name", "empty-url"],
)
def test_format_for_prompt_lists_a_source_by_name_alone(url: str) -> None:
    # Test: Source line rendering when the URL adds nothing.
    # Situation: The only source's `url` equals its `name`, as `mcp/metadata`
    #   produces when a provenance node carries only a URL, or is empty.
    # Expectation: The `"Sources:"` entry lists the name without a
    #   parenthesized URL.
    source = Source(name=url or "Census", url=url)
    digest = AnalysisDigest.from_results(
        (_ok("s1", Provenance(sources=(source,))),)
    )
    assert digest.format_for_prompt().endswith(f"[1] {source.name}")


def test_format_for_prompt_names_the_variable_of_each_source() -> None:
    # Test: Source lines for two variables of one data source.
    # Situation: A multi-variable step cites one data source for a named
    #   variable and for a variable known only by its DCID.
    # Expectation: The step carries the `cite by variable:` line, and the
    #   `"Sources:"` section lists two lines that name their variable, the
    #   second by its DCID.
    gdp = replace(_WDI, variable_dcid="Amount_GDP", variable_name="GDP")
    per_capita = replace(_WDI, variable_dcid="Amount_GDP_PerCapita")
    result = _build_multi_variable_result(
        ("Amount_GDP", "Amount_GDP_PerCapita"),
        {
            "Amount_GDP": Provenance(sources=(gdp,)),
            "Amount_GDP_PerCapita": Provenance(sources=(per_capita,)),
        },
    )

    text = AnalysisDigest.from_results((result,)).format_for_prompt()

    assert "  cite by variable: Amount_GDP [1]; Amount_GDP_PerCapita [2]" in (
        text.splitlines()
    )
    assert text.endswith(
        "Sources:\n"
        "[1] World Development Indicators, variable: GDP "
        "(https://wdi.example)\n"
        "[2] World Development Indicators, variable: Amount_GDP_PerCapita "
        "(https://wdi.example)"
    )


def test_format_place_names_joins_a_few_names_and_counts_the_rest() -> None:
    # Test: `format_place_names` for short and long lists, with default and
    #   custom remainder nouns.
    # Situation: Lists of one, two, three, `PLACE_NAME_CAP + 1`, and
    #   `PLACE_NAME_CAP + 2` names, formatted both as places and as pairs.
    # Expectation: One name stands alone, two are joined with "and", three
    #   take a serial comma, and a long list names the first
    #   `PLACE_NAME_CAP` and counts the rest using the requested singular or
    #   plural noun.
    assert format_place_names(["A"]) == "A"
    assert format_place_names(["A", "B"]) == "A and B"
    assert format_place_names(["A", "B", "C"]) == "A, B, and C"
    names = [f"P{index}" for index in range(PLACE_NAME_CAP + 2)]
    assert format_place_names(names) == (
        "P0, P1, P2, P3, P4, and 2 other places"
    )
    assert format_place_names(names[: PLACE_NAME_CAP + 1]).endswith(
        "and 1 other place"
    )
    assert format_place_names(
        names, singular_noun="pair", plural_noun="pairs"
    ).endswith("and 2 other pairs")
    assert format_place_names(
        names[: PLACE_NAME_CAP + 1],
        singular_noun="pair",
        plural_noun="pairs",
    ).endswith("and 1 other pair")


def _build_multi_variable_result(
    variables: tuple[str, ...],
    variable_provenance: dict[str, Provenance],
) -> OkScriptResult:
    """Builds an `analyze_timeseries` result over `variables`.

    The step's sources are the per-variable sources in `variables` order, so
    citation numbers follow `variables` whatever order `variable_provenance`
    was built in.
    """
    sources = tuple(
        dict.fromkeys(
            source
            for dcid in variables
            for source in variable_provenance[dcid].sources
        )
    )
    return OkScriptResult(
        step_id="s1",
        script="analyze_timeseries",
        variables=variables,
        variable_names={dcid: f"Name of {dcid}" for dcid in variables},
        provenance=Provenance(sources=sources),
        variable_provenance=variable_provenance,
        metrics=_default_timeseries_metrics(),
    )


def _extract_cite_by_variable_lines(result: OkScriptResult) -> list[str]:
    """Returns the `cite by variable:` lines of `result`'s prompt block."""
    text = AnalysisDigest.from_results((result,)).format_results_for_prompt()
    return [
        line
        for line in text.splitlines()
        if line.startswith("  cite by variable:")
    ]


@pytest.mark.parametrize(
    ("variables", "variable_provenance", "expected_lines"),
    [
        (
            ("Var_A",),
            {"Var_A": Provenance(sources=(_WDI,))},
            [],
        ),
        (
            ("Var_A", "Var_B"),
            {
                "Var_A": Provenance(sources=(_WDI,)),
                "Var_B": Provenance(sources=(_CENSUS,)),
            },
            ["  cite by variable: Var_A [1]; Var_B [2]"],
        ),
        (
            ("Var_A", "Var_B"),
            {
                "Var_B": Provenance(sources=(_CENSUS,)),
                "Var_A": Provenance(sources=(_WDI,)),
            },
            ["  cite by variable: Var_A [1]; Var_B [2]"],
        ),
        (
            ("Var_A", "Var_B"),
            {
                "Var_A": Provenance(sources=(_WDI,)),
                "Var_B": Provenance(sources=(_WDI,)),
            },
            [],
        ),
        (
            ("Var_A", "Var_B"),
            {
                "Var_A": Provenance(sources=(_WDI, _CENSUS)),
                "Var_B": Provenance(sources=(_WIKIDATA,)),
            },
            ["  cite by variable: Var_A [1, 2]; Var_B [3]"],
        ),
        (
            ("Var_A", "Var_B"),
            {
                "Var_A": Provenance(sources=(_WDI,)),
                "Var_B": Provenance(),
            },
            [],
        ),
        (
            ("Var_A", "Var_B", "Var_C"),
            {
                "Var_A": Provenance(sources=(_WDI,)),
                "Var_B": Provenance(sources=(_WDI,)),
                "Var_C": Provenance(sources=(_CENSUS,)),
            },
            ["  cite by variable: Var_A [1]; Var_B [1]; Var_C [2]"],
        ),
        (
            ("Var_A", "Var_B"),
            {
                "Var_A": Provenance(
                    sources=(replace(_WDI, variable_dcid="Var_A"),)
                ),
                "Var_B": Provenance(
                    sources=(replace(_WDI, variable_dcid="Var_B"),)
                ),
            },
            ["  cite by variable: Var_A [1]; Var_B [2]"],
        ),
    ],
    ids=[
        "single-variable",
        "distinct-sources",
        "insertion-order-differs-from-variables",
        "shared-source",
        "composite-and-single",
        "one-unsourced-variable",
        "three-variables",
        "one-source-cited-per-variable",
    ],
)
def test_cite_by_variable_lists_distinct_citations_in_variables_order(
    variables: tuple[str, ...],
    variable_provenance: dict[str, Provenance],
    expected_lines: list[str],
) -> None:
    # Test: When the `cite by variable:` line is emitted, and its contents.
    # Situation: A step over one variable; two variables with distinct
    #   sources; the same with `variable_provenance` built in the reverse
    #   order of `variables`; two variables sharing a source; one variable
    #   with a composite citation and one with a single source; one sourced
    #   and one unsourced variable; three variables, two sharing a source;
    #   and two variables whose sources share every field but the variable.
    # Expectation: The line lists every variable in `variables` order with
    #   its own citation only when at least two variables carry distinct
    #   non-empty citations, and is absent otherwise.
    result = _build_multi_variable_result(variables, variable_provenance)

    assert _extract_cite_by_variable_lines(result) == expected_lines


def test_cite_by_variable_follows_the_cite_line() -> None:
    # Test: The position of the `cite by variable:` line in a step block.
    # Situation: A step over two variables with distinct sources.
    # Expectation: The line directly follows the details line that holds
    #   `cite: [1, 2]`.
    result = _build_multi_variable_result(
        ("Var_A", "Var_B"),
        {
            "Var_A": Provenance(sources=(_WDI,)),
            "Var_B": Provenance(sources=(_CENSUS,)),
        },
    )

    lines = (
        AnalysisDigest.from_results((result,))
        .format_results_for_prompt()
        .splitlines()
    )

    assert lines[1:3] == [
        "  cite: [1, 2]",
        "  cite by variable: Var_A [1]; Var_B [2]",
    ]


@pytest.mark.parametrize(
    ("variable_provenance", "expected_dcid"),
    [
        ({"Var_A": Provenance(sources=(_WDI,))}, "Var_B"),
        (
            {
                "Var_A": Provenance(sources=(_WDI,)),
                "Var_B": Provenance(sources=(_WDI,)),
                "Var_Extra": Provenance(sources=(_WDI,)),
            },
            "Var_Extra",
        ),
    ],
    ids=["missing-key", "extra-key"],
)
def test_variable_provenance_keys_must_match_variables(
    variable_provenance: dict[str, Provenance], expected_dcid: str
) -> None:
    # Test: The key check of `variable_provenance`.
    # Situation: Each case builds an ok and a refused result over `Var_A`
    #   and `Var_B` whose mapping lacks `Var_B` (missing-key) or adds
    #   `Var_Extra` (extra-key).
    # Expectation: Both results raise `ValueError` naming the offending DCID.
    with pytest.raises(ValueError, match=expected_dcid):
        OkScriptResult(
            step_id="s1",
            script="analyze_timeseries",
            variables=("Var_A", "Var_B"),
            variable_names={"Var_A": "A", "Var_B": "B"},
            provenance=Provenance(sources=(_WDI,)),
            variable_provenance=variable_provenance,
            metrics=_default_timeseries_metrics(),
        )
    with pytest.raises(ValueError, match=expected_dcid):
        RefusedScriptResult(
            step_id="s1",
            script="analyze_timeseries",
            refusal_reason="no_observations",
            variables=("Var_A", "Var_B"),
            variable_names={"Var_A": "A", "Var_B": "B"},
            provenance=Provenance(sources=(_WDI,)),
            variable_provenance=variable_provenance,
        )


def test_variable_provenance_sources_must_be_step_sources() -> None:
    # Test: The source check of `variable_provenance`.
    # Situation: A result whose `Var_B` cites a source that the step's
    #   `provenance.sources` does not list.
    # Expectation: `ValueError` naming `Var_B` and neither the source's
    #   name nor its URL.
    unlisted_source = Source(name="Secret SourceText", url="https://secret.org")

    with pytest.raises(ValueError, match="Var_B") as exc_info:
        OkScriptResult(
            step_id="s1",
            script="analyze_timeseries",
            variables=("Var_A", "Var_B"),
            variable_names={"Var_A": "A", "Var_B": "B"},
            provenance=Provenance(sources=(_WDI,)),
            variable_provenance={
                "Var_A": Provenance(sources=(_WDI,)),
                "Var_B": Provenance(sources=(unlisted_source,)),
            },
            metrics=_default_timeseries_metrics(),
        )

    assert "Secret SourceText" not in str(exc_info.value)
    assert "secret.org" not in str(exc_info.value)


def test_to_dict_serializes_variable_provenance() -> None:
    # Test: JSON serialization of `variable_provenance`.
    # Situation: A result over two variables with distinct sources and
    #   facet IDs.
    # Expectation: `to_dict()` maps each variable DCID to its serialized
    #   `Provenance`.
    result = _build_multi_variable_result(
        ("Var_A", "Var_B"),
        {
            "Var_A": Provenance(sources=(_WDI,), facet_ids=("f1",)),
            "Var_B": Provenance(sources=(_CENSUS,), facet_ids=("f2",)),
        },
    )

    assert result.to_dict()["variable_provenance"] == {
        "Var_A": json_safe(Provenance(sources=(_WDI,), facet_ids=("f1",))),
        "Var_B": json_safe(Provenance(sources=(_CENSUS,), facet_ids=("f2",))),
    }

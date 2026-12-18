/**
 * Copyright 2026 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
 * implied. See the License for the specific language governing
 * permissions and limitations under the License.
 */

import { describe, expect, it } from 'vitest';
import { renderResultHtml } from '~/server/steps/render_result_html';
import type { QueryResult } from '~/server/types';

const VARIABLE_DCID = 'Count_Person';
const PLACE_DCID = 'country/FRA';

interface RowOptions {
  name: string;
  facetSource: string;
  rationale: string;
  /** When false, the variable has no facets and its name is not a link. */
  hasData: boolean;
}

const DEFAULT_ROW_OPTIONS: RowOptions = {
  name: 'Population',
  facetSource: 'Census',
  rationale: 'Total residents',
  hasData: true,
};

/** Builds a one-variable result, overriding the defaults of its table row. */
const buildResult = (overrides: Partial<RowOptions>): QueryResult => {
  const { name, facetSource, rationale, hasData } = {
    ...DEFAULT_ROW_OPTIONS,
    ...overrides,
  };
  const facets = hasData
    ? [
        {
          facetId: 'facet-1',
          source: facetSource,
          sourceUrl: '',
          unit: '',
          earliestDate: '',
          latestDate: '',
          observationCount: 1,
          observations: [{ date: '2020', value: 1 }],
        },
      ]
    : [];
  return {
    id: 'result-1',
    title: 'Metrics for France',
    placeDcid: PLACE_DCID,
    placeName: 'France',
    variables: [{ dcid: VARIABLE_DCID, name, rationale }],
    entities: [{ dcid: PLACE_DCID, name: 'France' }],
    timeSeries: [
      { variableDcid: VARIABLE_DCID, entityDcid: PLACE_DCID, facets },
    ],
  };
};

/** Returns the inner HTML of every body cell in the rendered table. */
const getBodyCells = (tableHtml: string): string[] =>
  [...tableHtml.matchAll(/<td>([\s\S]*?)<\/td>/g)].map(
    (match) => match[1] ?? '',
  );

describe('renderResultHtml table cells', () => {
  // Test: Pipe in a rationale.
  // Situation: The rationale contains a pipe that is not preceded by a backslash.
  // Expectation: The row keeps three cells and the rationale keeps the pipe.
  it('keeps a pipe inside the rationale cell', () => {
    const { tableHtml } = renderResultHtml(
      buildResult({ rationale: 'Share of A | B' }),
    );

    const cells = getBodyCells(tableHtml);
    expect(cells).toHaveLength(3);
    expect(cells[1]).toBe('Census');
    expect(cells[2]).toBe('Share of A | B');
  });

  // Test: Backslash before a pipe in a rationale.
  // Situation: The rationale contains a backslash immediately before a pipe.
  // Expectation: The row keeps three cells and the rationale is not truncated.
  it('keeps a backslash followed by a pipe inside the rationale cell', () => {
    const { tableHtml } = renderResultHtml(
      buildResult({ rationale: 'Share of A \\| B' }),
    );

    const cells = getBodyCells(tableHtml);
    expect(cells).toHaveLength(3);
    expect(cells[1]).toBe('Census');
    expect(cells[2]).toBe('Share of A \\| B');
  });

  // Test: Backslash before a pipe in facet metadata.
  // Situation: The facet source contains a backslash immediately before a pipe.
  // Expectation: The facet text stays in its own cell and the rationale stays
  // in the third cell.
  it('keeps a backslash followed by a pipe inside the facet cell', () => {
    const { tableHtml } = renderResultHtml(
      buildResult({ facetSource: 'Census \\| ACS' }),
    );

    const cells = getBodyCells(tableHtml);
    expect(cells).toHaveLength(3);
    expect(cells[1]).toBe('Census \\| ACS');
    expect(cells[2]).toBe('Total residents');
  });

  // Test: Pipe in a variable name.
  // Situation: The variable has data, so its name is rendered as a link, and
  // the name contains a pipe.
  // Expectation: The name stays in one linked cell, and the facet and the
  // rationale stay in their own cells.
  it('keeps a pipe inside the linked name cell', () => {
    const { tableHtml } = renderResultHtml(
      buildResult({ name: 'Rate | total' }),
    );

    const cells = getBodyCells(tableHtml);
    expect(cells).toHaveLength(3);
    expect(cells[0]).toMatch(
      /^<a href="#fetch=Count_Person[^"]*">Rate \| total<\/a>$/,
    );
    expect(cells[1]).toBe('Census');
    expect(cells[2]).toBe('Total residents');
  });

  // Test: Backslash before a pipe in a linked variable name.
  // Situation: The variable has data, so its name is rendered as a link, and
  // the name contains a backslash immediately before a pipe.
  // Expectation: The link text keeps both characters, and the other two cells
  // keep their text.
  it('keeps a backslash followed by a pipe inside the linked name cell', () => {
    const { tableHtml } = renderResultHtml(
      buildResult({ name: 'Rate \\| total' }),
    );

    const cells = getBodyCells(tableHtml);
    expect(cells).toHaveLength(3);
    expect(cells[0]).toMatch(
      /^<a href="#fetch=Count_Person[^"]*">Rate \\\| total<\/a>$/,
    );
    expect(cells[1]).toBe('Census');
    expect(cells[2]).toBe('Total residents');
  });

  // Test: Backslash before a pipe in a variable name without data.
  // Situation: The variable has no facets, so its name is rendered as plain
  // text, and the name contains a backslash immediately before a pipe.
  // Expectation: The name keeps both characters in one cell, and the other
  // two cells keep their text.
  it('keeps a backslash followed by a pipe inside the plain name cell', () => {
    const { tableHtml } = renderResultHtml(
      buildResult({ name: 'Rate \\| total', hasData: false }),
    );

    const cells = getBodyCells(tableHtml);
    expect(cells).toHaveLength(3);
    expect(cells[0]).toBe('Rate \\| total');
    expect(cells[1]).toBe('No data');
    expect(cells[2]).toBe('Total residents');
  });
});

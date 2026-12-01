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

/**
 * @fileoverview Unit tests for OverviewTab: user message, outcome classifications,
 * turn indexing, summary counts, and conversation context.
 */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { DEBUG_SECTION_HEADINGS } from '@/src/components/panel_debug/copy_debug';
import type { TurnDebugReport } from '@/src/components/panel_debug/report_debug';
import { OverviewTab } from '@/src/components/panel_debug/tab_debug_overview';
import type { ServerDebugReport } from '@/src/types/debug_report';

/** Builds a fresh TurnDebugReport with default values and optional overrides. */
const makeReport = (
  overrides: Partial<TurnDebugReport> = {},
): TurnDebugReport => ({
  userMessage: 'What is the population of France?',
  idempotencyKey: null,
  turnIndex: null,
  outcome: { kind: 'done', reason: null, truncated: false },
  clientTimings: null,
  trajectory: { thoughts: [], toolCalls: [] },
  response: { text: '', blocks: [], provenance: [], followUps: [] },
  context: {
    signedInWindow: false,
    stateSlots: null,
    compactedSummary: null,
  },
  serverReport: null,
  ...overrides,
});

/** Builds a fresh ServerDebugReport for testing overview server enrichment. */
const makeServerReport = (
  overrides: Partial<ServerDebugReport> = {},
): ServerDebugReport => ({
  turnId: 'turn-server-789',
  terminalState: 'complete',
  terminalReason: 'authoritative_done',
  isClarification: false,
  pattern: 'comparison',
  durationMs: 1250,
  phaseDurationsMs: { discovery: 1000, synthesis: 250 },
  nestedPhases: {},
  mcpIterations: 3,
  scripts: ['ranking'],
  processingRetries: 2,
  chartsEmitted: 4,
  chartsRejected: 1,
  titleOutcome: 'omitted',
  tokens: {
    promptTokenCount: 5000,
    cachedContentTokenCount: 1250,
    candidatesTokenCount: 1200,
    thoughtsTokenCount: 300,
    toolUsePromptTokenCount: 0,
    totalTokenCount: 6500,
    interruptedStreamCalls: 0,
    calls: [],
  },
  tables: [
    {
      tableId: 't0',
      usedInAnswer: true,
      variableDcid: 'Count_Person',
      variableName: 'Population',
      unit: null,
      scalingFactor: null,
      measurementMethod: null,
      observationPeriod: null,
      parentPlaceDcid: null,
      childPlaceType: null,
      placesWithDataCount: 1,
      places: [],
      facetId: null,
      sourceSelection: 'chosen',
      source: null,
      dateRange: null,
      rowCount: 10,
    },
  ],
  thoughts: [],
  toolCalls: [],
  rejectedSpecifications: [],
  diagnostics: [],
  specification: null,
  specificationOrigin: null,
  unavailable: null,
  digest: null,
  synthesisPrompt: null,
  synthesisRawOutput: null,
  roleConfigs: [],
  promptHashes: {},
  buildSha: 'sha-123',
  ...overrides,
});

afterEach(() => {
  cleanup();
});

describe('OverviewTab', () => {
  it('renders user query, turn identifiers, and fallback None for absent fields', () => {
    // Test: Query text and absent-field fallback rendering.
    // Situation: A report with null turnIndex, null idempotencyKey, and no context.
    // Expectation: The user query is rendered and None is shown for absent identifiers.
    render(
      <OverviewTab
        report={makeReport({
          userMessage: 'Compare health metrics in Ohio and Michigan',
          turnIndex: null,
          idempotencyKey: null,
        })}
      />,
    );

    expect(
      screen.getByText('Compare health metrics in Ohio and Michigan'),
    ).toBeDefined();
    expect(screen.getAllByText('None')).toHaveLength(5);

    const sections = document.querySelectorAll('section');
    expect(sections).toHaveLength(5);
    expect(sections[0]?.querySelector('h4')?.textContent).toBe('User query');
    expect(sections[1]?.querySelector('h4')?.textContent).toBe('Turn outcome');
    for (const section of Array.from(sections)) {
      expect([...section.classList]).toEqual(
        expect.arrayContaining([
          'p-3',
          'rounded-lg',
          '[&:nth-of-type(even)]:bg-surface-narrative',
        ]),
      );
    }
  });

  it('renders turn index and idempotency key when provided', () => {
    // Test: Turn identifiers when present.
    // Situation: A report with turnIndex=3 and an idempotency key.
    // Expectation: Both values are rendered in the identifiers section.
    render(
      <OverviewTab
        report={makeReport({
          turnIndex: 3,
          idempotencyKey: 'idem-key-12345',
        })}
      />,
    );

    expect(screen.getByText('3')).toBeDefined();
    expect(screen.getByText('idem-key-12345')).toBeDefined();
  });

  it('renders done outcome with truncation flag and terminal reason', () => {
    // Test: Done outcome details.
    // Situation: A report with done outcome, truncated=true, and a reason string.
    // Expectation: Kind done, reason, and truncation Yes are displayed.
    render(
      <OverviewTab
        report={makeReport({
          outcome: {
            kind: 'done',
            reason: 'complete',
            truncated: true,
          },
        })}
      />,
    );

    expect(screen.getByText('done')).toBeDefined();
    expect(screen.getByText('complete')).toBeDefined();
    expect(screen.getByText('Yes')).toBeDefined();
  });

  it('renders refused outcome with refusal message and reason', () => {
    // Test: Refused outcome details.
    // Situation: A report with refused outcome and a message.
    // Expectation: Kind refused and the refusal message are displayed.
    render(
      <OverviewTab
        report={makeReport({
          outcome: {
            kind: 'refused',
            message: 'Question out of scope.',
            reason: 'policy',
          },
        })}
      />,
    );

    expect(screen.getByText('refused')).toBeDefined();
    expect(screen.getByText('Question out of scope.')).toBeDefined();
    expect(screen.getByText('policy')).toBeDefined();
  });

  it('renders error outcome with error detail', () => {
    // Test: Error outcome details.
    // Situation: A report with error outcome and an error message.
    // Expectation: Kind error and the error message are displayed.
    render(
      <OverviewTab
        report={makeReport({
          outcome: {
            kind: 'error',
            error: 'Backend request failed.',
            reason: null,
          },
        })}
      />,
    );

    expect(screen.getByText('error')).toBeDefined();
    expect(screen.getByText('Backend request failed.')).toBeDefined();
  });

  it('renders stopped and in_progress outcomes', () => {
    // Test: Stopped and in_progress outcome display.
    // Situation: First a stopped report, then an in_progress report.
    // Expectation: The respective kinds and pipeline phase are rendered.
    const { rerender } = render(
      <OverviewTab report={makeReport({ outcome: { kind: 'stopped' } })} />,
    );
    expect(screen.getByText('stopped')).toBeDefined();

    rerender(
      <OverviewTab
        report={makeReport({
          outcome: { kind: 'in_progress', phase: 'discovery' },
        })}
      />,
    );
    expect(screen.getByText('in_progress')).toBeDefined();
    expect(screen.getByText('discovery')).toBeDefined();
  });

  it('renders summary counts for trajectory and response collections', () => {
    // Test: Summary count metrics.
    // Situation: A report with 2 tool calls, 1 thought, 3 blocks, and 2 citations.
    // Expectation: The summary counts section displays each count.
    render(
      <OverviewTab
        report={makeReport({
          trajectory: {
            toolCalls: [
              { name: 'fetch_observations', arguments: {} },
              { name: 'get_variable_metadata', arguments: {} },
            ],
            thoughts: [{ text: 'Searching...', phase: 'discovery' }],
          },
          response: {
            text: 'Result',
            blocks: [
              { index: 0, type: 'text', markdown: 'Intro' },
              { index: 1, type: 'text', markdown: 'Body' },
              { index: 2, type: 'text', markdown: 'Conclusion' },
            ],
            provenance: [
              { name: 'Source 1', url: 'https://example.com/1' },
              { name: 'Source 2', url: 'https://example.com/2' },
              { name: 'Source 3', url: 'https://example.com/3' },
              { name: 'Source 4', url: 'https://example.com/4' },
            ],
            followUps: [],
          },
        })}
      />,
    );

    expect(screen.getByText('2')).toBeDefined();
    expect(screen.getByText('1')).toBeDefined();
    expect(screen.getByText('3')).toBeDefined();
    expect(screen.getByText('4')).toBeDefined();
  });

  it('renders conversation context details when present', () => {
    // Test: Context rendering for signed window, state slots, and compacted summary.
    // Situation: A report with signedInWindow=true, slots, and summary text.
    // Expectation: Yes is shown for signed window, and slot keys/values appear.
    render(
      <OverviewTab
        report={makeReport({
          context: {
            signedInWindow: true,
            compactedSummary: 'Previous turns discussed population.',
            stateSlots: {
              scopes: [
                {
                  places: { 'country/USA': 'United States' },
                  parent_place: null,
                  child_place_type: null,
                  variables: {},
                  date_range: null,
                },
              ],
            },
          },
        })}
      />,
    );

    expect(screen.getByText('Yes')).toBeDefined();
    expect(
      screen.getByText('Previous turns discussed population.'),
    ).toBeDefined();
    expect(screen.getByText(/"country\/USA": "United States"/)).toBeDefined();
  });

  it('renders server turn identifiers, outcome fields, and summary counts when serverReport is provided', () => {
    // Test: Server report enrichment on Overview tab.
    // Situation: OverviewTab is passed a valid serverReport.
    // Expectation: Server turn ID, server terminal state, clarification, query pattern,
    // server counts (cached tables, MCP iterations, processing retries, charts emitted/rejected, total tokens),
    // and the title outcome are rendered.
    const serverReport = makeServerReport({
      isClarification: true,
      pattern: 'correlation',
    });
    render(<OverviewTab report={makeReport()} serverReport={serverReport} />);

    expect(screen.getByText('turn-server-789')).toBeDefined();
    expect(screen.getByText('complete')).toBeDefined();
    expect(screen.getByText('correlation')).toBeDefined();
    expect(screen.getByText('3')).toBeDefined(); // MCP iterations
    expect(screen.getByText('4 / 1')).toBeDefined(); // Charts emitted / rejected
    expect(screen.getByText('omitted')).toBeDefined(); // Title outcome
    expect(screen.getByText('6,500')).toBeDefined(); // Total tokens
  });

  it.each([
    {
      situation: 'cache hit',
      cachedTokens: 1250,
      promptTokens: 5000,
      totalTokens: 6500,
      total: '6,500',
      rate: '25%',
    },
    {
      situation: 'cache miss',
      cachedTokens: 0,
      promptTokens: 5000,
      totalTokens: 6500,
      total: '6,500',
      rate: '0%',
    },
    {
      situation: 'turn without prompt tokens',
      cachedTokens: 0,
      promptTokens: 0,
      totalTokens: 1500,
      total: '1,500',
      rate: 'N/A',
    },
  ])('renders cache hit rate $rate after total tokens for a $situation', ({
    cachedTokens,
    promptTokens,
    totalTokens,
    total,
    rate,
  }) => {
    // Test: Cache hit rate in the summary counts.
    // Situation: The serverReport totals hold the given cached, prompt, and
    //   total token counts: a quarter of the prompt cached, 0 cached tokens,
    //   or 0 prompt tokens.
    // Expectation: The summary counts section ends with Total tokens followed
    //   by Cache hit rate, which shows 25%, 0%, or N/A.
    const baseTokens = makeServerReport().tokens;
    const serverReport = makeServerReport({
      tokens: {
        ...baseTokens,
        cachedContentTokenCount: cachedTokens,
        promptTokenCount: promptTokens,
        totalTokenCount: totalTokens,
      },
    });
    render(<OverviewTab report={makeReport()} serverReport={serverReport} />);

    const summaryTerms = Array.from(
      screen
        .getByText(DEBUG_SECTION_HEADINGS.summaryCounts)
        .closest('section')
        ?.querySelectorAll('dt') ?? [],
    );
    const lastFields = summaryTerms
      .slice(-2)
      .map((term) => [term.textContent, term.nextElementSibling?.textContent]);
    expect(lastFields).toEqual([
      ['Total tokens', total],
      ['Cache hit rate', rate],
    ]);
  });

  it('prefers serverReport.terminalReason over outcome.reason when both are present', () => {
    // Test: Prefer serverReport terminalReason.
    // Situation: outcome has reason='client_reason' while serverReport has terminalReason='authoritative_server_reason'.
    // Expectation: 'authoritative_server_reason' is rendered instead of 'client_reason'.
    const report = makeReport({
      outcome: {
        kind: 'done',
        reason: 'client_reason',
        truncated: false,
      },
    });
    const serverReport = makeServerReport({
      terminalReason: 'authoritative_server_reason',
    });

    render(<OverviewTab report={report} serverReport={serverReport} />);

    expect(screen.getByText('authoritative_server_reason')).toBeDefined();
    expect(screen.queryByText('client_reason')).toBeNull();
  });
});

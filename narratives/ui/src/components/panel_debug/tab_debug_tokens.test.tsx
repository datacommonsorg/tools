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
 * @fileoverview Unit tests for TokensTab: verifies empty states, aggregate token
 * counts, interrupted streams, per-call token breakdowns, and traffic types.
 */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import {
  DEBUG_EMPTY_STATE_MESSAGES,
  DEBUG_SECTION_HEADINGS,
  DEBUG_TOKEN_CALL_LABELS,
  DEBUG_TOKEN_TOTAL_LABELS,
} from '@/src/components/panel_debug/copy_debug';
import { TokensTab } from '@/src/components/panel_debug/tab_debug_tokens';
import type {
  ServerDebugReport,
  ServerDebugTokenCall,
  ServerDebugTokenUsage,
} from '@/src/types/debug_report';

/** Builds a fresh ServerDebugTokenCall with sensible defaults and overrides. */
const makeTokenCall = (
  overrides: Partial<ServerDebugTokenCall> = {},
): ServerDebugTokenCall => ({
  phase: 'discovery',
  model: 'gemini-2.5-flash',
  round: 1,
  promptTokenCount: 1200,
  cachedContentTokenCount: 300,
  candidatesTokenCount: 310,
  thoughtsTokenCount: 150,
  toolUsePromptTokenCount: 40,
  totalTokenCount: 1700,
  trafficType: null,
  ...overrides,
});

/** Builds fresh ServerDebugTokenUsage totals with defaults and overrides. */
const makeTokenUsage = (
  overrides: Partial<ServerDebugTokenUsage> = {},
): ServerDebugTokenUsage => ({
  promptTokenCount: 2000,
  cachedContentTokenCount: 820,
  candidatesTokenCount: 510,
  thoughtsTokenCount: 250,
  toolUsePromptTokenCount: 60,
  totalTokenCount: 2820,
  interruptedStreamCalls: 0,
  calls: [makeTokenCall()],
  ...overrides,
});

/** Builds a fresh ServerDebugReport with minimal fields and overrides. */
const makeServerReport = (
  overrides: Partial<ServerDebugReport> = {},
): ServerDebugReport => ({
  turnId: 'turn-123',
  terminalState: 'complete',
  terminalReason: null,
  isClarification: false,
  pattern: 'direct',
  durationMs: 1500,
  phaseDurationsMs: { discovery: 1200, synthesis: 300 },
  nestedPhases: {},
  mcpIterations: 1,
  scripts: [],
  processingRetries: 0,
  chartsEmitted: 1,
  chartsRejected: 0,
  titleOutcome: 'emitted',
  tokens: makeTokenUsage(),
  tables: [],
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
  buildSha: 'abc1234',
  ...overrides,
});

/** Returns the label and value of each field of a definition list, in order. */
const readFieldPairs = (list: Element | null): string[][] =>
  Array.from(list?.querySelectorAll('dt') ?? []).map((term) => [
    term.textContent ?? '',
    term.nextElementSibling?.textContent ?? '',
  ]);

/** Returns the definition list of the rendered token totals section. */
const getTotalsList = (): Element | null =>
  screen
    .getByText(DEBUG_SECTION_HEADINGS.tokenTotals)
    .closest('section')
    ?.querySelector('dl') ?? null;

/** Returns the value shown for label in a definition list. */
const readFieldValue = (
  list: Element | null,
  label: string,
): string | undefined =>
  readFieldPairs(list).find(([fieldLabel]) => fieldLabel === label)?.[1];

/** Returns the element that shows the interrupted streams count. */
const getInterruptedStreamsValue = (): Element | null =>
  screen.getByText(DEBUG_TOKEN_TOTAL_LABELS.interruptedStreams)
    .nextElementSibling;

afterEach(() => {
  cleanup();
});

describe('TokensTab', () => {
  it('renders noServerReport empty state when serverReport is null', () => {
    // Test: Missing server report empty state.
    // Situation: serverReport prop is null.
    // Expectation: Renders the standard noServerReport message.
    render(<TokensTab serverReport={null} />);

    expect(
      screen.getByText(DEBUG_EMPTY_STATE_MESSAGES.noServerReport),
    ).toBeDefined();
  });

  it('renders aggregate counts and tokenCalls empty state when calls is empty', () => {
    // Test: Aggregate tokens with no individual calls.
    // Situation: serverReport has non-zero token totals but calls array is empty.
    // Expectation: Renders Token totals section and the tokenCalls empty state message.
    const report = makeServerReport({
      tokens: makeTokenUsage({
        promptTokenCount: 1500,
        candidatesTokenCount: 350,
        thoughtsTokenCount: 100,
        toolUsePromptTokenCount: 0,
        totalTokenCount: 1950,
        calls: [],
      }),
    });

    render(<TokensTab serverReport={report} />);

    expect(screen.getByText(DEBUG_SECTION_HEADINGS.tokenTotals)).toBeDefined();
    expect(screen.getByText('1,500')).toBeDefined();
    expect(screen.getByText('350')).toBeDefined();
    expect(screen.getByText('100')).toBeDefined();
    expect(screen.getByText('1,950')).toBeDefined();
    expect(
      screen.getByText(DEBUG_EMPTY_STATE_MESSAGES.tokenCalls),
    ).toBeDefined();
  });

  it('renders the nine token totals in order', () => {
    // Test: Token totals fields.
    // Situation: serverReport totals hold 600 cached tokens out of 1,500
    //   prompt tokens, 25 tool-use prompt tokens, and 2 interrupted streams.
    // Expectation: The totals list shows the nine labels in order, each with
    //   its value, including the derived uncached prompt tokens (900) and
    //   cache hit rate (40%).
    const report = makeServerReport({
      tokens: makeTokenUsage({
        promptTokenCount: 1500,
        cachedContentTokenCount: 600,
        candidatesTokenCount: 350,
        thoughtsTokenCount: 100,
        toolUsePromptTokenCount: 25,
        totalTokenCount: 1975,
        interruptedStreamCalls: 2,
        calls: [],
      }),
    });

    render(<TokensTab serverReport={report} />);

    expect(readFieldPairs(getTotalsList())).toEqual([
      ['Prompt tokens', '1,500'],
      ['Cached tokens', '600'],
      ['Uncached prompt', '900'],
      ['Cache hit rate', '40%'],
      ['Candidate tokens', '350'],
      ['Thought tokens', '100'],
      ['Tool-use prompt', '25'],
      ['Total tokens', '1,975'],
      ['Interrupted streams', '2'],
    ]);
  });

  it('marks a non-zero interrupted streams count with the error color', () => {
    // Test: Interrupted streams highlight.
    // Situation: serverReport counts 1 interrupted stream, the smallest
    //   non-zero count.
    // Expectation: The count is shown as text and carries the
    //   text-error-strong class.
    const report = makeServerReport({
      tokens: makeTokenUsage({ interruptedStreamCalls: 1 }),
    });

    render(<TokensTab serverReport={report} />);

    const value = getInterruptedStreamsValue();
    expect(value?.textContent).toBe('1');
    expect(value?.classList.contains('text-error-strong')).toBe(true);
  });

  it('does not mark a zero interrupted streams count with the error color', () => {
    // Test: Interrupted streams without a highlight.
    // Situation: serverReport counts 0 interrupted streams.
    // Expectation: The count is shown as text without the text-error-strong
    //   class.
    const report = makeServerReport({
      tokens: makeTokenUsage({ interruptedStreamCalls: 0 }),
    });

    render(<TokensTab serverReport={report} />);

    const value = getInterruptedStreamsValue();
    expect(value?.textContent).toBe('0');
    expect(value?.classList.contains('text-error-strong')).toBe(false);
  });

  it('renders N/A as the cache hit rate when prompt tokens are 0', () => {
    // Test: Cache hit rate without prompt tokens.
    // Situation: The totals and the only call hold 0 prompt tokens.
    // Expectation: The totals list and the call card each show N/A as the
    //   cache hit rate.
    const report = makeServerReport({
      tokens: makeTokenUsage({
        promptTokenCount: 0,
        cachedContentTokenCount: 0,
        totalTokenCount: 820,
        calls: [
          makeTokenCall({
            promptTokenCount: 0,
            cachedContentTokenCount: 0,
            totalTokenCount: 500,
          }),
        ],
      }),
    });

    render(<TokensTab serverReport={report} />);

    const callList = screen.getByRole('listitem').querySelector('dl');
    expect(
      readFieldValue(getTotalsList(), DEBUG_TOKEN_TOTAL_LABELS.cacheHitRate),
    ).toBe('N/A');
    expect(readFieldValue(callList, DEBUG_TOKEN_CALL_LABELS.cacheHitRate)).toBe(
      'N/A',
    );
  });

  it('renders per-call breakdown with phase, model, round, and token counts', () => {
    // Test: Populated token calls breakdown.
    // Situation: serverReport has multiple calls, one with a round and one without.
    // Expectation: Both calls render phase, model, token values, and round label only when present.
    const callWithRound = makeTokenCall({
      phase: 'discovery',
      model: 'gemini-2.5-flash',
      round: 1,
      promptTokenCount: 1111,
      candidatesTokenCount: 222,
      thoughtsTokenCount: 55,
      toolUsePromptTokenCount: 0,
      totalTokenCount: 1388,
    });
    const callWithoutRound = makeTokenCall({
      phase: 'synthesis',
      model: 'gemini-2.5-pro',
      round: null,
      promptTokenCount: 3333,
      candidatesTokenCount: 888,
      thoughtsTokenCount: 111,
      toolUsePromptTokenCount: 0,
      totalTokenCount: 4332,
    });
    const report = makeServerReport({
      tokens: makeTokenUsage({
        promptTokenCount: 4444,
        candidatesTokenCount: 1110,
        thoughtsTokenCount: 166,
        toolUsePromptTokenCount: 0,
        totalTokenCount: 5720,
        calls: [callWithRound, callWithoutRound],
      }),
    });

    render(<TokensTab serverReport={report} />);

    expect(
      screen.queryByText(DEBUG_EMPTY_STATE_MESSAGES.tokenCalls),
    ).toBeNull();
    expect(screen.getByText('discovery')).toBeDefined();
    expect(screen.getByText('(round 1)')).toBeDefined();
    expect(screen.getByText('gemini-2.5-flash')).toBeDefined();
    expect(screen.getByText('1,111')).toBeDefined();

    expect(screen.getByText('synthesis')).toBeDefined();
    expect(screen.getByText('gemini-2.5-pro')).toBeDefined();
    expect(screen.getByText('3,333')).toBeDefined();
    expect(screen.getByText('888')).toBeDefined();
    expect(screen.getByText('4,332')).toBeDefined();
    expect(screen.queryByText('(round null)')).toBeNull();
  });

  it('renders the eight token fields of a call in order', () => {
    // Test: Per-call token fields.
    // Situation: The only call holds 300 cached tokens out of 1,200 prompt
    //   tokens and 40 tool-use prompt tokens.
    // Expectation: The call card shows the eight labels in order, each with
    //   its value, including the derived uncached prompt tokens (900) and
    //   cache hit rate (25%).
    const report = makeServerReport({
      tokens: makeTokenUsage({ calls: [makeTokenCall()] }),
    });

    render(<TokensTab serverReport={report} />);

    const callCard = screen.getByRole('listitem');
    expect(readFieldPairs(callCard.querySelector('dl'))).toEqual([
      ['Prompt', '1,200'],
      ['Cached', '300'],
      ['Uncached', '900'],
      ['Cache hit rate', '25%'],
      ['Candidates', '310'],
      ['Thoughts', '150'],
      ['Tool-use prompt', '40'],
      ['Total', '1,700'],
    ]);
  });

  it('renders the traffic type beside the model when the call has one', () => {
    // Test: Traffic type badge.
    // Situation: One call ran as ON_DEMAND and another as
    //   PROVISIONED_THROUGHPUT, each on its own model.
    // Expectation: Each traffic type is shown directly after its call's model.
    const report = makeServerReport({
      tokens: makeTokenUsage({
        calls: [
          makeTokenCall({
            model: 'gemini-2.5-flash',
            trafficType: 'ON_DEMAND',
          }),
          makeTokenCall({
            model: 'gemini-2.5-pro',
            trafficType: 'PROVISIONED_THROUGHPUT',
          }),
        ],
      }),
    });

    render(<TokensTab serverReport={report} />);

    expect(
      screen.getByText('gemini-2.5-flash').nextElementSibling?.textContent,
    ).toBe('ON_DEMAND');
    expect(
      screen.getByText('gemini-2.5-pro').nextElementSibling?.textContent,
    ).toBe('PROVISIONED_THROUGHPUT');
  });

  it('omits the traffic type badge when the call does not have a traffic type', () => {
    // Test: Call without a traffic type.
    // Situation: The only call has a null traffic type, as on the Gemini
    //   Developer API.
    // Expectation: An element does not follow the call's model.
    const report = makeServerReport({
      tokens: makeTokenUsage({
        calls: [
          makeTokenCall({ model: 'gemini-2.5-flash', trafficType: null }),
        ],
      }),
    });

    render(<TokensTab serverReport={report} />);

    expect(screen.getByText('gemini-2.5-flash').nextElementSibling).toBeNull();
  });
});

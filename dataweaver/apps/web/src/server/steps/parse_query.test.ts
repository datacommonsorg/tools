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

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { parseQuery } from '~/server/steps/parse_query';

const { generateContent, SKILL_PROMPT } = vi.hoisted(() => ({
  generateContent: vi.fn(),
  SKILL_PROMPT: 'Static parse query skill prompt.',
}));

vi.mock('~/server/clients/gemini', () => ({
  getGenAI: () => ({ models: { generateContent } }),
}));

vi.mock('~/server/config', () => ({
  getServiceConfig: () => ({ models: { parseQuery: 'test-model' } }),
  getSkillConfig: () => ({ systemPrompt: SKILL_PROMPT }),
}));

interface GeminiRequest {
  contents: string;
  config: { systemInstruction: string };
}

/** Returns the single request that parseQuery sent to the Gemini client. */
const getGeminiRequest = (): GeminiRequest => {
  expect(generateContent).toHaveBeenCalledTimes(1);
  return generateContent.mock.calls[0]?.[0] as GeminiRequest;
};

const ATLAS_CONTEXT = 'Previous queries: GDP of France';
const SELECTED_RESULTS_SUMMARY = 'France (GDP); Germany (GDP)';

describe('parseQuery prompt construction', () => {
  beforeEach(() => {
    generateContent.mockReset();
    generateContent.mockResolvedValue({
      text: '{"places":["France"],"topic":"economy","titles":{},"isFollowUp":false}',
    });
  });

  // Test: Request context for a standalone query.
  // Situation: The request carries atlas context, history, a chart selection,
  // and a summary of the selected results.
  // Expectation: The system instruction is the skill prompt alone, and every
  // request-derived hint is sent in the user turn ahead of the query.
  it('sends request-derived hints in the user turn', async () => {
    await parseQuery({
      query: 'compare these',
      atlasContext: ATLAS_CONTEXT,
      ancestorChainLength: 2,
      hasChartSelection: true,
      selectedResultsSummary: SELECTED_RESULTS_SUMMARY,
    });

    const request = getGeminiRequest();
    expect(request.config.systemInstruction).toBe(SKILL_PROMPT);
    expect(request.contents).toContain(`Atlas context: ${ATLAS_CONTEXT}`);
    expect(request.contents).toContain(
      'Previous conversation context exists (2 exchanges).',
    );
    expect(request.contents).toContain('Charts selected:');
    expect(request.contents).toContain(
      `Multiple chart cards selected with data: ${SELECTED_RESULTS_SUMMARY}`,
    );
    expect(request.contents.endsWith('Query: "compare these"')).toBe(true);
  });

  // Test: Request context for a follow-up answer.
  // Situation: The request carries atlas context and a follow-up chain.
  // Expectation: The system instruction is the skill prompt alone, and the
  // user turn carries the atlas context, the chain, and the current query.
  it('sends request-derived hints in the user turn of a follow-up', async () => {
    await parseQuery({
      query: 'France',
      atlasContext: ATLAS_CONTEXT,
      ancestorChainLength: 1,
      followUpContext: {
        originalQuery: 'GDP',
        followUps: [{ question: 'Which place?', answer: 'France' }],
      },
    });

    const request = getGeminiRequest();
    expect(request.config.systemInstruction).toBe(SKILL_PROMPT);
    expect(request.contents).toContain(`Atlas context: ${ATLAS_CONTEXT}`);
    expect(request.contents).toContain('Original query: "GDP"');
    expect(request.contents.endsWith('Current query: "France"')).toBe(true);
  });

  // Test: Query without request context.
  // Situation: The request has no history, atlas context, or selection.
  // Expectation: The user turn is the quoted query without a context block.
  it('sends only the query when the request has no context', async () => {
    await parseQuery({
      query: 'GDP of France',
      atlasContext: '',
      ancestorChainLength: 0,
    });

    const request = getGeminiRequest();
    expect(request.config.systemInstruction).toBe(SKILL_PROMPT);
    expect(request.contents).toBe('Query: "GDP of France"');
  });
});

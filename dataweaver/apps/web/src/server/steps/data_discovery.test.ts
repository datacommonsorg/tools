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
import { runToolLoop } from '~/server/steps/data_discovery';
import type { FollowUpContext } from '~/server/types';

const { generateContent, fetchMcpSkillPlaybook, SKILL_PROMPT } = vi.hoisted(
  () => ({
    generateContent: vi.fn(),
    fetchMcpSkillPlaybook: vi.fn(),
    SKILL_PROMPT: 'Static data discovery skill prompt.',
  }),
);

vi.mock('~/server/clients/gemini', () => ({
  getGenAI: () => ({ models: { generateContent } }),
}));

vi.mock('~/server/clients/mcp', () => ({
  callMcp: vi.fn(),
  fetchMcpSkillPlaybook,
}));

vi.mock('~/server/config', () => ({
  getServiceConfig: () => ({ models: { dataDiscovery: 'test-model' } }),
  getSkillConfig: () => ({ systemPrompt: SKILL_PROMPT }),
}));

interface GeminiRequest {
  contents: Array<{ role: string; parts: Array<{ text: string }> }>;
  config: { systemInstruction: string };
}

/** Returns the single request that runToolLoop sent to the Gemini client. */
const getGeminiRequest = (): GeminiRequest => {
  expect(generateContent).toHaveBeenCalledTimes(1);
  return generateContent.mock.calls[0]?.[0] as GeminiRequest;
};

const ATLAS_CONTEXT = 'Previous queries: GDP of France';
const PLAYBOOK = 'Playbook text from the MCP server.';
const FOLLOW_UP_CONTEXT: FollowUpContext = {
  originalQuery: 'GDP',
  followUps: [{ question: 'Which place?', answer: 'France' }],
};
const ANCESTOR_CHAIN = [
  { query: 'GDP of France', topic: 'economy', places: ['France'] },
];

describe('runToolLoop prompt construction', () => {
  beforeEach(() => {
    generateContent.mockReset();
    generateContent.mockResolvedValue({ text: '{}' });
    fetchMcpSkillPlaybook.mockReset();
    fetchMcpSkillPlaybook.mockResolvedValue(PLAYBOOK);
  });

  // Test: Request context for each shape of the first user message.
  // Situation: The request carries atlas context, a date range, and a target
  // place, for a plain query, a query with history, and a follow-up answer.
  // Expectation: The system instruction is the skill prompt plus the MCP
  // playbook, and the request-derived clauses are sent in the user turn
  // immediately ahead of the text that is specific to each shape.
  it.each([
    {
      label: 'a plain query',
      ancestorChain: [],
      followUpContext: undefined,
      shapeStart: 'Find statistical variables for "France"',
    },
    {
      label: 'a query with history',
      ancestorChain: ANCESTOR_CHAIN,
      followUpContext: undefined,
      shapeStart: 'CONVERSATION HISTORY:\nUser asked: "GDP of France"',
    },
    {
      label: 'a follow-up answer',
      ancestorChain: ANCESTOR_CHAIN,
      followUpContext: FOLLOW_UP_CONTEXT,
      shapeStart: 'FOLLOW-UP CONTEXT:\nOriginal question: "GDP"',
    },
  ])('sends request-derived clauses in the user turn for $label', async ({
    ancestorChain,
    followUpContext,
    shapeStart,
  }) => {
    await runToolLoop({
      place: 'France',
      query: 'unemployment',
      parsed: {
        places: ['France'],
        topic: 'unemployment',
        titles: {},
        isFollowUp: false,
        dateRange: { start: '2010', end: '2020' },
      },
      atlasContext: ATLAS_CONTEXT,
      ancestorChain,
      followUpContext,
      geminiTools: [],
    });

    const request = getGeminiRequest();
    expect(request.config.systemInstruction).toBe(
      `${SKILL_PROMPT}\n\nDATA COMMONS MCP PLAYBOOK:\n${PLAYBOOK}`,
    );

    expect(request.contents).toHaveLength(1);
    expect(request.contents[0]?.role).toBe('user');
    const userText = request.contents[0]?.parts[0]?.text ?? '';
    expect(userText.startsWith('ATLAS CONTEXT')).toBe(true);
    expect(userText).toContain(ATLAS_CONTEXT);
    expect(userText).toContain(
      'DATE CONSTRAINT: The user wants data limited to 2010 through 2020.',
    );
    expect(userText).toContain('TARGET PLACE: "France"');
    expect(userText).toContain(`relevant to this location.\n\n${shapeStart}`);
    expect(
      userText.endsWith(
        'Find statistical variables for "France" related to: "unemployment"',
      ),
    ).toBe(true);
  });

  // Test: MCP playbook unavailable.
  // Situation: The MCP server does not return a playbook.
  // Expectation: The system instruction is the skill prompt alone.
  it('uses the skill prompt alone when the playbook is unavailable', async () => {
    fetchMcpSkillPlaybook.mockResolvedValue(null);

    await runToolLoop({
      place: 'Earth',
      query: 'unemployment',
      parsed: {
        places: ['Earth'],
        topic: 'unemployment',
        titles: {},
        isFollowUp: false,
      },
      atlasContext: '',
      ancestorChain: [],
      noExplicitPlace: true,
      geminiTools: [],
    });

    const request = getGeminiRequest();
    expect(request.config.systemInstruction).toBe(SKILL_PROMPT);
    expect(request.contents[0]?.parts[0]?.text).toMatch(
      /^TARGET PLACE: The user did not mention a specific place\./,
    );
  });
});

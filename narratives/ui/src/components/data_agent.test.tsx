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
 * @fileoverview Tests for DataAgent turn rendering, new-turn and
 * reasoning-close scrolling, and its skeleton handoff timing.
 */

import { readFileSync } from 'node:fs';
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DataAgent, HANDOFF_MS, TurnView } from '@/src/components/data_agent';
import { COMPOSER_DISCLAIMER_TEXT } from '@/src/components/note_composer';
import { DISCLAIMER_TEXT } from '@/src/components/note_disclaimer';
import { ANSWER_SETTLE_MAX_MS } from '@/src/components/panel_answer';
import { DEBUG_PANEL_COPY } from '@/src/components/panel_debug/copy_debug';
import { CLOSE_REASONING_LABEL, RETRY_LABEL } from '@/src/config/copy_chat';
import { SCROLL_PIN_OFFSET_PX } from '@/src/config/motion';
import {
  ChatSessionContext,
  type ChatSessionContextValue,
} from '@/src/hooks/chat_session_context';
import { resetDebugModeCacheForTests } from '@/src/hooks/use_debug_mode';
import type { ChatTurn } from '@/src/hooks/use_sse_chat';
import { parseServerDebugReport } from '@/src/types/debug_report';

class NoopResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
}

let originalUrl = '';

beforeEach(() => {
  originalUrl = window.location.href;
  vi.stubGlobal('ResizeObserver', NoopResizeObserver);
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ status: 'ok', debug_report: 'off' }),
    })),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  resetDebugModeCacheForTests();
  window.history.replaceState(null, '', originalUrl);
});

/** Returns the surface over a settled chat state holding `turns`. */
const chatSurface = (turns: ChatTurn[], send = vi.fn()) => {
  const chat: ChatSessionContextValue = {
    turns,
    isStreaming: false,
    error: null,
    send,
    stop: vi.fn(),
    verificationModal: { status: 'closed' },
    completeVerification: vi.fn(),
    cancelVerification: vi.fn(),
    newChat: vi.fn(),
    isDrawerOpen: false,
    toggleDrawer: vi.fn(),
    closeDrawer: vi.fn(),
  };
  return (
    <ChatSessionContext.Provider value={chat}>
      <DataAgent />
    </ChatSessionContext.Provider>
  );
};

/** Renders the surface over a settled chat state holding `turns`. */
const renderTurns = (turns: ChatTurn[], send = vi.fn()) =>
  render(chatSurface(turns, send));

/** Returns a turn that ended in `error` with `error` as its message. */
const buildErrorTurn = (error: string, isRetryable: boolean): ChatTurn => ({
  userMessage: 'What is the population of France?',
  status: 'error',
  error,
  isRetryable,
  toolCalls: [],
  thoughts: [],
  text: '',
  blocks: [],
  provenance: [],
});

describe('DataAgent refused and clarification turns', () => {
  it('renders a refused turn as a neutral notice card, not an error card', () => {
    // Test: Rendering a refused turn in DataAgent.
    // Situation: The chat holds a refused turn with a refusal notice message.
    // Expectation: The notice message is rendered in a note region using the
    //              theme surface token, without error styling and without a
    //              ReasoningBlock.
    const { container } = renderTurns([
      {
        userMessage: 'How much does a latte cost in Seattle?',
        status: 'refused',
        refusalMessage:
          'That request is outside the public statistical data this service covers (retail coffee prices). Ask about a demographic, economic, health, climate, or social indicator for a place.',
        toolCalls: [],
        thoughts: [],
        text: '',
        blocks: [],
        provenance: [],
      },
    ]);

    const notice = screen.getByRole('note');
    expect(notice.textContent).toContain('retail coffee prices');
    expect(notice.className).toContain('bg-surface-soft');
    expect(notice.className).not.toContain('bg-error-surface');
    expect(container.querySelector('.bg-error-surface')).toBeNull();
    expect(screen.queryByText('Reasoning details')).toBeNull();
  });

  it('omits the completed reasoning placeholder on a clarification turn with no data calls', () => {
    // Test: Rendering a completed clarification turn in DataAgent.
    // Situation: A turn completes with a clarification question as its only
    //            text block, while `thoughts`, `toolCalls`, and `provenance`
    //            are all empty.
    // Expectation: The clarification text is rendered and the completed
    //              ReasoningBlock placeholder is omitted.
    const clarification =
      'Are you referring to the state of Georgia in the United States or the country of Georgia?';
    renderTurns([
      {
        userMessage: 'What is the population of Georgia?',
        status: 'done',
        toolCalls: [],
        thoughts: [],
        text: clarification,
        blocks: [{ index: 0, type: 'text', markdown: clarification }],
        provenance: [],
      },
    ]);

    expect(
      screen.getByText(
        'Are you referring to the state of Georgia in the United States or the country of Georgia?',
      ),
    ).toBeDefined();
    expect(screen.queryByText('Reasoning details')).toBeNull();
    expect(
      screen.queryByText(
        'Analyzed the query and retrieved relevant data from Data Commons.',
      ),
    ).toBeNull();
  });

  it('shows the error and no answer panel for an error turn with only chart blocks', () => {
    // Test: A failed turn that streamed charts but no prose.
    // Situation: A turn ends in `error` holding a single chart block and no
    //   answer text.
    // Expectation: The error message renders and no answer panel, chart, or
    //   Markdown body does.
    const { container } = render(
      <TurnView
        turn={{
          userMessage: 'What is the population of France?',
          status: 'error',
          error: 'The agent failed to finish the answer.',
          toolCalls: [],
          thoughts: [],
          text: '',
          blocks: [
            {
              index: 0,
              type: 'chart',
              chart: {
                vizType: 'line',
                title: 'Population, France',
                variableDcids: ['Count_Person'],
                placeDcids: ['country/FRA'],
              },
            },
          ],
          provenance: [],
        }}
        index={0}
        isLast
        isStreaming={false}
      />,
    );

    expect(
      screen.getByText('The agent failed to finish the answer.'),
    ).toBeDefined();
    expect(container.querySelector('.max-w-4xl.grid')).toBeNull();
    expect(container.querySelector('.dc-chart-card')).toBeNull();
    expect(container.querySelector('.markdown-body')).toBeNull();
  });
});

describe('DataAgent error turns', () => {
  it('follows a retryable error with an inline button that resubmits the query', () => {
    // Test: Retrying a transient failed turn.
    // Situation: The chat holds a retryable error turn with the high-traffic
    //            message.
    // Expectation: The notice renders the message followed inline by the
    //              "Try again" button, and clicking the button sends the
    //              turn's question again.
    const send = vi.fn();
    const message = 'We are experiencing unusually high traffic.';
    renderTurns([buildErrorTurn(message, true)], send);

    expect(screen.getByTestId('turn-error-notice').textContent).toBe(
      `${message} ${RETRY_LABEL}`,
    );
    const retry = screen.getByRole('button', { name: RETRY_LABEL });
    fireEvent.click(retry);
    expect(send).toHaveBeenCalledWith('What is the population of France?');
  });

  it.each([
    'The response could not be generated.',
    'Chat is temporarily unavailable. Please try again later.',
    'HTTP 422 Unprocessable Entity',
  ])('shows non-retryable error %j without a retry button', (message) => {
    // Test: Rendering a failed turn that is not retryable.
    // Situation: The turn carries `isRetryable: false`, including a message
    //            whose prose mentions trying again later.
    // Expectation: The message is rendered verbatim and no retry button is
    //              shown.
    renderTurns([buildErrorTurn(message, false)]);

    screen.getByText(message);
    expect(screen.queryByRole('button', { name: RETRY_LABEL })).toBeNull();
  });

  it.each([
    'chat_disabled',
    'daily_token_budget_exhausted',
    'hourly_token_budget_exhausted',
    'model_armor_unavailable',
    'classifier_unavailable',
  ])('renders Markdown links for non-retryable %j errors', (terminalReason) => {
    // Test: A turn ended with an operator-configured unavailable message.
    // Situation: The turn is non-retryable, its error contains a Markdown
    //            link, and `terminalReason` is one of the reasons that emits
    //            `chat.unavailable_message`.
    // Expectation: The notice renders the message text with a clickable link
    //              in place of the Markdown syntax and no retry button.
    renderTurns([
      {
        ...buildErrorTurn(
          'Paused. Explore [other tools](https://datacommons.org).',
          false,
        ),
        terminalReason,
      },
    ]);

    expect(screen.getByTestId('turn-error-notice').textContent).toBe(
      'Paused. Explore other tools.',
    );
    expect(
      screen.getByRole('link', { name: 'other tools' }).getAttribute('href'),
    ).toBe('https://datacommons.org');
    expect(screen.queryByRole('button', { name: RETRY_LABEL })).toBeNull();
  });

  it.each([
    { terminalReason: undefined, isRetryable: false },
    { terminalReason: 'chat_disabled', isRetryable: undefined },
    { terminalReason: 'config_missing', isRetryable: false },
    { terminalReason: 'internal_error', isRetryable: true },
    { terminalReason: 'chat_disabled', isRetryable: true },
    { terminalReason: 'daily_token_budget_exhausted', isRetryable: true },
    { terminalReason: 'hourly_token_budget_exhausted', isRetryable: true },
    { terminalReason: 'model_armor_unavailable', isRetryable: true },
    { terminalReason: 'classifier_unavailable', isRetryable: true },
  ] as const)('renders Markdown as plain text when terminalReason=$terminalReason and isRetryable=$isRetryable', ({
    terminalReason,
    isRetryable,
  }) => {
    // Test: An error turn that does not carry `chat.unavailable_message`.
    // Situation: The error contains Markdown link syntax and arrives with a
    //            non-allowlisted reason, a retryable flag, or omitted
    //            `isRetryable`.
    // Expectation: The message renders verbatim with no `<a>` link element.
    const message = 'The topic "[x](https://example.com)" is out of scope.';
    renderTurns([
      {
        ...buildErrorTurn(message, false),
        isRetryable,
        terminalReason,
      },
    ]);

    const notice = screen.getByTestId('turn-error-notice');
    expect(notice.textContent).toBe(
      isRetryable ? `${message} ${RETRY_LABEL}` : message,
    );
    expect(notice.querySelector('a')).toBeNull();
  });

  it('omits the retry button when the turn view has no ask handler', () => {
    // Test: Rendering a retryable turn without a way to resend it.
    // Situation: `TurnView` renders a retryable error turn with no `onAsk`.
    // Expectation: The message is rendered and no retry button is shown, so
    //              no control renders that does nothing.
    const message = 'We are experiencing unusually high traffic.';
    render(
      <TurnView
        turn={buildErrorTurn(message, true)}
        index={0}
        isLast
        isStreaming={false}
      />,
    );

    expect(screen.getByTestId('turn-error-notice').textContent).toBe(message);
    expect(screen.queryByRole('button', { name: RETRY_LABEL })).toBeNull();
  });
});

describe('DataAgent New chat', () => {
  it('drops an unsent follow-up when the chat is emptied', () => {
    // Test: New chat with a follow-up typed but not sent.
    // Situation: The chat holds an answered turn, the user types a follow-up
    //            into the prompt, and New chat then empties the chat.
    // Expectation: The landing view's prompt is empty, so the draft does not
    //              carry over into the new chat.
    const { rerender } = renderTurns([
      {
        userMessage: 'What is the population of France?',
        status: 'done',
        toolCalls: [],
        thoughts: [],
        text: 'About 68 million.',
        blocks: [{ index: 0, type: 'text', markdown: 'About 68 million.' }],
        provenance: [],
      },
    ]);
    fireEvent.change(
      screen.getByRole('textbox', { name: 'Ask a follow-up question' }),
      { target: { value: 'And Germany?' } },
    );

    rerender(chatSurface([]));

    const prompt = screen.getByRole('textbox', {
      name: 'Ask a question to explore relevant statistical data',
    });
    expect((prompt as HTMLTextAreaElement).value).toBe('');
  });
});

describe('DataAgent prompt box disclaimer', () => {
  it('shows the short wording under the prompt box, not the answer note', () => {
    // Test: The disclaimer under the follow-up prompt box.
    // Situation: The chat holds an answered turn, so the sticky prompt box
    //            renders with its disclaimer.
    // Expectation: The prompt box holds the short wording, and the long
    //              answer wording is neither under the prompt box nor merged
    //              into the short one.
    renderTurns([
      {
        userMessage: 'What is the population of France?',
        status: 'done',
        toolCalls: [],
        thoughts: [],
        text: 'About 68 million.',
        blocks: [{ index: 0, type: 'text', markdown: 'About 68 million.' }],
        provenance: [],
      },
    ]);

    expect(COMPOSER_DISCLAIMER_TEXT).not.toContain(DISCLAIMER_TEXT);
    expect(DISCLAIMER_TEXT).not.toContain(COMPOSER_DISCLAIMER_TEXT);
    // The prompt column: the parent of the input's form.
    const promptBox = screen
      .getByRole('textbox', { name: 'Ask a follow-up question' })
      .closest('form')?.parentElement;
    expect(promptBox?.textContent).toContain(COMPOSER_DISCLAIMER_TEXT);
    expect(promptBox?.textContent).not.toContain(DISCLAIMER_TEXT);
  });
});

describe('DataAgent new-turn scroll', () => {
  const turn: ChatTurn = {
    userMessage: 'What is the population of France?',
    status: 'done',
    toolCalls: [],
    thoughts: [],
    text: 'About 68 million.',
    blocks: [{ index: 0, type: 'text', markdown: 'About 68 million.' }],
    provenance: [],
  };

  it('scrolls <main>, not the window, to a newly added question', () => {
    // Test: A follow-up question is added to the chat.
    // Situation: The surface renders inside <main>, the app's scroll
    //            container, and a second turn is appended.
    // Expectation: The glide scrolls <main>; the window does not move.
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      frames.push(callback);
      return frames.length;
    });
    const windowScrollTo = vi.fn();
    vi.stubGlobal('scrollTo', windowScrollTo);
    const { rerender } = render(<main>{chatSurface([turn])}</main>);
    const mainScrollTo = vi.fn();
    screen.getByRole('main').scrollTo = mainScrollTo;

    rerender(
      <main>
        {chatSurface([turn, { ...turn, userMessage: 'And Germany?' }])}
      </main>,
    );
    frames.shift()?.(performance.now());

    expect(mainScrollTo).toHaveBeenCalled();
    expect(windowScrollTo).not.toHaveBeenCalled();
  });

  it("pins a newly added question SCROLL_PIN_OFFSET_PX below the band's top", () => {
    // Test: Where the new-turn glide lands.
    // Situation: A second turn is appended whose question sits 600px down
    //            <main>, and the glide runs past its hold window.
    // Expectation: <main> ends scrolled to 600px minus SCROLL_PIN_OFFSET_PX.
    vi.stubGlobal('matchMedia', () => ({ matches: false }));
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      frames.push(callback);
      return frames.length;
    });
    const { rerender } = render(<main>{chatSurface([turn])}</main>);
    const main = screen.getByRole('main');
    const mainScrollTo = vi.fn();
    main.scrollTo = mainScrollTo;

    vi.spyOn(performance, 'now').mockReturnValue(10_000);
    rerender(
      <main>
        {chatSurface([turn, { ...turn, userMessage: 'And Germany?' }])}
      </main>,
    );
    const question = main.querySelector<HTMLElement>('[data-turn-index="1"]');
    if (question) {
      Object.defineProperty(question, 'offsetTop', { value: 600 });
    }
    // Run the frames past the glide and hold windows.
    vi.spyOn(performance, 'now').mockReturnValue(20_000);
    while (frames.length > 0) frames.shift()?.(performance.now());

    expect(mainScrollTo.mock.lastCall).toEqual([0, 600 - SCROLL_PIN_OFFSET_PX]);
  });
});

describe('TurnView closing the reasoning', () => {
  it.each([
    [-100, 400 - SCROLL_PIN_OFFSET_PX],
    [100, undefined],
  ])('scrolls back to a question at %dpx only when it is above the band', (questionTop, target) => {
    // Test: Closing the reasoning from its end brings the question back.
    // Situation: A finished turn renders inside <main>, scrolled to 500px,
    //            with its reasoning open. The question's top sits 100px above
    //            the band, or 100px inside it, when the reader clicks close.
    // Expectation: Above the band, the glide ends with the question
    //              SCROLL_PIN_OFFSET_PX under the band's top; inside it,
    //              nothing scrolls.
    vi.stubGlobal('matchMedia', () => ({ matches: false }));
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      frames.push(callback);
      return frames.length;
    });
    const turn: ChatTurn = {
      userMessage: 'What is the population of France?',
      status: 'done',
      toolCalls: [],
      thoughts: [{ text: 'Looked it up.', phase: 'discovery' }],
      text: 'About 68 million.',
      blocks: [{ index: 0, type: 'text', markdown: 'About 68 million.' }],
      provenance: [],
    };
    render(
      <main>
        <TurnView turn={turn} index={0} isLast isStreaming={false} />
      </main>,
    );
    const main = screen.getByRole('main');
    Object.defineProperty(main, 'scrollTop', { value: 500 });
    const mainScrollTo = vi.fn();
    main.scrollTo = mainScrollTo;
    const question = main.querySelector<HTMLElement>('[data-turn-index="0"]');
    if (question) {
      question.getBoundingClientRect = () => ({ top: questionTop }) as DOMRect;
    }
    fireEvent.click(screen.getByRole('button', { name: /^Reasoning details/ }));

    vi.spyOn(performance, 'now').mockReturnValue(10_000);
    fireEvent.click(
      screen.getByRole('button', { name: CLOSE_REASONING_LABEL }),
    );
    // Run the glide's frames past its full duration.
    vi.spyOn(performance, 'now').mockReturnValue(20_000);
    while (frames.length > 0) frames.shift()?.(performance.now());

    expect(mainScrollTo.mock.lastCall).toEqual(
      target === undefined ? undefined : [0, target],
    );
  });
});

describe('TurnView glide cancel', () => {
  const finishedTurn: ChatTurn = {
    userMessage: 'What is the population of France?',
    status: 'done',
    toolCalls: [],
    thoughts: [{ text: 'Looked it up.', phase: 'discovery' }],
    text: 'About 68 million.',
    blocks: [{ index: 0, type: 'text', markdown: 'About 68 million.' }],
    provenance: [],
  };

  /** Renders the turn scrolled past its question and closes the reasoning. */
  const closeReasoning = () => {
    vi.stubGlobal('matchMedia', () => ({ matches: false }));
    vi.stubGlobal('requestAnimationFrame', () => 7);
    const cancelAnimationFrame = vi.fn();
    vi.stubGlobal('cancelAnimationFrame', cancelAnimationFrame);
    const view = render(
      <main>
        <TurnView turn={finishedTurn} index={0} isLast isStreaming={false} />
      </main>,
    );
    const main = screen.getByRole('main');
    Object.defineProperty(main, 'scrollTop', { value: 500 });
    main.scrollTo = vi.fn();
    const question = main.querySelector<HTMLElement>('[data-turn-index="0"]');
    if (question) {
      question.getBoundingClientRect = () => ({ top: -100 }) as DOMRect;
    }
    fireEvent.click(screen.getByRole('button', { name: /^Reasoning details/ }));
    fireEvent.click(
      screen.getByRole('button', { name: CLOSE_REASONING_LABEL }),
    );
    return { ...view, cancelAnimationFrame };
  };

  it('cancels the glide in flight when the turn unmounts', () => {
    // Test: Unmounting stops the scroll back to the question.
    // Situation: The reader closes the reasoning, starting a glide, and the
    //            turn unmounts before its next frame.
    // Expectation: The queued frame is canceled.
    const { unmount, cancelAnimationFrame } = closeReasoning();
    expect(cancelAnimationFrame).not.toHaveBeenCalled();

    unmount();
    expect(cancelAnimationFrame).toHaveBeenCalledWith(7);
  });

  it('cancels the glide in flight when a new one starts', () => {
    // Test: A second close replaces the first glide.
    // Situation: The reader closes the reasoning, reopens it, and closes it
    //            again before the first glide's next frame.
    // Expectation: The first glide's queued frame is canceled.
    const { cancelAnimationFrame } = closeReasoning();

    fireEvent.click(screen.getByRole('button', { name: /^Reasoning details/ }));
    fireEvent.click(
      screen.getByRole('button', { name: CLOSE_REASONING_LABEL }),
    );
    expect(cancelAnimationFrame).toHaveBeenCalledWith(7);
  });
});

describe('DataAgent skeleton handoff', () => {
  it('keeps HANDOFF_MS equal to the --animate-stream-in duration', () => {
    // Test: The skeleton unmount timer against the answer's fade-in.
    // Situation: HANDOFF_MS unmounts the skeleton; --animate-stream-in in
    //            index.css fades the answer in over it.
    // Expectation: Both durations are equal, so the skeleton is not removed
    //              before or long after the answer has fully appeared.
    // Vitest runs from the ui/ package root.
    const css = readFileSync('src/index.css', 'utf8');
    const duration = css.match(/--animate-stream-in:\s*stream-in\s+(\d+)ms/);
    expect(duration).not.toBeNull();
    expect(Number(duration?.[1])).toBe(HANDOFF_MS);
  });

  it('times the skeleton fade through --tw-duration only', () => {
    // Test: The handoff fade leaves reduced motion instant.
    // Situation: A turn streams in discovery, showing the skeleton.
    // Expectation: The skeleton's fade wrapper sets `--tw-duration`, which
    //              only the motion-safe transition reads, not
    //              `transition-duration`.
    const turn: ChatTurn = {
      userMessage: 'What is the population of France?',
      status: 'discovery',
      toolCalls: [],
      thoughts: [],
      text: '',
      blocks: [],
      provenance: [],
    };
    const { container } = render(
      <TurnView turn={turn} index={0} isLast isStreaming />,
    );
    const fade = container.querySelector<HTMLElement>(
      '[class*="transition-opacity"]',
    );
    expect(fade?.style.getPropertyValue('--tw-duration')).toBe(
      `${HANDOFF_MS}ms`,
    );
    expect(fade?.style.transitionDuration).toBe('');
  });

  it('fills --animate-stream-in backwards only', () => {
    // Test: The answer reveal's fill mode.
    // Situation: A `both` or `forwards` fill keeps the opacity animation in
    //   effect after it ends, so the answer holds a stacking context that
    //   traps chart dialogs beneath the sticky header and prompt.
    // Expectation: The token fills backwards and never forwards.
    const css = readFileSync('src/index.css', 'utf8');
    const token = css.match(/--animate-stream-in:([^;]*);/)?.[1];
    expect(token).toMatch(/\bbackwards\b/);
    expect(token).not.toMatch(/\b(both|forwards)\b/);
  });

  it('holds the answer invisible behind the skeleton until it settles', () => {
    // Test: The skeleton handoff after synthesis.
    // Situation: A streaming turn in the synthesis phase already holds a
    //   text block and a chart block, then finishes, and its chart never
    //   draws.
    // Expectation: During synthesis only the skeleton renders. Once the turn
    //   is done the answer mounts invisible and aria-hidden behind a fully
    //   visible skeleton; when the settle cap passes, the answer shows and
    //   the skeleton fades.
    vi.useFakeTimers();
    const synthesizing: ChatTurn = {
      userMessage: 'What is the population of France?',
      status: 'synthesis',
      toolCalls: [],
      thoughts: [],
      text: 'France has about 68 million people.',
      blocks: [
        {
          index: 0,
          type: 'text',
          markdown: 'France has about 68 million people.',
        },
        {
          index: 1,
          type: 'chart',
          chart: {
            vizType: 'line',
            title: 'Population, France',
            variableDcids: ['Count_Person'],
            placeDcids: ['country/FRA'],
          },
        },
      ],
      provenance: [],
    };
    const { container, rerender } = render(
      <TurnView turn={synthesizing} index={0} isLast isStreaming />,
    );

    expect(container.querySelector('.bg-skeleton-bar')).not.toBeNull();
    expect(container.querySelector('.markdown-body')).toBeNull();

    rerender(
      <TurnView
        turn={{ ...synthesizing, status: 'done' }}
        index={0}
        isLast
        isStreaming
      />,
    );
    const cell = container.querySelector('.max-w-4xl.grid');
    const [skeleton, answer] = Array.from(cell?.children ?? []);
    expect(skeleton.querySelector('.bg-skeleton-bar')).not.toBeNull();
    expect(skeleton.classList.contains('opacity-0')).toBe(false);
    expect(answer.querySelector('.markdown-body')).not.toBeNull();
    expect(answer.classList.contains('invisible')).toBe(true);
    expect(answer.getAttribute('aria-hidden')).toBe('true');

    act(() => {
      vi.advanceTimersByTime(ANSWER_SETTLE_MAX_MS);
    });

    expect(answer.classList.contains('invisible')).toBe(false);
    expect(answer.getAttribute('aria-hidden')).toBeNull();
    expect(skeleton.classList.contains('opacity-0')).toBe(true);
  });

  it('renders a single DebugPanel for an unanswered settled turn under ?debug', () => {
    // Test: Debug panel rendering on unanswered settled turns in TurnView.
    // Situation: A refused turn rendered under ?debug=1.
    // Expectation: Exactly one DebugPanel trigger button renders.
    window.history.replaceState(null, '', '/?debug=1');
    renderTurns([
      {
        userMessage: 'How much does a latte cost in Seattle?',
        status: 'refused',
        refusalMessage: 'Request outside scope.',
        toolCalls: [],
        thoughts: [],
        text: '',
        blocks: [],
        provenance: [],
      },
    ]);

    const debugButtons = screen.getAllByLabelText(
      DEBUG_PANEL_COPY.openButtonLabel,
    );
    expect(debugButtons).toHaveLength(1);
  });

  it('renders exactly one DebugPanel on an answered settled turn without duplication', () => {
    // Test: No duplicate DebugPanel trigger when showAnswer is true.
    // Situation: An answered completed turn rendered under ?debug=1.
    // Expectation: Exactly one DebugPanel trigger button renders (from AnswerPanel, not duplicated by TurnView).
    window.history.replaceState(null, '', '/?debug=1');
    renderTurns([
      {
        userMessage: 'What is the population of France?',
        status: 'done',
        toolCalls: [],
        thoughts: [],
        text: 'France has about 68 million people.',
        blocks: [
          {
            index: 0,
            type: 'text',
            markdown: 'France has about 68 million people.',
          },
        ],
        provenance: [],
      },
    ]);

    const debugButtons = screen.getAllByLabelText(
      DEBUG_PANEL_COPY.openButtonLabel,
    );
    expect(debugButtons).toHaveLength(1);
  });

  it('omits DebugPanel on an in-progress streaming turn under ?debug', () => {
    // Test: Debug panel gating during active turn streaming.
    // Situation: An in-progress turn with status 'discovery' rendered under ?debug=1.
    // Expectation: No DebugPanel trigger button renders.
    window.history.replaceState(null, '', '/?debug=1');
    renderTurns([
      {
        userMessage: 'What is the population of France?',
        status: 'discovery',
        toolCalls: [],
        thoughts: [],
        text: 'Generating...',
        blocks: [],
        provenance: [],
      },
    ]);

    expect(
      screen.queryByLabelText(DEBUG_PANEL_COPY.openButtonLabel),
    ).toBeNull();
  });

  it('renders DebugPanel without ?debug when /agent/health reports debug_report on', async () => {
    // Test: Debug panel display gated on debug report mode on without ?debug.
    // Situation: URL debug is absent, /agent/health reports debug_report: 'on', turn is stopped.
    // Expectation: DebugPanel trigger button renders for settled turn.
    window.history.replaceState(null, '', '/');
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/agent/health')) {
          return {
            ok: true,
            status: 200,
            json: async () => ({ status: 'ok', debug_report: 'on' }),
          };
        }
        throw new Error(`Unexpected url: ${url}`);
      }),
    );

    renderTurns([
      {
        userMessage: 'What is the population of France?',
        status: 'done',
        stopped: true,
        toolCalls: [],
        thoughts: [],
        text: '',
        blocks: [],
        provenance: [],
      },
    ]);

    await waitFor(() => {
      expect(
        screen.getByLabelText(DEBUG_PANEL_COPY.openButtonLabel),
      ).toBeDefined();
    });
  });

  it('renders DebugPanel without ?debug when turn.serverReport is present', () => {
    // Test: Debug panel rendering when serverReport is attached.
    // Situation: URL debug is absent, turn has serverReport attached.
    // Expectation: DebugPanel trigger button renders.
    window.history.replaceState(null, '', '/');
    const serverReport = parseServerDebugReport({
      turn_id: 't1',
      terminal_state: 'refused',
      duration_ms: 50,
      tokens: {},
    });
    expect(serverReport).not.toBeNull();
    if (!serverReport) {
      throw new Error('Expected serverReport to parse');
    }

    renderTurns([
      {
        userMessage: 'What is the population of France?',
        status: 'refused',
        refusalMessage: 'Refused query.',
        toolCalls: [],
        thoughts: [],
        text: '',
        blocks: [],
        provenance: [],
        serverReport,
      },
    ]);

    expect(
      screen.getByLabelText(DEBUG_PANEL_COPY.openButtonLabel),
    ).toBeDefined();
  });

  it.each([
    'flag',
    'off',
  ])('omits DebugPanel without ?debug when /agent/health returns %s', async (mode) => {
    // Test: Debug panel suppressed when server mode is flag or off.
    // Situation: URL debug is absent, /agent/health reports mode flag or off.
    // Expectation: DebugPanel is not rendered.
    window.history.replaceState(null, '', '/');
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ status: 'ok', debug_report: mode }),
    }));
    vi.stubGlobal('fetch', fetchMock);

    renderTurns([
      {
        userMessage: 'What is the population of France?',
        status: 'refused',
        refusalMessage: 'Refused query.',
        toolCalls: [],
        thoughts: [],
        text: '',
        blocks: [],
        provenance: [],
      },
    ]);

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    expect(
      screen.queryByLabelText(DEBUG_PANEL_COPY.openButtonLabel),
    ).toBeNull();
  });
});

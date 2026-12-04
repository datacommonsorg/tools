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
 * @fileoverview Tests root App behavior: tab resets and scroll restoration,
 * the unavailable view while chat is disabled, and route- and chat-gated
 * reCAPTCHA session bootstrap.
 */

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { useReducedMotion } from 'motion/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '@/src/app';
import {
  REASONING_DEFAULT_PHASE_LABEL,
  REASONING_VERIFYING_LABEL,
  RECAPTCHA_MODAL_TITLE,
} from '@/src/config/copy_chat';
import {
  DEFAULT_INSTANCE_CONFIG,
  resetInstanceConfigForTests,
} from '@/src/config/instance_config';
import {
  DEFAULT_UNAVAILABLE_TITLE,
  resetRuntimeConfigForTests,
} from '@/src/config/runtime_config';
import type {
  GrecaptchaEnterprise,
  GrecaptchaRenderParameters,
} from '@/src/types/grecaptcha';
import * as recaptchaLoader from '@/src/utils/load_recaptcha';

vi.mock('motion/react', async (importOriginal) => ({
  ...(await importOriginal<typeof import('motion/react')>()),
  useReducedMotion: vi.fn(),
}));

/** The landing prompt's accessible name. */
const LANDING_PROMPT = 'Ask a question to explore relevant statistical data';

/** A custom message for the chat-disabled cases. */
const UNAVAILABLE_MESSAGE = 'Chat is paused for maintenance.';

class NoopResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
}

/** Moves to `hash`, as a click on a section link does. */
const goTo = (hash: string): void => {
  act(() => {
    window.location.hash = hash;
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  });
};

/**
 * Replaces `#runtime-config` with one that disables chat with a custom
 * message, and clears the cached runtime configuration.
 */
const writeChatDisabledSlot = (): void => {
  document.getElementById('runtime-config')?.remove();
  const slot = document.createElement('script');
  slot.id = 'runtime-config';
  slot.type = 'application/json';
  slot.textContent = JSON.stringify({
    enable_chat: false,
    unavailable_message: UNAVAILABLE_MESSAGE,
  });
  document.head.appendChild(slot);
  resetRuntimeConfigForTests();
};

beforeEach(() => {
  window.location.hash = '';
  vi.mocked(useReducedMotion).mockReturnValue(true);
  vi.stubGlobal('ResizeObserver', NoopResizeObserver);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.location.hash = '';
  document.getElementById('runtime-config')?.remove();
  document.getElementById('instance-config')?.remove();
  recaptchaLoader.resetRecaptchaLoaderForTests();
  resetRuntimeConfigForTests();
  resetInstanceConfigForTests();
});

describe('App', () => {
  it('drops an answer still streaming when the user leaves the Data Agent tab', async () => {
    // Test: Leaving the Data Agent tab mid-answer.
    // Situation: A question is streaming when the user opens Key Metrics and
    //   then comes back.
    // Expectation: The request is aborted on the way out, and the Data Agent
    //   tab shows the empty landing view again.
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => ({
      ok: true,
      status: 200,
      statusText: 'OK',
      // An answer that never finishes, and fails on abort as fetch does.
      body: new ReadableStream<Uint8Array>({
        start(controller) {
          init.signal?.addEventListener('abort', () =>
            controller.error(
              new DOMException('The operation was aborted.', 'AbortError'),
            ),
          );
        },
      }),
    }));
    vi.stubGlobal('fetch', fetchMock);
    render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: LANDING_PROMPT }), {
      target: { value: 'What is the population of France?' },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    });
    expect(screen.getByText('What is the population of France?')).toBeTruthy();

    goTo('#/metrics');
    expect(fetchMock.mock.calls[0][1].signal?.aborted).toBe(true);

    goTo('#/');
    expect(screen.getByRole('textbox', { name: LANDING_PROMPT })).toBeTruthy();
    expect(screen.queryByText('What is the population of France?')).toBeNull();
  });

  it('keeps a streaming answer when the route changes but the view does not', async () => {
    // Test: A route change that stays on the Data Agent.
    // Situation: A question is streaming at '#/' when the hash becomes
    //   '#/agent', which shows the same Data Agent view.
    // Expectation: The request is not aborted and the question stays on
    //   screen.
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => ({
      ok: true,
      status: 200,
      statusText: 'OK',
      body: new ReadableStream<Uint8Array>({
        start(controller) {
          init.signal?.addEventListener('abort', () =>
            controller.error(
              new DOMException('The operation was aborted.', 'AbortError'),
            ),
          );
        },
      }),
    }));
    vi.stubGlobal('fetch', fetchMock);
    render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: LANDING_PROMPT }), {
      target: { value: 'What is the population of France?' },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    });

    goTo('#/agent');
    expect(fetchMock.mock.calls[0][1].signal?.aborted).toBe(false);
    expect(screen.getByText('What is the population of France?')).toBeTruthy();
  });

  it('scrolls <main> back to its top when the user switches tabs', () => {
    // Test: Switching from the Data Agent tab to Key Metrics.
    // Situation: <main> is the app's scroll container; the page itself does
    //   not scroll.
    // Expectation: <main> is scrolled to its top and the window is not.
    const mainScrollTo = vi.fn();
    const windowScrollTo = vi.fn();
    vi.stubGlobal('scrollTo', windowScrollTo);
    render(<App />);
    const main = screen.getByRole('main');
    main.scrollTo = mainScrollTo;

    goTo('#/metrics');

    expect(mainScrollTo).toHaveBeenCalledWith(0, 0);
    expect(windowScrollTo).not.toHaveBeenCalled();
  });
});

describe('App with chat disabled', () => {
  it.each([
    '',
    '#/agent',
  ])('renders the unavailable message instead of the chat at %j', (hash) => {
    // Test: The Data Agent route while chat is disabled.
    // Situation: #runtime-config disables chat with a custom message, and the
    //   route is the root or `#/agent`.
    // Expectation: The message renders, the app shell behind it is `inert`,
    //   and neither the landing prompt nor a suggestion chip mounts.
    writeChatDisabledSlot();
    window.location.hash = hash;
    render(<App />);
    expect(
      within(
        screen.getByRole('region', { name: DEFAULT_UNAVAILABLE_TITLE }),
      ).getByText(UNAVAILABLE_MESSAGE),
    ).toBeTruthy();
    expect(screen.getByRole('main').parentElement?.hasAttribute('inert')).toBe(
      true,
    );
    expect(screen.queryByRole('textbox', { name: LANDING_PROMPT })).toBeNull();
    expect(
      screen.queryByText(DEFAULT_INSTANCE_CONFIG.suggestions[0]),
    ).toBeNull();
  });

  it('opens Key Metrics by URL and returns to the unavailable view', () => {
    // Test: Moving between routes while chat is disabled.
    // Situation: #runtime-config disables chat; the hash changes to Key
    //   Metrics and then back to the Data Agent.
    // Expectation: Key Metrics renders its heading with the app shell
    //   interactive, and the Data Agent route renders the unavailable message
    //   again, with the shell `inert` and <main> scrolled to its top.
    writeChatDisabledSlot();
    render(<App />);
    const mainScrollTo = vi.fn();
    screen.getByRole('main').scrollTo = mainScrollTo;

    goTo('#/metrics');
    expect(screen.getByRole('heading', { name: 'Key Metrics' })).toBeTruthy();
    expect(
      screen.queryByRole('region', { name: DEFAULT_UNAVAILABLE_TITLE }),
    ).toBeNull();
    expect(screen.getByRole('main').parentElement?.hasAttribute('inert')).toBe(
      false,
    );

    mainScrollTo.mockClear();
    goTo('#/agent');
    expect(
      within(
        screen.getByRole('region', { name: DEFAULT_UNAVAILABLE_TITLE }),
      ).getByText(UNAVAILABLE_MESSAGE),
    ).toBeTruthy();
    expect(screen.getByRole('main').parentElement?.hasAttribute('inert')).toBe(
      true,
    );
    expect(mainScrollTo).toHaveBeenCalledWith(0, 0);
  });
});

describe('App reCAPTCHA session bootstrap', () => {
  const writeRuntimeConfigSlot = (payload: Record<string, unknown>): void => {
    document.getElementById('runtime-config')?.remove();
    const slot = document.createElement('script');
    slot.id = 'runtime-config';
    slot.type = 'application/json';
    slot.textContent = JSON.stringify(payload);
    document.head.appendChild(slot);
    resetRuntimeConfigForTests();
  };

  it('does not load the reCAPTCHA script when recaptchaSessionSiteKey is empty', () => {
    // Test: Mount behavior without a configured reCAPTCHA session site key.
    // Situation: `#runtime-config` sets only a checkbox key.
    // Expectation: `ensureRecaptchaScript` is never invoked on mount.
    const spy = vi.spyOn(recaptchaLoader, 'ensureRecaptchaScript');
    writeRuntimeConfigSlot({
      enable_chat: true,
      recaptcha_checkbox_site_key: '6Lc_checkbox_only',
    });

    render(<App />);

    expect(spy).not.toHaveBeenCalled();
  });

  it('does not load the reCAPTCHA script when chat is disabled', () => {
    // Test: Mount behavior while the chat off-switch is active.
    // Situation: `#runtime-config` sets `enable_chat: false` alongside a
    //   configured `recaptcha_session_site_key`.
    // Expectation: `ensureRecaptchaScript` is never invoked while chat is
    //   disabled.
    const spy = vi.spyOn(recaptchaLoader, 'ensureRecaptchaScript');
    writeRuntimeConfigSlot({
      enable_chat: false,
      recaptcha_session_site_key: '6Lc_disabled_chat',
    });

    render(<App />);

    expect(spy).not.toHaveBeenCalled();
  });

  it('skips reCAPTCHA bootstrap on #/metrics and loads once navigating to the Data Agent view', () => {
    // Test: Route-gated reCAPTCHA bootstrap on Key Metrics vs Data Agent.
    // Situation: `#runtime-config` sets `recaptcha_session_site_key` with chat
    //   enabled, and the user lands directly on `#/metrics` before navigating
    //   to `#/agent`.
    // Expectation: `ensureRecaptchaScript` is not called on `#/metrics` and is
    //   invoked once with no arguments after switching to `#/agent`.
    const spy = vi
      .spyOn(recaptchaLoader, 'ensureRecaptchaScript')
      .mockResolvedValue({
        ready: vi.fn(),
        render: vi.fn(() => 0),
        reset: vi.fn(),
      });
    writeRuntimeConfigSlot({
      enable_chat: true,
      recaptcha_session_site_key: '6Lc_metrics_gate',
    });
    window.location.hash = '#/metrics';

    render(<App />);
    expect(spy).not.toHaveBeenCalled();

    goTo('#/agent');
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith();
  });

  it('loads the reCAPTCHA session script on the Data Agent view and swallows load errors cleanly', async () => {
    // Test: Data Agent reCAPTCHA session bootstrap and error suppression.
    // Situation: `#runtime-config` sets `recaptcha_session_site_key`, and
    //   `ensureRecaptchaScript` rejects because a browser extension blocked it.
    // Expectation: `ensureRecaptchaScript` is called with no arguments
    //   (reading the configured session key from runtime config) and no
    //   unhandled promise rejection escapes.
    const spy = vi
      .spyOn(recaptchaLoader, 'ensureRecaptchaScript')
      .mockRejectedValue(new Error('Blocked by extension'));
    const unhandled = vi.fn();
    process.on('unhandledRejection', unhandled);
    writeRuntimeConfigSlot({
      enable_chat: true,
      recaptcha_session_site_key: '6Lc_session_boot',
    });

    try {
      render(<App />);
      expect(spy).toHaveBeenCalledTimes(1);
      expect(spy).toHaveBeenCalledWith();
      await act(async () => {
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(unhandled).not.toHaveBeenCalled();
    } finally {
      process.off('unhandledRejection', unhandled);
    }
  });

  it('opens RecaptchaModal on HTTP 403 and streams the answer automatically once verified', async () => {
    // Test: End-to-end 403 challenge and auto-retry through App and RecaptchaModal.
    // Situation: The chat POST returns HTTP 403 while `recaptcha_checkbox_site_key`
    //   is configured; the rendered checkbox widget calls its completion callback.
    // Expectation: RecaptchaModal opens at the root layout, closes automatically
    //   after verification, retries the POST with `X-Recaptcha-Token`, and
    //   renders the streamed answer.
    let capturedParams: GrecaptchaRenderParameters | null = null;
    const mockEnterprise: GrecaptchaEnterprise = {
      ready: vi.fn((callback: () => void) => callback()),
      render: vi.fn(
        (_container: HTMLElement, params: GrecaptchaRenderParameters) => {
          capturedParams = params;
          return 1;
        },
      ),
      reset: vi.fn(),
    };
    vi.spyOn(recaptchaLoader, 'ensureRecaptchaScript').mockResolvedValue(
      mockEnterprise,
    );

    const encoder = new TextEncoder();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: false,
        status: 403,
        statusText: 'Forbidden',
        body: null,
      })
      .mockImplementationOnce(async (_url: string, init: RequestInit) => {
        const body = JSON.parse(String(init.body)) as {
          idempotency_key: string;
        };
        return {
          ok: true,
          status: 200,
          statusText: 'OK',
          body: new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(
                encoder.encode(
                  `event: content\r\ndata: ${JSON.stringify({
                    block: { type: 'text', markdown: 'Verified answer.' },
                  })}\r\n\r\n` +
                    `event: terminal\r\ndata: ${JSON.stringify({
                      state: 'complete',
                      idempotency_key: body.idempotency_key,
                    })}\r\n\r\n`,
                ),
              );
              controller.close();
            },
          }),
        };
      });
    vi.stubGlobal('fetch', fetchMock);
    writeRuntimeConfigSlot({
      enable_chat: true,
      recaptcha_checkbox_site_key: '6Lc_checkbox_app',
    });

    render(<App />);
    fireEvent.change(screen.getByRole('textbox', { name: LANDING_PROMPT }), {
      target: { value: 'Population of France?' },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    });

    await waitFor(() => {
      expect(
        screen.getByRole('dialog', { name: RECAPTCHA_MODAL_TITLE }),
      ).toBeTruthy();
      expect(capturedParams).not.toBeNull();
    });
    const appShell = document.querySelector('main')?.parentElement;
    expect(appShell?.hasAttribute('inert')).toBe(true);
    expect(screen.getByText(REASONING_VERIFYING_LABEL)).toBeTruthy();
    expect(screen.queryByText(REASONING_DEFAULT_PHASE_LABEL)).toBeNull();

    await act(async () => {
      capturedParams?.callback?.('app-verified-token');
    });

    await waitFor(() => {
      expect(
        screen.queryByRole('dialog', { name: RECAPTCHA_MODAL_TITLE }),
      ).toBeNull();
      expect(screen.getByText('Verified answer.')).toBeTruthy();
    });
    expect(appShell?.hasAttribute('inert')).toBe(false);
    const retryHeaders = fetchMock.mock.calls[1][1].headers as Record<
      string,
      string
    >;
    expect(retryHeaders['X-Recaptcha-Token']).toBe('app-verified-token');
  });

  it('restores focus to the prior control after inert clears even when inert blurs activeElement on open', async () => {
    // Test: Focus capture before `AppLayout` becomes `inert` and restoration after `inert` clears.
    // Situation: A control inside `AppLayout` holds focus when HTTP 403 arrives;
    //   setting `inert` on `AppLayout` synchronously blurs descendants (emulating
    //   real-browser focus fixup that jsdom does not implement).
    // Expectation: Dismissing the modal restores focus to the control only after
    //   `AppLayout` no longer has `inert`.
    const mockEnterprise: GrecaptchaEnterprise = {
      ready: vi.fn((callback: () => void) => callback()),
      render: vi.fn(() => 1),
      reset: vi.fn(),
    };
    vi.spyOn(recaptchaLoader, 'ensureRecaptchaScript').mockResolvedValue(
      mockEnterprise,
    );

    let resolveFetch!: (response: {
      ok: boolean;
      status: number;
      statusText: string;
      body: null;
    }) => void;
    const fetchMock = vi.fn(
      () =>
        new Promise<{
          ok: boolean;
          status: number;
          statusText: string;
          body: null;
        }>((resolve) => {
          resolveFetch = resolve;
        }),
    );
    vi.stubGlobal('fetch', fetchMock);
    writeRuntimeConfigSlot({
      enable_chat: true,
      recaptcha_checkbox_site_key: '6Lc_checkbox_focus',
    });

    render(<App />);
    const appShell = document.querySelector('main')?.parentElement;
    expect(appShell).toBeInstanceOf(HTMLElement);
    if (!(appShell instanceof HTMLElement)) {
      throw new Error('Expected AppLayout shell element');
    }

    // Emulate real browsers immediately blurring any focused descendant when
    // React commits `inert=""` onto `AppLayout` before effects execute.
    let inertBlurredPriorControl = false;
    const realSetAttribute = appShell.setAttribute.bind(appShell);
    vi.spyOn(appShell, 'setAttribute').mockImplementation((name, value) => {
      realSetAttribute(name, value);
      if (
        name === 'inert' &&
        document.activeElement instanceof HTMLElement &&
        appShell.contains(document.activeElement)
      ) {
        inertBlurredPriorControl = true;
        document.activeElement.blur();
      }
    });

    fireEvent.change(screen.getByRole('textbox', { name: LANDING_PROMPT }), {
      target: { value: 'Population of France?' },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    });

    const newChatButton = screen.getByRole('button', { name: 'New chat' });
    newChatButton.focus();
    expect(document.activeElement).toBe(newChatButton);

    let wasInertWhenRestored: boolean | null = null;
    const realFocus = newChatButton.focus.bind(newChatButton);
    vi.spyOn(newChatButton, 'focus').mockImplementation((options) => {
      wasInertWhenRestored = appShell.hasAttribute('inert');
      realFocus(options);
    });

    await act(async () => {
      resolveFetch({
        ok: false,
        status: 403,
        statusText: 'Forbidden',
        body: null,
      });
    });

    const dialog = await screen.findByRole('dialog');
    expect(inertBlurredPriorControl).toBe(true);
    expect(document.activeElement).toBe(dialog);

    fireEvent.keyDown(document, { key: 'Escape' });

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(document.activeElement).toBe(newChatButton);
    });
    expect(wasInertWhenRestored).toBe(false);
  });
});

/*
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

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { PromptInput } from '@/src/components/input_prompt';

afterEach(cleanup);

describe('PromptInput', () => {
  it('submits on Enter but not on Shift+Enter', () => {
    // Test: Keyboard submit.
    // Situation: The user presses Enter, then Shift+Enter, in the textarea.
    // Expectation: Only the bare Enter submits; Shift+Enter is a newline.
    const onSubmit = vi.fn();
    render(
      <PromptInput
        value="gdp"
        placeholder="Ask"
        onValueChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );
    const textbox = screen.getByRole('textbox');
    fireEvent.keyDown(textbox, { key: 'Enter', shiftKey: true });
    expect(onSubmit).not.toHaveBeenCalled();
    fireEvent.keyDown(textbox, { key: 'Enter' });
    expect(onSubmit).toHaveBeenCalledOnce();
  });

  it('does not submit on Enter while an IME composition is open', () => {
    // Test: IME composition.
    // Situation: The user presses Enter to commit a Japanese/Chinese candidate.
    // Expectation: The Enter commits the composition; nothing is submitted.
    const onSubmit = vi.fn();
    render(
      <PromptInput
        value="gdp"
        placeholder="Ask"
        onValueChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );
    fireEvent.keyDown(screen.getByRole('textbox'), {
      key: 'Enter',
      isComposing: true,
    });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('submits from the button only when there is text', () => {
    // Test: Button submit.
    // Situation: The box holds only whitespace, then real text.
    // Expectation: The button is disabled for whitespace; with text, clicking
    // it submits through the form.
    const onSubmit = vi.fn();
    const props = { placeholder: 'Ask', onValueChange: vi.fn(), onSubmit };
    const view = render(<PromptInput value="   " {...props} />);
    expect(screen.getByRole('button', { name: 'Submit' })).toHaveProperty(
      'disabled',
      true,
    );
    view.rerender(<PromptInput value="gdp" {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    expect(onSubmit).toHaveBeenCalledOnce();
  });

  it('does not submit on Enter when there is no text', () => {
    // Test: Keyboard submit with no text.
    // Situation: The box holds only whitespace and the user presses Enter.
    // Expectation: Nothing is submitted.
    const onSubmit = vi.fn();
    render(
      <PromptInput
        value="   "
        placeholder="Ask"
        onValueChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );
    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('turns the button into a stop control while streaming', () => {
    // Test: Streaming state.
    // Situation: A response is streaming and the user presses the button.
    // Expectation: The textarea locks and shows "Thinking..." but keeps its
    // name; the button is named Stop and stops rather than submits.
    const onSubmit = vi.fn();
    const onStop = vi.fn();
    render(
      <PromptInput
        value=""
        placeholder="Ask"
        onValueChange={vi.fn()}
        onSubmit={onSubmit}
        isStreaming
        onStop={onStop}
      />,
    );
    const textbox = screen.getByRole('textbox', { name: 'Ask' });
    expect(textbox).toHaveProperty('disabled', true);
    expect(textbox).toHaveProperty('placeholder', 'Thinking...');
    fireEvent.click(screen.getByRole('button', { name: 'Stop Response' }));
    expect(onStop).toHaveBeenCalledOnce();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('walks a raised dot across the placeholder while streaming', () => {
    // Test: Streaming placeholder animation.
    // Situation: A response streams for several 400ms ticks.
    // Expectation: A `⋅` steps across the last two dots, then the plain
    // ellipsis returns and the cycle repeats; a stream stopped mid-cycle
    // leaves the next one starting from the plain ellipsis.
    vi.useFakeTimers();
    try {
      const prompt = (isStreaming: boolean) => (
        <PromptInput
          value=""
          placeholder="Ask"
          onValueChange={vi.fn()}
          onSubmit={vi.fn()}
          isStreaming={isStreaming}
        />
      );
      const { rerender } = render(prompt(true));
      const textbox = screen.getByRole('textbox', { name: 'Ask' });
      const frames = [];
      for (let step = 0; step < 4; step++) {
        frames.push(textbox.getAttribute('placeholder'));
        act(() => vi.advanceTimersByTime(400));
      }
      expect(frames).toEqual([
        'Thinking...',
        'Thinking.⋅.',
        'Thinking..⋅',
        'Thinking...',
      ]);
      act(() => vi.advanceTimersByTime(400));
      rerender(prompt(false));
      rerender(prompt(true));
      expect(textbox.getAttribute('placeholder')).toBe('Thinking...');
    } finally {
      vi.useRealTimers();
    }
  });

  it('holds the placeholder on the first frame under reduced motion', () => {
    // Test: Reduced-motion streaming placeholder.
    // Situation: The user prefers reduced motion and a response streams for
    // several 400ms ticks.
    // Expectation: The placeholder stays at the plain "Thinking...".
    vi.useFakeTimers();
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query.includes('prefers-reduced-motion'),
    }));
    try {
      render(
        <PromptInput
          value=""
          placeholder="Ask"
          onValueChange={vi.fn()}
          onSubmit={vi.fn()}
          isStreaming
        />,
      );
      const textbox = screen.getByRole('textbox', { name: 'Ask' });
      for (let step = 0; step < 4; step++) {
        expect(textbox.getAttribute('placeholder')).toBe('Thinking...');
        act(() => vi.advanceTimersByTime(400));
      }
    } finally {
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it('takes focus on mount and again when a stream ends', () => {
    // Test: Prompt focus.
    // Situation: The box mounts, a stream starts (disabling it, which drops
    // focus to <body>), then the stream ends.
    // Expectation: The textarea holds focus on mount and regains it after,
    // without scrolling, so the pinned question stays in place.
    const props = {
      value: '',
      placeholder: 'Ask',
      onValueChange: vi.fn(),
      onSubmit: vi.fn(),
    };
    const view = render(<PromptInput {...props} />);
    const textbox = screen.getByRole('textbox');
    expect(document.activeElement).toBe(textbox);
    // Browsers blur a field as it is disabled; happy-dom does not, so blur first.
    textbox.blur();
    view.rerender(<PromptInput {...props} isStreaming />);
    expect(document.activeElement).not.toBe(textbox);
    const focus = vi.spyOn(textbox, 'focus');
    view.rerender(<PromptInput {...props} />);
    expect(document.activeElement).toBe(textbox);
    expect(focus).toHaveBeenCalledWith({ preventScroll: true });
  });

  it('leaves focus alone when the user has moved elsewhere', () => {
    // Test: No focus stealing.
    // Situation: During a stream the user focuses a control outside the box.
    // Expectation: The stream ending does not pull focus back to the box.
    const props = {
      value: '',
      placeholder: 'Ask',
      onValueChange: vi.fn(),
      onSubmit: vi.fn(),
    };
    const view = render(
      <>
        <button type="button">Elsewhere</button>
        <PromptInput {...props} isStreaming />
      </>,
    );
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' });
    elsewhere.focus();
    view.rerender(
      <>
        <button type="button">Elsewhere</button>
        <PromptInput {...props} />
      </>,
    );
    expect(document.activeElement).toBe(elsewhere);
  });

  it('does not take focus on touch-first devices', () => {
    // Test: Touch skip.
    // Situation: The box mounts on a coarse-pointer device.
    // Expectation: No focus, so the on-screen keyboard does not open unasked.
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query.includes('pointer: coarse'),
    }));
    try {
      render(
        <PromptInput
          value=""
          placeholder="Ask"
          onValueChange={vi.fn()}
          onSubmit={vi.fn()}
        />,
      );
      expect(document.activeElement).not.toBe(screen.getByRole('textbox'));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('takes focus back from the stop button when a stream ends', () => {
    // Test: Stop control.
    // Situation: The user presses Stop, so focus sits on the button, which
    // turns into a disabled Submit once the stream ends.
    // Expectation: The textarea takes focus rather than the dead button.
    const props = {
      value: '',
      placeholder: 'Ask',
      onValueChange: vi.fn(),
      onSubmit: vi.fn(),
    };
    const view = render(<PromptInput {...props} isStreaming />);
    screen.getByRole('button', { name: 'Stop Response' }).focus();
    view.rerender(<PromptInput {...props} />);
    expect(document.activeElement).toBe(screen.getByRole('textbox'));
  });

  it('keeps a text selection when a stream ends', () => {
    // Test: Selection kept.
    // Situation: During a stream the user selects text outside the box.
    // Expectation: The box does not take focus, which would clear it.
    const props = {
      value: '',
      placeholder: 'Ask',
      onValueChange: vi.fn(),
      onSubmit: vi.fn(),
    };
    const view = render(
      <>
        <p>Answer text</p>
        <PromptInput {...props} isStreaming />
      </>,
    );
    window.getSelection()?.selectAllChildren(screen.getByText('Answer text'));
    try {
      view.rerender(
        <>
          <p>Answer text</p>
          <PromptInput {...props} />
        </>,
      );
      expect(document.activeElement).not.toBe(screen.getByRole('textbox'));
    } finally {
      window.getSelection()?.removeAllRanges();
    }
  });
});

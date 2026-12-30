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
 * @fileoverview Tests for AnswerFeedback vote selection.
 */

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AnswerFeedback } from '@/src/components/feedback_answer';

afterEach(cleanup);

const submitOk = (): Promise<void> => Promise.resolve();

const isPressed = (name: string): string | null =>
  screen.getByRole('button', { name }).getAttribute('aria-pressed');

describe('AnswerFeedback', () => {
  it('starts with neither vote selected', () => {
    // Test: Initial state.
    // Situation: The feedback row renders for a new answer.
    // Expectation: Both vote buttons are unpressed.
    render(<AnswerFeedback onSubmit={submitOk} />);
    expect(isPressed('Useful')).toBe('false');
    expect(isPressed('Not useful')).toBe('false');
  });

  it('keeps only the latest vote selected', async () => {
    // Test: Switching votes.
    // Situation: The reader votes up, then votes down.
    // Expectation: Only the down vote is pressed.
    render(<AnswerFeedback onSubmit={submitOk} />);
    fireEvent.click(screen.getByRole('button', { name: 'Useful' }));
    await screen.findByRole('status');
    fireEvent.click(screen.getByRole('button', { name: 'Not useful' }));
    await waitFor(() => expect(isPressed('Not useful')).toBe('true'));
    expect(isPressed('Useful')).toBe('false');
  });

  it('submits a cleared vote when the selected one is clicked again', async () => {
    // Test: Toggling a vote off.
    // Situation: The reader clicks the up vote twice.
    // Expectation: The up vote is unpressed, null is submitted after 'up', and
    // a removal toast appears.
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    render(<AnswerFeedback onSubmit={onSubmit} />);
    const upVote = screen.getByRole('button', { name: 'Useful' });
    fireEvent.click(upVote);
    await waitFor(() =>
      expect(upVote.getAttribute('aria-disabled')).toBe('false'),
    );
    fireEvent.click(upVote);
    expect(
      await screen.findByText('Feedback removed', { exact: false }),
    ).toBeTruthy();
    expect(isPressed('Useful')).toBe('false');
    expect(onSubmit.mock.calls).toEqual([['up'], [null]]);
  });

  it('restores the vote when clearing it fails', async () => {
    // Test: Failed clear.
    // Situation: The up vote is stored, then the endpoint rejects its clear.
    // Expectation: An error toast appears and the up vote is selected again.
    const onSubmit = vi
      .fn()
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error('offline'));
    render(<AnswerFeedback onSubmit={onSubmit} />);
    const upVote = screen.getByRole('button', { name: 'Useful' });
    fireEvent.click(upVote);
    await waitFor(() =>
      expect(upVote.getAttribute('aria-disabled')).toBe('false'),
    );
    fireEvent.click(upVote);
    expect(
      await screen.findByText('Feedback could not be sent', { exact: false }),
    ).toBeTruthy();
    expect(isPressed('Useful')).toBe('true');
  });

  it('submits the vote and confirms it in a toast', async () => {
    // Test: Successful submission.
    // Situation: The reader votes down and the endpoint accepts it.
    // Expectation: The down vote is submitted and a thank-you toast appears.
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    render(<AnswerFeedback onSubmit={onSubmit} />);
    fireEvent.click(screen.getByRole('button', { name: 'Not useful' }));
    expect(await screen.findByRole('status')).toHaveProperty(
      'textContent',
      expect.stringContaining('Thanks for your feedback'),
    );
    expect(onSubmit).toHaveBeenCalledWith('down');
    expect(isPressed('Not useful')).toBe('true');
  });

  it('reverts the vote and reports a failed submission', async () => {
    // Test: Failed submission.
    // Situation: The reader votes up and the endpoint rejects it.
    // Expectation: An error toast appears and no vote stays selected.
    const onSubmit = vi.fn().mockRejectedValue(new Error('offline'));
    render(<AnswerFeedback onSubmit={onSubmit} />);
    fireEvent.click(screen.getByRole('button', { name: 'Useful' }));
    expect(await screen.findByRole('status')).toHaveProperty(
      'textContent',
      expect.stringContaining('Feedback could not be sent'),
    );
    expect(isPressed('Useful')).toBe('false');
  });

  it('ignores clicks while a submission is pending', () => {
    // Test: Double submission.
    // Situation: The endpoint has not answered the first vote when the reader
    //   clicks the other vote.
    // Expectation: Only the first vote is submitted, and the clicked button
    //   keeps keyboard focus.
    const onSubmit = vi.fn(() => new Promise<void>(() => undefined));
    render(<AnswerFeedback onSubmit={onSubmit} />);
    const upVote = screen.getByRole('button', { name: 'Useful' });
    upVote.focus();
    fireEvent.click(upVote);
    fireEvent.click(screen.getByRole('button', { name: 'Not useful' }));
    expect(onSubmit.mock.calls).toEqual([['up']]);
    expect(document.activeElement).toBe(upVote);
  });
});

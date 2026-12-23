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
 * @fileoverview Tests for Modal.
 */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Modal } from '@/src/components/modal';

/** Returns the rendered `<dialog>`, open or not. */
const getDialog = (): HTMLDialogElement =>
  screen.getByRole('dialog', { hidden: true }) as HTMLDialogElement;

afterEach(cleanup);

describe('Modal', () => {
  it('opens and closes with the open prop', () => {
    // Test: Controlled open state.
    // Situation: The modal renders closed, then open, then closed again.
    // Expectation: The native dialog's `open` follows the prop, the dialog
    //   is named by its labelling element, and opening focuses the scroll
    //   area that wraps the content rather than its first control.
    const renderModal = (open: boolean) => (
      <Modal open={open} onClose={vi.fn()} aria-labelledby="title">
        <h2 id="title">Title</h2>
        <button type="button">Action</button>
      </Modal>
    );
    const { rerender } = render(renderModal(false));
    expect(getDialog().open).toBe(false);

    rerender(renderModal(true));
    expect(getDialog().open).toBe(true);
    expect(screen.getByRole('dialog', { name: 'Title' })).toBe(getDialog());
    const content = getDialog().firstElementChild;
    expect(content?.classList.contains('overflow-y-auto')).toBe(true);
    expect(document.activeElement).toBe(content);

    rerender(renderModal(false));
    expect(getDialog().open).toBe(false);
  });

  it('reports a native close to onClose', () => {
    // Test: Dismissible modal.
    // Situation: The open dialog closes (as on Escape or a backdrop click).
    // Expectation: Light dismiss is enabled, and onClose is called once.
    const onClose = vi.fn();
    render(
      <Modal open onClose={onClose} aria-labelledby="title">
        <h2 id="title">Title</h2>
      </Modal>,
    );
    const dialog = getDialog();
    expect(dialog.getAttribute('closedby')).toBe('any');

    dialog.close();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('does not report a close from the open prop to onClose', () => {
    // Test: Parent-initiated close.
    // Situation: The open dialog is closed by setting `open` to false.
    // Expectation: The dialog closes, and onClose is not called.
    const onClose = vi.fn();
    const renderModal = (open: boolean) => (
      <Modal open={open} onClose={onClose} aria-labelledby="title">
        <h2 id="title">Title</h2>
      </Modal>
    );
    const { rerender } = render(renderModal(true));

    rerender(renderModal(false));
    expect(getDialog().open).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
  });

  it('ignores a stale close event while the dialog is open', () => {
    // Test: Close event queued before the modal reopened.
    // Situation: `open` goes false and back to true, and the `close` event
    //   from the first close fires after the dialog has reopened.
    // Expectation: onClose is not called, and the dialog stays open.
    const onClose = vi.fn();
    render(
      <Modal open onClose={onClose} aria-labelledby="title">
        <h2 id="title">Title</h2>
      </Modal>,
    );
    const dialog = getDialog();

    dialog.dispatchEvent(new Event('close'));
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog.open).toBe(true);
  });

  it('sets the native closedby from closedBy', () => {
    // Test: Modal that Escape closes but a backdrop click does not.
    // Situation: The modal is open with `closedBy="closerequest"`.
    // Expectation: The native `closedby` is `closerequest`, so the browser
    //   closes it on Escape only.
    render(
      <Modal
        open
        closedBy="closerequest"
        onClose={vi.fn()}
        aria-labelledby="title"
      >
        <h2 id="title">Title</h2>
      </Modal>,
    );
    expect(getDialog().getAttribute('closedby')).toBe('closerequest');
  });

  it('uses the widest width unless one is given', () => {
    // Test: Card width.
    // Situation: One modal uses the default width, another sets `md`.
    // Expectation: The default `lg` is `max-w-198`; `md` replaces it with
    //   `max-w-160`.
    const { rerender } = render(
      <Modal open onClose={vi.fn()} aria-labelledby="title">
        <h2 id="title">Title</h2>
      </Modal>,
    );
    expect(getDialog().classList.contains('max-w-198')).toBe(true);

    rerender(
      <Modal open onClose={vi.fn()} aria-labelledby="title" width="md">
        <h2 id="title">Title</h2>
      </Modal>,
    );
    expect(getDialog().classList.contains('max-w-160')).toBe(true);
    expect(getDialog().classList.contains('max-w-198')).toBe(false);
  });

  it('portals the dialog to document.body', () => {
    // Test: Portal target.
    // Situation: The modal renders inside a container.
    // Expectation: The `<dialog>` is a child of `document.body`, outside the
    //   render container.
    const { container } = render(
      <Modal open onClose={vi.fn()} aria-labelledby="title">
        <h2 id="title">Title</h2>
      </Modal>,
    );
    const dialog = getDialog();
    expect(dialog.parentElement).toBe(document.body);
    expect(container.contains(dialog)).toBe(false);
  });

  it('adds a custom className to the base classes', () => {
    // Test: Caller classes.
    // Situation: The modal is given a custom `className`.
    // Expectation: The dialog keeps its base surface and card classes and
    //   also carries the custom one.
    render(
      <Modal
        open
        onClose={vi.fn()}
        aria-labelledby="title"
        className="custom-class"
      >
        <h2 id="title">Title</h2>
      </Modal>,
    );
    const { classList } = getDialog();
    expect(classList.contains('custom-class')).toBe(true);
    expect(classList.contains('dialog-surface')).toBe(true);
    expect(classList.contains('text-on-surface')).toBe(true);
    expect(classList.contains('rounded-dialog')).toBe(true);
  });
});

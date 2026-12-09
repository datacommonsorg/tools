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
 * @fileoverview Tests for ExportPdfButton's busy state, click handling, and
 * per-size touch targets.
 */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ExportPdfButton } from '@/src/components/button_export_pdf';

describe('ExportPdfButton', () => {
  afterEach(cleanup);

  it('calls onExport when clicked', () => {
    // Test: Click handling.
    // Situation: The idle button is clicked.
    // Expectation: onExport runs once.
    const onExport = vi.fn();
    render(<ExportPdfButton onExport={onExport} />);

    fireEvent.click(screen.getByRole('button', { name: 'Export PDF' }));
    expect(onExport).toHaveBeenCalledOnce();
  });

  it.each([
    'sm',
    'md',
  ] as const)('shows "Preparing…" and disables itself while busy at size %s', (size) => {
    // Test: Busy state in both placements.
    // Situation: An export is in progress.
    // Expectation: The label reads "Preparing…" and the button is disabled,
    //   so a second export cannot start.
    render(<ExportPdfButton onExport={vi.fn()} busy size={size} />);

    const button = screen.getByRole('button', {
      name: 'Preparing…',
    }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });

  it.each([
    ['sm', 'py-1.5', 'after:-inset-y-1.5', '16'],
    ['md', 'py-2.5', 'after:-inset-y-0.5', '20'],
  ] as const)('pads the %s pill out to a 44px touch target', (size, padding, overlay, iconPx) => {
    // Test: Per-size touch target and icon.
    // Situation: The pill renders at each size; its 20px label line plus
    //   vertical padding is 32px (sm) or 40px (md).
    // Expectation: The pseudo-element adds 12px (sm) or 4px (md) to reach
    //   44px, and the icon matches the size.
    render(<ExportPdfButton onExport={vi.fn()} size={size} />);

    const button = screen.getByRole('button', { name: 'Export PDF' });
    expect([...button.classList]).toEqual(
      expect.arrayContaining(['relative', 'after:absolute', padding, overlay]),
    );
    expect(button.querySelector('svg')?.getAttribute('width')).toBe(iconPx);
  });
});

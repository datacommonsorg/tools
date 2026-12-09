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
 * @fileoverview Tests for ButtonIcon's accessible name, prop forwarding, and
 * touch-target sizes.
 */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { createRef } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ButtonIcon } from '@/src/components/button_icon';

describe('ButtonIcon', () => {
  afterEach(cleanup);

  it('names the button from its label and defaults to type="button"', () => {
    // Test: Accessible name and button type.
    // Situation: An icon-only button renders with a label and an aria-hidden
    //   icon.
    // Expectation: The label is the accessible name, and the button does not
    //   submit an enclosing form.
    render(
      <ButtonIcon label="Close menu">
        <svg aria-hidden="true" />
      </ButtonIcon>,
    );

    const button = screen.getByRole('button', { name: 'Close menu' });
    expect(button.getAttribute('type')).toBe('button');
  });

  it('forwards ref, handlers, and extra attributes to the <button>', () => {
    // Test: Prop forwarding that Tooltip depends on.
    // Situation: The button receives a ref, a pointer handler, aria-expanded,
    //   and a caller class, as Tooltip's cloneElement and call sites pass.
    // Expectation: All of them land on the native <button>.
    const ref = createRef<HTMLButtonElement>();
    const onPointerEnter = vi.fn();
    render(
      <ButtonIcon
        ref={ref}
        label="Open menu"
        aria-expanded={false}
        onPointerEnter={onPointerEnter}
        className="text-error"
      >
        <svg aria-hidden="true" />
      </ButtonIcon>,
    );

    const button = screen.getByRole('button', { name: 'Open menu' });
    fireEvent.pointerEnter(button);
    expect(ref.current).toBe(button);
    expect(onPointerEnter).toHaveBeenCalledOnce();
    expect(button.getAttribute('aria-expanded')).toBe('false');
    expect(button.classList.contains('text-error')).toBe(true);
  });

  it.each([
    ['sm', ['w-8', 'h-8', 'after:absolute', 'after:-inset-1.5']],
    ['md', ['w-11', 'h-11']],
    ['lg', ['w-12', 'h-12']],
  ] as const)('meets the 44px touch target at size %s', (size, classes) => {
    // Test: Touch target per size.
    // Situation: The button renders at each size.
    // Expectation: md and lg measure at least 44px; sm pads its 32px circle
    //   out to 44px with a 6px pseudo-element on every side.
    render(
      <ButtonIcon label="Action" size={size}>
        <svg aria-hidden="true" />
      </ButtonIcon>,
    );

    expect([...screen.getByRole('button').classList]).toEqual(
      expect.arrayContaining([...classes]),
    );
  });
});

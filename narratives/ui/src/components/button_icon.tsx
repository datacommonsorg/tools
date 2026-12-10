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
 * @fileoverview Renders a circular icon-only button with an accessible name
 * and a 44px touch target.
 */

import type { ComponentProps, ReactNode } from 'react';

interface ButtonIconProps
  extends Omit<ComponentProps<'button'>, 'aria-label' | 'children' | 'type'> {
  /** Accessible name; the icon carries no text of its own. */
  label: string;
  /** Visual circle size. `sm` pads its hit area out to 44px. */
  size?: 'sm' | 'md' | 'lg';
  /** The icon. Must be `aria-hidden`, which the shared icons already are. */
  children: ReactNode;
}

const SIZE_CLASSES = {
  sm: 'w-8 h-8 after:absolute after:-inset-1.5',
  md: 'w-11 h-11',
  lg: 'w-12 h-12',
} as const;

/**
 * Icon-only circular button. Spreads the remaining props onto the `<button>`,
 * so it can sit inside a `Tooltip` like a host element.
 */
export function ButtonIcon({
  label,
  size = 'md',
  children,
  className = '',
  ...props
}: ButtonIconProps) {
  return (
    <button
      type="button"
      aria-label={label}
      className={`relative shrink-0 flex items-center justify-center rounded-full enabled:hover:bg-button-hover motion-safe:transition-colors ${SIZE_CLASSES[size]} ${className}`}
      {...props}
    >
      {children}
    </button>
  );
}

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
 * @fileoverview Class strings for button styles shared by call sites too few
 * to warrant a component.
 */

/** Filled primary pill, as on dialog dismiss and retry actions. */
export const BUTTON_FILLED_CLASSES =
  'h-14 px-6 rounded-full text-body-large-emphasized bg-theme-primary text-on-theme-primary hover:opacity-90 motion-safe:transition-opacity';

/**
 * Compact text button for dense lists of inline actions: a 28px minimum height
 * in place of the default 44px touch target.
 */
export const BUTTON_COMPACT_CLASSES = 'min-h-7 py-1';

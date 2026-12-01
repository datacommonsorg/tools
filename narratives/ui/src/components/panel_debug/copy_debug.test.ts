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
 * @fileoverview Unit tests for the token metrics that the debug panel derives
 * for display: uncached prompt tokens and the cache hit rate.
 */

import { describe, expect, it } from 'vitest';
import {
  computeUncachedPromptTokens,
  DEBUG_PANEL_COPY,
  formatCacheHitRate,
} from '@/src/components/panel_debug/copy_debug';

describe('computeUncachedPromptTokens', () => {
  it('subtracts the cached tokens from the prompt tokens', () => {
    // Test: Uncached prompt tokens of a partly cached prompt.
    // Situation: 250 of 1,000 prompt tokens were read from the cache.
    // Expectation: 750 prompt tokens were not cached.
    expect(computeUncachedPromptTokens(1000, 250)).toBe(750);
  });

  it('returns the full prompt token count when the cached count is 0', () => {
    // Test: Uncached prompt tokens without a cache hit.
    // Situation: The prompt has 1,000 tokens and 0 cached tokens.
    // Expectation: All 1,000 prompt tokens were not cached.
    expect(computeUncachedPromptTokens(1000, 0)).toBe(1000);
  });

  it('returns 0 when every prompt token was cached', () => {
    // Test: Uncached prompt tokens of a fully cached prompt.
    // Situation: All 1,000 prompt tokens were read from the cache.
    // Expectation: 0 prompt tokens were not cached.
    expect(computeUncachedPromptTokens(1000, 1000)).toBe(0);
  });

  it('returns 0 when the cached tokens exceed the prompt tokens', () => {
    // Test: Lower bound of the uncached prompt tokens.
    // Situation: A malformed report holds more cached tokens than prompt
    //   tokens.
    // Expectation: The result is 0, not a negative count.
    expect(computeUncachedPromptTokens(1000, 1500)).toBe(0);
  });

  it('returns 0 when the prompt tokens are not a positive finite number', () => {
    // Test: Prompt token validation.
    // Situation: The prompt token count is 0, negative, NaN, or infinite.
    // Expectation: The result is 0 in each case.
    expect(computeUncachedPromptTokens(0, 0)).toBe(0);
    expect(computeUncachedPromptTokens(-10, 5)).toBe(0);
    expect(computeUncachedPromptTokens(Number.NaN, 5)).toBe(0);
    expect(computeUncachedPromptTokens(Number.POSITIVE_INFINITY, 5)).toBe(0);
  });

  it('counts cached tokens that are negative or not finite as 0', () => {
    // Test: Cached token validation.
    // Situation: The cached token count is negative, NaN, or infinite.
    // Expectation: The result is the full prompt token count in each case.
    expect(computeUncachedPromptTokens(1000, -250)).toBe(1000);
    expect(computeUncachedPromptTokens(1000, Number.NaN)).toBe(1000);
    expect(computeUncachedPromptTokens(1000, Number.POSITIVE_INFINITY)).toBe(
      1000,
    );
  });
});

describe('formatCacheHitRate', () => {
  it('formats the cached share of the prompt tokens as a percentage', () => {
    // Test: Cache hit rate of a partly cached prompt.
    // Situation: 500 of 1,000 prompt tokens were read from the cache.
    // Expectation: The rate is 50%.
    expect(formatCacheHitRate(1000, 500)).toBe('50%');
  });

  it('formats a prompt without cached tokens as 0%', () => {
    // Test: Cache hit rate without a cache hit.
    // Situation: The prompt has 1,000 tokens and 0 cached tokens.
    // Expectation: The rate is 0%.
    expect(formatCacheHitRate(1000, 0)).toBe('0%');
  });

  it('formats a fully cached prompt as 100%', () => {
    // Test: Cache hit rate of a fully cached prompt.
    // Situation: All 1,000 prompt tokens were read from the cache.
    // Expectation: The rate is 100%.
    expect(formatCacheHitRate(1000, 1000)).toBe('100%');
  });

  it('rounds a fractional rate to at most one decimal place', () => {
    // Test: Rounding of the cache hit rate.
    // Situation: The cached share is 72.4% exactly, then one third, which
    //   rounds down, two thirds, which rounds up, and 50.05%, which is halfway
    //   between two tenths.
    // Expectation: The rates are 72.4%, 33.3%, 66.7%, and 50.1%.
    expect(formatCacheHitRate(1000, 724)).toBe('72.4%');
    expect(formatCacheHitRate(3, 1)).toBe('33.3%');
    expect(formatCacheHitRate(3, 2)).toBe('66.7%');
    expect(formatCacheHitRate(2000, 1001)).toBe('50.1%');
  });

  it('returns the not-applicable fallback when the prompt tokens are not a positive finite number', () => {
    // Test: Prompt token validation.
    // Situation: The prompt token count is 0, negative, NaN, or infinite.
    // Expectation: The rate is the not-applicable fallback in each case.
    const fallback = DEBUG_PANEL_COPY.notApplicableFallback;

    expect(fallback).toBe('N/A');
    expect(formatCacheHitRate(0, 0)).toBe(fallback);
    expect(formatCacheHitRate(-10, 5)).toBe(fallback);
    expect(formatCacheHitRate(Number.NaN, 5)).toBe(fallback);
    expect(formatCacheHitRate(Number.POSITIVE_INFINITY, 5)).toBe(fallback);
  });

  it('counts cached tokens that are negative or not finite as 0', () => {
    // Test: Cached token validation.
    // Situation: The cached token count is negative, NaN, or infinite.
    // Expectation: The rate is 0% in each case.
    expect(formatCacheHitRate(1000, -250)).toBe('0%');
    expect(formatCacheHitRate(1000, Number.NaN)).toBe('0%');
    expect(formatCacheHitRate(1000, Number.POSITIVE_INFINITY)).toBe('0%');
  });

  it('caps the rate at 100% when the cached tokens exceed the prompt tokens', () => {
    // Test: Upper bound of the cache hit rate.
    // Situation: A malformed report holds more cached tokens than prompt
    //   tokens.
    // Expectation: The rate is 100%.
    expect(formatCacheHitRate(1000, 1500)).toBe('100%');
  });
});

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

import { describe, expect, it } from 'vitest';
import {
  computeColumnNumericPrecision,
  formatNumericToken,
  isNeutralText,
  isNumericText,
  isYearText,
  splitFormattedNumbers,
} from '@/src/utils/format_number';

/** The display string, or the token itself when nothing was changed. */
function shown(raw: string): string {
  return formatNumericToken(raw)?.display ?? raw;
}

describe('formatNumericToken', () => {
  it('caps a long decimal at two places', () => {
    // Test: Rounding of a full-precision value.
    // Situation: The data plane returns life expectancy to eleven decimals.
    // Expectation: The display form keeps two.
    expect(shown('84.0412195122')).toBe('84.04');
    expect(shown('82.8426829268')).toBe('82.84');
    expect(shown('83.793902439')).toBe('83.79');
  });

  it('caps rather than pads', () => {
    // Test: A value already short enough.
    // Situation: The token carries two decimals, one decimal, or none.
    // Expectation: Nothing is rewritten -- padding 84.5 to 84.50 would claim a
    //   precision the answer never stated.
    expect(formatNumericToken('84.56')).toBeNull();
    expect(formatNumericToken('84.5')).toBeNull();
    expect(formatNumericToken('12')).toBeNull();
  });

  it('leaves years alone', () => {
    // Test: The number most likely to sit in a table of figures.
    // Situation: The token is a bare four-digit year.
    // Expectation: Nothing is rewritten -- both "2,023" and a compacted form
    //   would be wrong.
    expect(formatNumericToken('2023')).toBeNull();
    expect(formatNumericToken('1960')).toBeNull();
  });

  it('compacts millions and up', () => {
    // Test: Magnitudes a reader cannot count zeros on.
    // Situation: Tokens at 1e6, 1e9 and 1e12.
    // Expectation: The scaled value carries an M, B or T suffix.
    expect(shown('1234567')).toBe('1.23M');
    expect(shown('1000000')).toBe('1M');
    expect(shown('2500000000')).toBe('2.5B');
    expect(shown('3200000000000')).toBe('3.2T');
  });

  it('compacts a grouped number too', () => {
    // Test: Compaction of an already-grouped token.
    // Situation: The agent wrote the figure with thousands separators.
    // Expectation: The separators do not prevent the magnitude being read.
    expect(shown('1,234,567.89')).toBe('1.23M');
  });

  it('leaves six figures spelled out', () => {
    // Test: The compaction threshold.
    // Situation: The token is just under a million.
    // Expectation: Nothing is rewritten -- 999999 is still readable at a
    //   glance.
    expect(formatNumericToken('999999')).toBeNull();
  });

  it('handles negatives on both paths', () => {
    // Test: Sign preservation through rounding and compaction.
    // Situation: A negative long decimal and a negative magnitude.
    // Expectation: Both keep their sign.
    expect(shown('-84.0412195122')).toBe('-84.04');
    expect(shown('-1234567')).toBe('-1.23M');
  });

  it('does not round a real value away to zero', () => {
    // Test: Zero suppression.
    // Situation: A non-zero value smaller than the rounding step.
    // Expectation: The threshold form, not "0.00" -- which would read as
    //   exactly nothing, a different claim.
    expect(shown('0.004')).toBe('< 0.01');
    expect(shown('0.0000001')).toBe('< 0.01');
    expect(shown('-0.004')).toBe('> -0.01');
  });

  it('reads a value written with a negative exponent', () => {
    // Test: Zero suppression of a value in exponent notation.
    // Situation: Values below 0.0001 as JSON writes them, with and without
    //   decimals in the mantissa, positive and negative.
    // Expectation: The threshold form, with the token as written kept as
    //   the full value.
    expect(formatNumericToken('7.24600289573e-05')).toEqual({
      display: '< 0.01',
      full: '7.24600289573e-05',
    });
    expect(shown('5e-05')).toBe('< 0.01');
    expect(shown('-3.1e-07')).toBe('> -0.01');
    expect(shown('1e-10')).toBe('< 0.01');
    expect(shown('1e-100')).toBe('< 0.01');
  });

  it('keeps an exact zero exact', () => {
    // Test: A genuine zero.
    // Situation: The token is 0 or 0.00.
    // Expectation: Nothing is rewritten, so the threshold form never stands in
    //   for a real zero.
    expect(formatNumericToken('0')).toBeNull();
    expect(formatNumericToken('0.00')).toBeNull();
  });

  it('caps a long-form zero instead of calling it a threshold', () => {
    // Test: An exact zero written past the cap.
    // Situation: "0.0000" rounds to zero because it is zero, which used to
    //   land in the zero-suppression branch and render as "> -0.01".
    // Expectation: Capped like any other figure -- the one reading this
    //   branch exists to avoid is "zero" being shown as "not quite zero".
    expect(shown('0.0000')).toBe('0.00');
    expect(shown('-0.0000')).toBe('0.00');
  });

  it('keeps the grouping style the token was written in', () => {
    // Test: Thousands separators are preserved, not introduced.
    // Situation: The same value written with and without separators.
    // Expectation: Each keeps its own style.
    expect(shown('123,456.789')).toBe('123,456.79');
    expect(shown('123456.789')).toBe('123456.79');
  });

  it('carries the unrounded value, grouped for reading', () => {
    // Test: The value behind a shortened figure.
    // Situation: A long decimal and a compacted magnitude.
    // Expectation: `full` is the original, with separators added where they
    //   help.
    expect(formatNumericToken('84.0412195122')?.full).toBe('84.0412195122');
    expect(formatNumericToken('1234567.89')?.full).toBe('1,234,567.89');
  });

  it('rounds sub-1 values once from full precision', () => {
    // Test: Single-layer rounding of sub-1 figures previously affected by
    //   3-significant-digit pre-rounding.
    // Situation: Full-precision sub-1 figures whose third decimal digit rounds
    //   up to 5 under 3-significant-digit pre-rounding, plus a value whose
    //   third decimal digit is 5.
    // Expectation: Each figure rounds directly to two decimal places while
    //   retaining the unrounded original in `full`.
    expect(formatNumericToken('0.3847712972')).toEqual({
      display: '0.38',
      full: '0.3847712972',
    });
    expect(formatNumericToken('0.87489')).toEqual({
      display: '0.87',
      full: '0.87489',
    });
    expect(formatNumericToken('0.87454')).toEqual({
      display: '0.87',
      full: '0.87454',
    });
    expect(formatNumericToken('0.2450473')).toEqual({
      display: '0.25',
      full: '0.2450473',
    });
  });
});

describe('computeColumnNumericPrecision', () => {
  it('returns zero decimals for a pure integer column', () => {
    // Test: Precision of an integer-only column.
    // Situation: All cells hold grouped whole numbers below compaction range.
    // Expectation: Both uncompacted and compacted decimal counts are 0.
    expect(computeColumnNumericPrecision(['93,658', '89,212'])).toEqual({
      decimals: 0,
      compactedDecimals: 0,
    });
  });

  it('preserves one-decimal precision for a single-decimal column', () => {
    // Test: Precision of a 1-decimal column mixed with whole numbers.
    // Situation: Cells hold at most one decimal place.
    // Expectation: Uncompacted precision is 1 and compacted precision is 0.
    expect(computeColumnNumericPrecision(['5.6', '5.4', '5'])).toEqual({
      decimals: 1,
      compactedDecimals: 0,
    });
  });

  it('caps mixed sub-1 and multi-decimal columns at two decimals', () => {
    // Test: Precision of a mixed-decimal column containing placeholders.
    // Situation: Cells include 2-decimal values, 1-decimal values, integers,
    //   long sub-1 decimals, sub-threshold values, and "N/A".
    // Expectation: Neutral placeholders are ignored and uncompacted precision
    //   caps at 2.
    expect(
      computeColumnNumericPrecision([
        '16.39',
        '8.2',
        '2',
        '0.3847712972',
        '0.00313',
        'N/A',
      ]),
    ).toEqual({ decimals: 2, compactedDecimals: 0 });
  });

  it('computes compacted precision separately for million-scale values', () => {
    // Test: Precision of compacted columns and mixed-scale columns.
    // Situation: A mixed-precision compacted column, a whole-unit compacted
    //   column, and a column mixing a compacted value with an uncompacted
    //   integer.
    // Expectation: Compacted precision reflects the trimmed compacted decimals
    //   without inflating uncompacted integer precision.
    expect(
      computeColumnNumericPrecision(['1,234,567', '2,500,000', '1,000,000']),
    ).toEqual({ decimals: 0, compactedDecimals: 2 });
    expect(computeColumnNumericPrecision(['1,000,000', '2,000,000'])).toEqual({
      decimals: 0,
      compactedDecimals: 0,
    });
    expect(computeColumnNumericPrecision(['1,234,567', '950,000'])).toEqual({
      decimals: 0,
      compactedDecimals: 2,
    });
    expect(computeColumnNumericPrecision(['2,500,000', '1,000,000'])).toEqual({
      decimals: 0,
      compactedDecimals: 1,
    });
  });

  it('counts the decimals of a cell written with a negative exponent', () => {
    // Test: Column precision when a cell uses JSON negative-exponent notation.
    // Situation: Positive and negative sub-1e-4 values beside an integer cell.
    // Expectation: Caps uncompacted column precision at 2 so whole numbers pad.
    for (const token of ['5e-05', '7.2e-05', '-3.1e-07', '1e-100']) {
      expect(computeColumnNumericPrecision([token, '1'])).toEqual({
        decimals: 2,
        compactedDecimals: 0,
      });
    }
  });

  it('ignores non-numeric range strings passed directly', () => {
    // Test: Defensive cell classification for direct callers.
    // Situation: A caller passes a hyphenated range containing decimals
    //   alongside an integer.
    // Expectation: The range string is ignored so uncompacted precision stays
    //   0.
    expect(computeColumnNumericPrecision(['2020.5-2023.75', '100'])).toEqual({
      decimals: 0,
      compactedDecimals: 0,
    });
  });
});

describe('splitFormattedNumbers', () => {
  it('shortens the numbers in a sentence and leaves the prose', () => {
    // Test: Mixed prose and figures.
    // Situation: One long decimal inside a sentence.
    // Expectation: Three segments -- text, number, text.
    const segments = splitFormattedNumbers(
      'life expectancy is 84.0412195122 years',
    );
    expect(segments[0]).toBe('life expectancy is ');
    expect(segments[1]).toEqual({ display: '84.04', full: '84.0412195122' });
    expect(segments[2]).toBe(' years');
  });

  it('returns the text untouched when there is nothing to shorten', () => {
    // Test: Prose with no figures worth changing.
    // Situation: A sentence containing only a year.
    // Expectation: A single string segment, so no extra elements are made.
    expect(splitFormattedNumbers('In 2023, Japan ranked first.')).toEqual([
      'In 2023, Japan ranked first.',
    ]);
  });

  it('leaves identifiers alone', () => {
    // Test: Digit runs that are part of a word.
    // Situation: A DCID and a version string, both of which the agent writes
    //   in prose as well as in code spans.
    // Expectation: Untouched -- rewriting one corrupts an id.
    expect(splitFormattedNumbers('Count_Person_2023_Male')).toEqual([
      'Count_Person_2023_Male',
    ]);
    expect(splitFormattedNumbers('v1.23456 released')).toEqual([
      'v1.23456 released',
    ]);
  });

  it('shortens a value written with a negative exponent', () => {
    // Test: Positive and negative JSON scientific-notation tokens in prose.
    // Situation: An R-squared and a tiny negative Pearson r below 0.0001.
    // Expectation: Each full token renders with its threshold display and raw
    //   tooltip while surrounding punctuation stays untouched.
    expect(splitFormattedNumbers('(R-squared: 7.24600289573e-05).')).toEqual([
      '(R-squared: ',
      { display: '< 0.01', full: '7.24600289573e-05' },
      ').',
    ]);
    expect(splitFormattedNumbers("(Pearson's r: -3.1e-07).")).toEqual([
      "(Pearson's r: ",
      { display: '> -0.01', full: '-3.1e-07' },
      ').',
    ]);
    // Scientific-notation tokens without a decimal point stay ungrouped in the
    // tooltip value even with 4+ digits in the mantissa or exponent.
    expect(splitFormattedNumbers('a: 1000e-06, b: 1e-1000.')).toEqual([
      'a: ',
      { display: '< 0.01', full: '1000e-06' },
      ', b: ',
      { display: '0.00', full: '1e-1000' },
      '.',
    ]);
  });

  it('reads only the negative exponents that JSON writes', () => {
    // Test: Rejection of non-JSON exponent forms and prose codes.
    // Situation: Words after "e-", exponents above -5, uppercase "E", and
    //   positive exponents (`1e+05`, `1.2345e+05`), alongside valid JSON
    //   negative exponents.
    // Expectation: Non-JSON forms stay untouched; valid negative exponents
    //   from e-05 down parse as single tokens.
    for (const unchanged of [
      '2e-commerce sites',
      'Grade 4e-2',
      'Section 2e-04',
      'Section 2E-05',
      'Scale 1e+05',
      'Value 1.2345e+05',
    ]) {
      expect(splitFormattedNumbers(unchanged)).toEqual([unchanged]);
    }
    expect(splitFormattedNumbers('a: 1e-10, b: 1e-100.')).toEqual([
      'a: ',
      { display: '< 0.01', full: '1e-10' },
      ', b: ',
      { display: '< 0.01', full: '1e-100' },
      '.',
    ]);
  });

  it('keeps a currency symbol and a percent sign in place', () => {
    // Test: Units adjacent to a figure.
    // Situation: A prefixed currency symbol and a suffixed percent sign.
    // Expectation: Only the number changes; the unit stays literal text.
    expect(splitFormattedNumbers('$1234567.00 spent')).toEqual([
      '$',
      { display: '1.23M', full: '1,234,567.00' },
      ' spent',
    ]);
    expect(splitFormattedNumbers('12.3456% growth')).toEqual([
      { display: '12.35', full: '12.3456' },
      '% growth',
    ]);
  });

  it('does not mangle an ISO date', () => {
    // Test: A date read as three digit runs.
    // Situation: An ISO date in prose.
    // Expectation: Untouched.
    expect(splitFormattedNumbers('2023-01-15')).toEqual(['2023-01-15']);
  });

  it('pads uncompacted table values as plain text without tooltips', () => {
    // Test: Padded-only formatting under column precision.
    // Situation: Uncompacted values with fewer decimals than the column
    //   precision, including exact zero, negative zero, thousands grouping,
    //   currency symbols, percent signs, and 1-decimal precision.
    // Expectation: Each value is padded to the column precision and merged
    //   into a single plain string segment rather than a `FormattedNumber`.
    const twoDecimals = { decimals: 2, compactedDecimals: 0 };
    expect(splitFormattedNumbers('8.2', twoDecimals)).toEqual(['8.20']);
    expect(splitFormattedNumbers('2', twoDecimals)).toEqual(['2.00']);
    expect(splitFormattedNumbers('0', twoDecimals)).toEqual(['0.00']);
    expect(splitFormattedNumbers('-0', twoDecimals)).toEqual(['0.00']);
    expect(splitFormattedNumbers('-0.0', twoDecimals)).toEqual(['0.00']);
    expect(splitFormattedNumbers('-8.2', twoDecimals)).toEqual(['-8.20']);
    expect(splitFormattedNumbers('1,234', twoDecimals)).toEqual(['1,234.00']);
    expect(splitFormattedNumbers('$12.5', twoDecimals)).toEqual(['$12.50']);
    expect(splitFormattedNumbers('12.5%', twoDecimals)).toEqual(['12.50%']);
    expect(
      splitFormattedNumbers('5', { decimals: 1, compactedDecimals: 0 }),
    ).toEqual(['5.0']);
  });

  it('keeps tooltips on shortened and compacted values under column precision', () => {
    // Test: Shortened and compacted tokens with column precision.
    // Situation: A long sub-1 value, a below-threshold value, and compacted
    //   magnitudes in a 2-decimal compacted column.
    // Expectation: Shortened values emit `FormattedNumber` objects with the
    //   unrounded `full` string, and compacted values pad trailing zeros to
    //   `compactedDecimals`.
    const twoDecimals = { decimals: 2, compactedDecimals: 0 };
    const twoCompacted = { decimals: 0, compactedDecimals: 2 };
    expect(splitFormattedNumbers('0.3847712972', twoDecimals)).toEqual([
      { display: '0.38', full: '0.3847712972' },
    ]);
    expect(splitFormattedNumbers('0.00313', twoDecimals)).toEqual([
      { display: '< 0.01', full: '0.00313' },
    ]);
    expect(splitFormattedNumbers('2500000', twoCompacted)).toEqual([
      { display: '2.50M', full: '2,500,000' },
    ]);
    expect(splitFormattedNumbers('1000000', twoCompacted)).toEqual([
      { display: '1.00M', full: '1,000,000' },
    ]);
    expect(
      splitFormattedNumbers('1,000,000', { decimals: 0, compactedDecimals: 1 }),
    ).toEqual([{ display: '1.0M', full: '1,000,000' }]);
    expect(splitFormattedNumbers('-2,500,000', twoCompacted)).toEqual([
      { display: '-2.50M', full: '-2,500,000' },
    ]);
  });

  it('caps at two decimals instead of truncating to a smaller column precision', () => {
    // Test: Lower column precision never discards significant display decimals.
    // Situation: Tokens with more decimals than a caller-supplied precision.
    // Expectation: Uncompacted values keep up to 2 decimals, and compacted
    //   values retain their trimmed compacted decimals.
    expect(
      splitFormattedNumbers('0.3847712972', {
        decimals: 1,
        compactedDecimals: 0,
      }),
    ).toEqual([{ display: '0.38', full: '0.3847712972' }]);
    expect(
      splitFormattedNumbers('8.25', { decimals: 1, compactedDecimals: 0 }),
    ).toEqual(['8.25']);
    expect(
      splitFormattedNumbers('1,234,567', { decimals: 0, compactedDecimals: 0 }),
    ).toEqual([{ display: '1.23M', full: '1,234,567' }]);
  });
});

describe('isNumericText', () => {
  it('accepts a cell holding one value', () => {
    // Test: Column classification, positive cases.
    // Situation: Cells holding a decimal, a grouped integer, a negative, a
    //   percentage and a currency amount.
    // Expectation: All read as values.
    expect(isNumericText('84.04')).toBe(true);
    expect(isNumericText('1,234')).toBe(true);
    expect(isNumericText('-3')).toBe(true);
    expect(isNumericText('12.5%')).toBe(true);
    expect(isNumericText('$900')).toBe(true);
    expect(isNumericText('7.2e-05')).toBe(true);
    expect(isNumericText('-3.1e-07')).toBe(true);
    expect(isNumericText('1e-10')).toBe(true);
    expect(isNumericText('1e-100')).toBe(true);
  });

  it('rejects a cell that says anything else', () => {
    // Test: Column classification, negative cases.
    // Situation: A place name, a value with a trailing unit word, a range, and
    //   non-JSON exponent forms (including positive exponents).
    // Expectation: None reads as a single value.
    expect(isNumericText('Japan')).toBe(false);
    expect(isNumericText('84.04 years')).toBe(false);
    expect(isNumericText('2020-2023')).toBe(false);
    expect(isNumericText('4e-2')).toBe(false);
    expect(isNumericText('2e-04')).toBe(false);
    expect(isNumericText('2E-05')).toBe(false);
    expect(isNumericText('1e+05')).toBe(false);
    expect(isNumericText('1e5')).toBe(false);
  });
});

describe('isNeutralText', () => {
  it('treats blanks and placeholders as saying nothing either way', () => {
    // Test: Placeholder handling in column classification.
    // Situation: Empty, "N/A" and an em dash among real figures.
    // Expectation: They neither prove nor disprove a numeric column.
    expect(isNeutralText('')).toBe(true);
    expect(isNeutralText('N/A')).toBe(true);
    expect(isNeutralText('—')).toBe(true);
    expect(isNeutralText('Japan')).toBe(false);
  });
});

describe('isYearText', () => {
  it('recognizes a bare year', () => {
    // Test: The row-label exception to right alignment.
    // Situation: A four-digit year, a year with decimals, and a magnitude.
    // Expectation: Only the bare year counts.
    expect(isYearText('2023')).toBe(true);
    expect(isYearText('1960')).toBe(true);
    expect(isYearText('2023.5')).toBe(false);
    expect(isYearText('84')).toBe(false);
  });
});

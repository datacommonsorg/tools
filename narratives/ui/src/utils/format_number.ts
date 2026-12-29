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
 * @fileoverview Rounds, compacts, and aligns numbers for on-screen reading,
 * keeping the raw value for the tooltip when precision is shortened.
 */

/**
 * Display rounding for the answer body and its tables, after Ehrenberg's
 * two-digit rule. The unrounded value is kept on every shortened token as
 * {@link FormattedNumber.full}.
 */
export const DISPLAY_DECIMALS = 2;

/** Magnitude from which a number reads better compacted than spelled out. */
const COMPACT_FROM = 1_000_000;

/** Compact units, largest first — a value takes the first one it clears. */
const COMPACT_UNITS = [
  { value: 1e12, suffix: 'T' },
  { value: 1e9, suffix: 'B' },
  { value: 1e6, suffix: 'M' },
] as const;

/** A number the renderer shortened, and the value it shortened. */
export interface FormattedNumber {
  /** What the reader sees, e.g. "84.04", "1.23M", "< 0.01". */
  display: string;
  /** The unrounded value, thousands-grouped for reading. */
  full: string;
}

/** A run of text, or a number within it that we shortened. */
export type TextSegment = string | FormattedNumber;

/** Per-column decimal precision for aligning numeric Markdown table cells. */
export interface ColumnNumericPrecision {
  /** Decimal places (0..DISPLAY_DECIMALS) for uncompacted column values. */
  decimals: number;
  /** Decimal places (0..DISPLAY_DECIMALS) for compacted (M/B/T) column values. */
  compactedDecimals: number;
}

/**
 * One number as it appears in prose. Currency symbols and `%` sit outside the
 * match so they stay put as literal text. Python JSON writes non-zero
 * magnitudes below `0.0001` with a negative exponent of `e-05` or smaller
 * (such as `7.2e-05`), so those exponents stay attached to the token.
 */
const NUMBER_TOKEN =
  /-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:e-(?:0[5-9]|[1-9]\d+))?/g;

/** A table cell holding one number and nothing else but a unit marker. */
const NUMERIC_CELL =
  /^[-+]?[$£€¥₹]?\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:e-(?:0[5-9]|[1-9]\d+))?)\s*%?$/;

/** Placeholders that neither prove nor disprove that a column is numeric. */
const NEUTRAL_CELL = /^(?:|-|–|—|n\/a|na|null|nan)$/i;

/** A bare four-digit year, the one "number" a table uses as a row label. */
const YEAR_CELL = /^(?:1[0-9]|2[0-9])\d{2}$/;

/** True for characters that make a digit run part of a word, not a value. */
function isWordish(char: string | undefined): boolean {
  return char !== undefined && /[A-Za-z0-9_]/.test(char);
}

/** Inserts thousands separators into the integer part of a decimal string. */
function group(value: string): string {
  const negative = value.startsWith('-');
  const digits = negative ? value.slice(1) : value;
  const dot = digits.indexOf('.');
  const whole = dot === -1 ? digits : digits.slice(0, dot);
  const rest = dot === -1 ? '' : digits.slice(dot);
  const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return (negative ? '-' : '') + grouped + rest;
}

/** Drops the trailing zeros `toFixed` adds, and the point left behind. */
function trimZeros(value: string): string {
  return value.includes('.') ? value.replace(/\.?0+$/, '') : value;
}

/**
 * Counts the digits after the decimal point of a number written as text.
 *
 * Expects text the caller has already validated: no thousands separators,
 * and no exponent other than a lowercase `e-<digits>`, the one form that
 * `NUMBER_TOKEN` and `NUMERIC_CELL` admit. That exponent, as in `7.2e-05`,
 * moves the point left by that many places. Other exponent forms
 * (`7.2E-05`, `7.2e05`) are not handled.
 */
function countDecimalDigits(decimalText: string): number {
  const exponentStart = decimalText.indexOf('e-');
  const mantissa =
    exponentStart === -1 ? decimalText : decimalText.slice(0, exponentStart);
  const shift =
    exponentStart === -1 ? 0 : Number(decimalText.slice(exponentStart + 2));
  const point = mantissa.indexOf('.');
  return (point === -1 ? 0 : mantissa.length - point - 1) + shift;
}

/** Scales a magnitude >= COMPACT_FROM to its unit and trims trailing zeros. */
function compactMagnitude(value: number): { scaled: string; suffix: string } {
  const magnitude = Math.abs(value);
  const unit =
    COMPACT_UNITS.find((candidate) => magnitude >= candidate.value) ??
    COMPACT_UNITS[COMPACT_UNITS.length - 1];
  const scaled = trimZeros((value / unit.value).toFixed(DISPLAY_DECIMALS));
  return { scaled, suffix: unit.suffix };
}

/** Appends plain text to `segments`, merging adjacent string entries. */
function appendTextSegment(segments: TextSegment[], text: string): void {
  if (text === '') {
    return;
  }
  const lastIndex = segments.length - 1;
  if (lastIndex >= 0 && typeof segments[lastIndex] === 'string') {
    segments[lastIndex] += text;
  } else {
    segments.push(text);
  }
}

/**
 * Formats one numeric token for display, returning a {@link FormattedNumber}
 * when precision is shortened, a plain string when only padded to match a
 * table column, or null when left verbatim.
 */
function formatTokenForDisplay(
  raw: string,
  columnPrecision?: ColumnNumericPrecision,
): TextSegment | null {
  const plain = raw.replace(/,/g, '');
  const value = Number(plain);
  if (!Number.isFinite(value)) {
    return null;
  }

  const full = raw.includes(',') || raw.includes('e') ? raw : group(raw);
  const magnitude = Math.abs(value);

  if (magnitude >= COMPACT_FROM) {
    const { scaled, suffix } = compactMagnitude(value);
    const minCompactedDecimals = columnPrecision
      ? Math.min(
          Math.max(0, columnPrecision.compactedDecimals),
          DISPLAY_DECIMALS,
        )
      : 0;
    const formatted =
      countDecimalDigits(scaled) < minCompactedDecimals
        ? Number(scaled).toFixed(minCompactedDecimals)
        : scaled;
    return { display: `${formatted}${suffix}`, full };
  }

  const rawDecimals = countDecimalDigits(plain);
  if (rawDecimals > DISPLAY_DECIMALS) {
    const fixed = (value === 0 ? 0 : value).toFixed(DISPLAY_DECIMALS);
    // "0.00" would read as an exact nothing, which is a different claim. An
    // exact zero is excluded: it rounds away because it *is* zero, so it falls
    // through and is capped like any other figure.
    if (Number(fixed) === 0 && value !== 0) {
      return { display: value > 0 ? '< 0.01' : '> -0.01', full };
    }

    const display = raw.includes(',') ? group(fixed) : fixed;
    return { display, full };
  }

  if (columnPrecision === undefined) {
    return null;
  }

  const minDecimals = Math.min(
    Math.max(0, columnPrecision.decimals),
    DISPLAY_DECIMALS,
  );
  if (rawDecimals >= minDecimals) {
    return null;
  }

  const fixed = (value === 0 ? 0 : value).toFixed(minDecimals);
  return raw.includes(',') ? group(fixed) : fixed;
}

/**
 * Computes the uniform decimal precision for a numeric table column.
 *
 * Inspects each non-neutral cell value (with citations already stripped) and
 * returns the maximum decimal places needed across uncompacted cells and
 * compacted (`M`/`B`/`T`) cells, each capped at {@link DISPLAY_DECIMALS}.
 */
export function computeColumnNumericPrecision(
  cellValues: readonly string[],
): ColumnNumericPrecision {
  let decimals = 0;
  let compactedDecimals = 0;

  for (const cellValue of cellValues) {
    const match = cellValue.trim().match(NUMERIC_CELL);
    if (!match) {
      continue;
    }
    const plain = match[1].replace(/,/g, '');
    const value = Number(plain);
    if (!Number.isFinite(value)) {
      continue;
    }

    if (value >= COMPACT_FROM) {
      const { scaled } = compactMagnitude(value);
      compactedDecimals = Math.max(
        compactedDecimals,
        countDecimalDigits(scaled),
      );
    } else {
      decimals = Math.max(
        decimals,
        Math.min(countDecimalDigits(plain), DISPLAY_DECIMALS),
      );
    }
  }

  return { decimals, compactedDecimals };
}

/**
 * Shortens one numeric token, or returns null to leave it exactly as written.
 *
 * Null for anything already short enough is what keeps years and ids intact:
 * `2023` is never rewritten as `2,023` or `2.02K`.
 */
export function formatNumericToken(raw: string): FormattedNumber | null {
  const formatted = formatTokenForDisplay(raw);
  if (formatted === null || typeof formatted === 'string') {
    return null;
  }
  return formatted;
}

/**
 * Splits prose or table-cell text into plain runs and shortened numbers.
 *
 * A digit run touching a letter or underscore is skipped: `Count_Person_2023`
 * is an identifier, not a measurement. When `columnPrecision` is supplied,
 * uncompacted tokens with fewer decimals than the column are padded as plain
 * text (without a tooltip) and compacted tokens pad fractional digits to the
 * column's compacted precision.
 */
export function splitFormattedNumbers(
  text: string,
  columnPrecision?: ColumnNumericPrecision,
): TextSegment[] {
  const out: TextSegment[] = [];
  let last = 0;
  for (const match of text.matchAll(NUMBER_TOKEN)) {
    const start = match.index;
    const end = start + match[0].length;
    if (isWordish(text[start - 1]) || isWordish(text[end])) {
      continue;
    }
    const formatted = formatTokenForDisplay(match[0], columnPrecision);
    if (formatted === null) {
      continue;
    }
    if (start > last) {
      appendTextSegment(out, text.slice(last, start));
    }
    if (typeof formatted === 'string') {
      appendTextSegment(out, formatted);
    } else {
      out.push(formatted);
    }
    last = end;
  }
  if (last < text.length) {
    appendTextSegment(out, text.slice(last));
  }
  return out;
}

/** True when a cell holds one value — the test for a right-aligned column. */
export function isNumericText(text: string): boolean {
  return NUMERIC_CELL.test(text.trim());
}

/** True when a cell is blank or a placeholder, so says nothing either way. */
export function isNeutralText(text: string): boolean {
  return NEUTRAL_CELL.test(text.trim());
}

/**
 * True for a bare year. A year labels a row rather than measuring anything, so
 * its column is not set right with the figures.
 */
export function isYearText(text: string): boolean {
  return YEAR_CELL.test(text.trim());
}

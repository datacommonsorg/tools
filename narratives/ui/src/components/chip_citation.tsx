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
 * @fileoverview Renders an inline numbered citation chip.
 */

import { createContext, type ReactNode, useContext } from 'react';
import { Link } from '@/src/components/link';
import { Tooltip } from '@/src/components/tooltip';
import {
  renderNumbers,
  useNumericPrecision,
} from '@/src/components/value_numeric';
import type { ProvenanceItem } from '@/src/hooks/use_sse_chat';
import {
  createCitationMarkerPattern,
  parseCitationNumbers,
} from '@/src/utils/citation_marker';
import type { ColumnNumericPrecision } from '@/src/utils/format_number';

/**
 * Small inline pill that renders [N] inside the markdown body as a
 * clickable badge linking to the matching entry in the Citations list.
 *
 * The agent's own numbering is never rewritten: `[n]` is position n of this
 * turn's provenance, the same list the synthesis prompt was given. Only the
 * label that position wears changes, from the {@link CitationNumbering} an
 * answer panel provides, so the chip, its anchor and its row cannot
 * disagree.
 */

/** Type for a citation chip, linked or not, so the two read the same. */
const CHIP_TEXT_CLASS = 'text-label-medium-emphasized';

/** Joins a source's name and its cited variable in a chip's label. */
const SOURCE_VARIABLE_SEPARATOR = ', ';

/** How one answer's citations are labelled and anchored on the page. */
export interface CitationNumbering {
  /** Display label for each provenance position: `numbers[n - 1]` labels `[n]`. */
  numbers?: number[];
  /** Which turn this answer is, so its anchors cannot collide with another's. */
  turnIndex?: number;
}

const CitationNumberingContext = createContext<CitationNumbering>({});

/** Supplies the labels and anchor scope for one answer's citations. */
export const CitationNumberingProvider = CitationNumberingContext.Provider;

/** The numbering in force for the answer currently rendering. */
export function useCitationNumbering(): CitationNumbering {
  return useContext(CitationNumberingContext);
}

/** The label shown for the agent's `[n]`, which is `n` when nothing remapped it. */
export function displayCitationNumber(n: number, numbers?: number[]): number {
  return numbers?.[n - 1] ?? n;
}

/**
 * The DOM id of a Citations row. Scoped by turn as well as number: a source
 * cited twice keeps one label, so the label alone is not unique.
 */
export function citationAnchorId(
  turnIndex: number | undefined,
  shown: number,
): string {
  return `citation-${turnIndex ?? 0}-${shown}`;
}

/**
 * The cited variable as a citation names it: its human-readable name, or its
 * DCID when the server sent no name. Empty when the citation names no
 * variable.
 */
export function getCitationVariableLabel(source: ProvenanceItem): string {
  return source.variableName?.trim() || source.variableDcid?.trim() || '';
}

/**
 * Name of the citation a `[n]` chip points at: the source and the variable
 * it is cited for, so two chips citing one source for different variables
 * do not share an accessible name.
 *
 * CitationsList numbers its entries from 1, so chip `n` is `sources[n - 1]`.
 * Falls back to the bare URL when the source has no name, and to the plain
 * "Source n" when the answer cites an index the provenance list doesn't cover.
 */
export function sourceLabel(n: number, sources?: ProvenanceItem[]): string {
  const source = sources?.[n - 1];
  const name = source?.name || source?.url;
  if (!source || !name) return `Source ${n}`;
  const variable = getCitationVariableLabel(source);
  return variable ? `${name}${SOURCE_VARIABLE_SEPARATOR}${variable}` : name;
}

/** Accessible name for a chip: the number, plus the source when we know it. */
function citationAriaLabel(
  n: number,
  shown: number,
  sources?: ProvenanceItem[],
): string {
  const label = sourceLabel(n, sources);
  // Past the end of the list sourceLabel already returns "Source n"; prefixing
  // it again would have a screen reader announce "Source 9: Source 9".
  return label === `Source ${n}` ? label : `Source ${shown}: ${label}`;
}

/**
 * True when `n` names a row the Sources block actually renders.
 *
 * The agent occasionally writes a number the data never justified. There is no
 * `#source-n` anchor for it and no source to name, so it must not be a link:
 * it used to render as one and clicking it did nothing.
 */
export function isCitable(n: number, sources?: ProvenanceItem[]): boolean {
  return !!sources && n >= 1 && n <= sources.length;
}

/** Small numbered [n] chip linking an answer sentence to its source. */
export function CitationChip({
  n,
  sources,
}: {
  n: number;
  sources?: ProvenanceItem[];
}) {
  const { numbers, turnIndex } = useCitationNumbering();

  if (!isCitable(n, sources)) {
    return <sup className={CHIP_TEXT_CLASS}>[{n}]</sup>;
  }

  const shown = displayCitationNumber(n, numbers);
  const anchor = citationAnchorId(turnIndex, shown);
  const label = sourceLabel(n, sources);
  // CHIP_TEXT_CLASS sets a fixed 12px size; Preflight's `sup` raises it with
  // relative positioning, so the chip does not open up the line it sits in.
  return (
    <sup className={CHIP_TEXT_CLASS}>
      <Tooltip label={label}>
        <Link
          href={`#${anchor}`}
          onClick={(e) => {
            // Smooth scroll instead of jumping abruptly
            const target = document.getElementById(anchor);
            if (target) {
              e.preventDefault();
              target.scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
          }}
          // Vertical padding on an inline box grows the hit area without moving
          // the text; the negative margin cancels the horizontal padding.
          className="px-0.5 -mx-0.5 py-1.5 text-theme-primary no-underline hover:underline"
          // The number alone tells a screen-reader user nothing about where the
          // claim came from; the visible tooltip's text belongs here too.
          aria-label={citationAriaLabel(n, shown, sources)}
        >
          [{shown}]
        </Link>
      </Tooltip>
    </sup>
  );
}

const HideCitationsContext = createContext(false);

/**
 * Drops the `[n]` markers rendered anywhere beneath it. Wrapped around the
 * body cells of a column whose citation was lifted onto its header, including
 * the markers nested inside `strong` or `em`.
 */
export const HideCitationsProvider = HideCitationsContext.Provider;

/**
 * Walk a children array and replace `[N]` patterns inside strings with
 * <CitationChip /> elements, shortening any long numbers alongside them.
 * Returns a new children array suitable for React rendering. Pass any
 * react-markdown component's `children` through this helper to apply citation
 * styling consistently inside p, li, td, strong, headings, em, etc.
 */
export function renderWithCitations(
  children: React.ReactNode,
  sources?: ProvenanceItem[],
): React.ReactNode {
  if (children == null) return children;
  if (Array.isArray(children)) {
    return children.map((c, i) => (
      <ChildWithCitations key={i} sources={sources}>
        {c}
      </ChildWithCitations>
    ));
  }
  return <ChildWithCitations sources={sources}>{children}</ChildWithCitations>;
}

/** Splits child text on [n] markers and renders each as a CitationChip. */
function ChildWithCitations({
  children,
  sources,
}: {
  children: React.ReactNode;
  sources?: ProvenanceItem[];
}) {
  const hidden = useContext(HideCitationsContext);
  const columnPrecision = useNumericPrecision();
  if (typeof children !== 'string') {
    return <>{children}</>;
  }
  return <>{splitWithCitations(children, sources, hidden, columnPrecision)}</>;
}

/**
 * Splits a string into a mixed array of text fragments, shortened numbers, and
 * CitationChip elements, rendering one chip per number in each marker so a
 * composite `[1, 2]` links to both of its sources. Handles multiple adjacent
 * citations like `[1] [2]` or `[1][2]`. When `columnPrecision` is provided,
 * forwards it to {@link renderNumbers} so numeric table cells align uniformly
 * without adding tooltips to padded-only values.
 */
export function splitWithCitations(
  s: string,
  sources?: ProvenanceItem[],
  hideCitations = false,
  columnPrecision?: ColumnNumericPrecision,
): ReactNode[] {
  const pattern = createCitationMarkerPattern();
  const out: ReactNode[] = [];
  let last = 0;
  let i = 0;
  for (const match of s.matchAll(pattern)) {
    if (match.index > last) {
      out.push(
        ...renderNumbers(
          s.slice(last, match.index),
          `n${last}`,
          columnPrecision,
        ),
      );
    }
    if (!hideCitations) {
      parseCitationNumbers(match[1]).forEach((n, position) => {
        if (position > 0) {
          out.push(' ');
        }
        out.push(<CitationChip key={`c-${i++}`} n={n} sources={sources} />);
      });
    }
    last = match.index + match[0].length;
  }
  if (last < s.length) {
    out.push(...renderNumbers(s.slice(last), `n${last}`, columnPrecision));
  }
  // Nothing came out because there was nothing in: either an empty string, or
  // -- when the markers are being hidden -- a cell that held only a marker.
  if (out.length > 0) return out;
  return hideCitations ? [] : [s];
}

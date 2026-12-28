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
 * @fileoverview Renders streamed agent markdown with inline citations.
 */

import {
  Children,
  type CSSProperties,
  cloneElement,
  createContext,
  isValidElement,
  type ReactElement,
  type ReactNode,
  useContext,
  useMemo,
} from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  CitationChip,
  HideCitationsProvider,
  renderWithCitations,
} from '@/src/components/chip_citation';
import { classifyLinkHref, Link } from '@/src/components/link';
import { NumericPrecisionProvider } from '@/src/components/value_numeric';
import type { ProvenanceItem } from '@/src/hooks/use_sse_chat';
import type { ColumnNumericPrecision } from '@/src/utils/format_number';
import {
  analyzeMarkdownTable,
  citationsIn,
  isBoldOnlyParagraph,
  type MarkdownNode,
  splitHeaderTail,
  type TableAnalysis,
  textOf,
} from '@/src/utils/markdown_table';
import {
  countWords,
  rehypeStreamWords,
  splitStreamTokens,
} from '@/src/utils/rehype_stream_words';

interface ResponseCardProps {
  title: string;
  body: string;
  // The answer's provenance list, so an inline [n] chip can name the source
  // it points at rather than showing a bare number. Position n is chip [n] --
  // the same order the synthesis prompt numbered and CitationsList renders.
  sources?: ProvenanceItem[];
  // When true, renders the markdown body only — no outer card, no title
  // bar. Used inside AnswerPanel's "Side panel" card where the user's
  // question is already shown in the toolbar.
  bare?: boolean;
  // When set, the content animates in over this many milliseconds. When
  // unset, it appears immediately.
  streamMs?: number;
  // Delay before the first word animates, in milliseconds, so a body that
  // follows another in one reveal starts where the previous one ends.
  streamStartMs?: number;
  // Whether the animation is still running. Once it ends the animation class
  // is dropped, so a copy of the DOM (the PDF export) does not replay it.
  revealing?: boolean;
}

/**
 * Markdown heading styles. The rendered element sits one level down (`#` is
 * an h2), since the answer panel's intro block owns the h1. `##` and `###`
 * share a style. A bold-only paragraph renders as an h3, ranked as a `##`,
 * with the `####` style.
 */
const HEADING_1_CLASS = 'font-display text-xl font-medium mt-4 first:mt-0 mb-2';
const HEADING_2_CLASS = 'font-display text-lg font-medium mt-4 first:mt-0 mb-2';
const HEADING_3_CLASS =
  'font-display text-base font-medium mt-3 first:mt-0 mb-2';
const HEADING_4_CLASS = 'font-display text-sm font-medium mt-3 first:mt-0 mb-2';

/** Renders the agent's answer text as markdown, with citation chips. */
export function ResponseCard({
  title,
  body,
  sources,
  bare = false,
  streamMs,
  streamStartMs,
  revealing = streamMs !== undefined,
}: ResponseCardProps) {
  const markdown = (
    <div
      className={`${bare ? '' : 'text-on-surface '}markdown-body wrap-break-word${
        revealing ? ' markdown-stream' : ''
      }`}
    >
      <ReactMarkdownInner
        body={body}
        sources={sources}
        streamMs={streamMs}
        streamStartMs={streamStartMs}
      />
    </div>
  );

  if (bare) {
    return markdown;
  }

  return (
    <div className="self-start w-full border border-outline rounded-card overflow-hidden shadow-sm bg-surface-narrative">
      <div className="px-6 py-4 border-b border-outline-variant flex justify-between items-center bg-surface">
        <h3 className="text-label-large text-on-surface">{title}</h3>
      </div>
      {markdown}
    </div>
  );
}

/**
 * Markdown rendering body extracted so both `bare` and chrome'd modes
 * share the same component overrides (citation chips, table styling).
 */
function ReactMarkdownInner({
  body,
  sources,
  streamMs,
  streamStartMs,
}: {
  body: string;
  sources?: ProvenanceItem[];
  streamMs?: number;
  streamStartMs?: number;
}) {
  // Memoized so streaming updates don't remount the answer and restart its
  // reveal.
  const components = useMemo(
    (): Components => ({
      // Word spans added by rehypeStreamWords. Citations and numbers
      // inside them render as in any other text.
      span: ({ children, className, style }) => (
        <StreamSpan className={className} style={style} sources={sources}>
          {children}
        </StreamSpan>
      ),
      p: ({ children, node }) => (
        <MarkdownParagraph node={node} sources={sources}>
          {children}
        </MarkdownParagraph>
      ),
      h1: ({ children }) => (
        <h2 className={HEADING_1_CLASS}>
          {renderWithCitations(children, sources)}
        </h2>
      ),
      h2: ({ children }) => (
        <h3 className={HEADING_2_CLASS}>
          {renderWithCitations(children, sources)}
        </h3>
      ),
      h3: ({ children }) => (
        <h4 className={HEADING_2_CLASS}>
          {renderWithCitations(children, sources)}
        </h4>
      ),
      h4: ({ children }) => (
        <h5 className={HEADING_3_CLASS}>
          {renderWithCitations(children, sources)}
        </h5>
      ),
      h5: ({ children }) => (
        <h6 className={HEADING_4_CLASS}>
          {renderWithCitations(children, sources)}
        </h6>
      ),
      h6: ({ children }) => (
        <h6 className={HEADING_4_CLASS}>
          {renderWithCitations(children, sources)}
        </h6>
      ),
      em: ({ children }) => (
        <em className="italic">{renderWithCitations(children, sources)}</em>
      ),
      ul: ({ children }) => (
        <ul
          // biome-ignore lint/a11y/noRedundantRoles: WebKit drops the implicit list role from a list without markers, as in a paired stats row.
          role="list"
          className="text-body-regular list-disc pl-6 mb-3 space-y-1"
        >
          {children}
        </ul>
      ),
      ol: ({ children }) => (
        <ol className="text-body-regular list-decimal pl-6 mb-3 space-y-1">
          {children}
        </ol>
      ),
      // `style` on li, blockquote, table and hr carries their stream
      // delay, so a bullet or a rule waits for the text it belongs to.
      li: ({ children, style }) => (
        <li style={style}>
          <NestedBlockContext.Provider value={true}>
            {renderWithCitations(children, sources)}
          </NestedBlockContext.Provider>
        </li>
      ),
      // Only external http(s) URLs render as links; internal routes and unsafe
      // URLs stay plain text, and Markdown images are suppressed so untrusted
      // image sources cannot fire automatic network requests.
      a: ({ children, href }) => {
        const targetHref = href ?? '';
        const plain = (
          <PlainTextContext.Provider value={true}>
            {children}
          </PlainTextContext.Provider>
        );
        if (classifyLinkHref(targetHref) !== 'external') {
          return <span>{plain}</span>;
        }
        return (
          <Link
            href={targetHref}
            target="_blank"
            className="text-theme-primary hover:underline"
          >
            {plain}
          </Link>
        );
      },
      img: ({ alt }) => (alt ? <span>{alt}</span> : null),
      code: ({ children, ...props }) => {
        const inline = !(
          'className' in (props as Record<string, unknown>) &&
          /language-/.test(
            ((props as Record<string, unknown>).className as string) || '',
          )
        );
        const plain = (
          <PlainTextContext.Provider value={true}>
            {children}
          </PlainTextContext.Provider>
        );
        return inline ? (
          <code className="px-1 py-0.5 rounded bg-surface-muted text-[0.92em] font-mono">
            {plain}
          </code>
        ) : (
          <code className="font-mono">{plain}</code>
        );
      },
      pre: ({ children }) => (
        <pre className="bg-surface-soft border border-outline rounded-md p-3 overflow-auto text-sm mb-3">
          {children}
        </pre>
      ),
      blockquote: ({ children, style }) => (
        <blockquote
          className="border-l-4 border-outline pl-4 italic text-on-surface-variant mb-3"
          style={style}
        >
          <NestedBlockContext.Provider value={true}>
            {renderWithCitations(children, sources)}
          </NestedBlockContext.Provider>
        </blockquote>
      ),
      table: (props) => <MarkdownTable {...props} />,
      thead: ({ children }) => (
        <thead className="bg-surface-soft">{children}</thead>
      ),
      tr: (props) => <MarkdownRow {...props} />,
      th: (props) => <HeaderCell {...props} sources={sources} />,
      td: (props) => <DataCell {...props} sources={sources} />,
      strong: ({ children }) => (
        <strong className="font-semibold">
          {renderWithCitations(children, sources)}
        </strong>
      ),
      hr: ({ style }) => <hr className="my-4 border-outline" style={style} />,
    }),
    [sources],
  );

  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      rehypePlugins={
        streamMs === undefined
          ? []
          : [[rehypeStreamWords, streamMs, streamStartMs]]
      }
      components={components}
    >
      {body}
    </ReactMarkdown>
  );
}

/**
 * True inside a list item or blockquote. A loose list wraps each item's text
 * in a paragraph, so a bold item there is emphasis, not a subheading.
 */
const NestedBlockContext = createContext(false);

interface MarkdownParagraphProps {
  children?: ReactNode;
  node?: unknown;
  sources?: ProvenanceItem[];
}

/**
 * A paragraph, or a subheading when it is a top-level paragraph of nothing but
 * bold text: the model's way of writing one.
 */
function MarkdownParagraph({
  children,
  node,
  sources,
}: MarkdownParagraphProps) {
  const isNested = useContext(NestedBlockContext);
  if (!isNested && isBoldOnlyParagraph(node as MarkdownNode | undefined)) {
    const strong = Children.toArray(children).find(
      isValidElement<{ children?: ReactNode }>,
    );
    return (
      <h3 className={HEADING_3_CLASS}>
        {renderWithCitations(strong?.props.children, sources)}
      </h3>
    );
  }
  return (
    <p className="text-body-regular mb-3 last:mb-0">
      {renderWithCitations(children, sources)}
    </p>
  );
}

/** True inside code and links, whose text renders verbatim: no citation chips. */
const PlainTextContext = createContext(false);

/** A word span from rehypeStreamWords, with citations unless inside plain text. */
function StreamSpan({
  children,
  className,
  style,
  sources,
}: {
  children?: ReactNode;
  className?: string;
  style?: CSSProperties;
  sources?: ProvenanceItem[];
}) {
  const isPlainText = useContext(PlainTextContext);
  return (
    <span className={className} style={style}>
      {isPlainText ? children : renderWithCitations(children, sources)}
    </span>
  );
}

/** What a cell needs from the table around it; empty outside a table. */
const EMPTY_ANALYSIS: TableAnalysis = {
  numericColumns: new Set<number>(),
  hoistedCitations: new Map<number, number[]>(),
  rankColumns: new Set<number>(),
  columnPrecision: new Map<number, ColumnNumericPrecision>(),
};

const TableAnalysisContext = createContext<TableAnalysis>(EMPTY_ANALYSIS);

/** Props a markdown cell or row gets, plus what this file threads through. */
interface MarkdownCellProps {
  children?: ReactNode;
  /** The HTML AST node react-markdown built this element from. */
  node?: unknown;
  /** Position in the row, injected by {@link MarkdownRow}. */
  colIndex?: number;
  /** Alignment the markdown asked for explicitly (`:---:`), if any. */
  style?: CSSProperties;
  sources?: ProvenanceItem[];
}

/** A markdown table, with the whole-column facts read off the AST once. */
function MarkdownTable({ children, node, style }: MarkdownCellProps) {
  const analysis = useMemo(
    () => analyzeMarkdownTable(node as MarkdownNode | undefined),
    [node],
  );
  return (
    <TableAnalysisContext.Provider value={analysis}>
      {/* Same frame as a chart tile. The cells' outer borders are dropped so
          they do not double up with the frame's. */}
      <div className="overflow-x-auto mb-3 border border-border rounded-chart bg-surface">
        <table
          className="min-w-full text-sm border-collapse [&_tr>*:first-child]:border-l-0 [&_tr>*:last-child]:border-r-0 [&_thead_tr:first-child>*]:border-t-0 [&_tbody_tr:last-child>*]:border-b-0"
          style={style}
        >
          {children}
        </table>
      </div>
    </TableAnalysisContext.Provider>
  );
}

/**
 * A table row that tells each cell which column it is in. react-markdown hands
 * a cell its own node and nothing about its siblings, so there is no other way
 * for it to find out.
 */
function MarkdownRow({ children }: MarkdownCellProps) {
  let column = 0;
  return (
    <tr>
      {Children.map(children, (child) =>
        isValidElement(child)
          ? cloneElement(child as ReactElement<MarkdownCellProps>, {
              colIndex: column++,
            })
          : child,
      )}
    </tr>
  );
}

/**
 * A header cell, carrying its column's citation when every body cell in the
 * column cited the same source. Appended only when the header does not
 * already state it.
 */
function HeaderCell({
  children,
  node,
  colIndex,
  style,
  sources,
}: MarkdownCellProps) {
  const { numericColumns, hoistedCitations, rankColumns } =
    useContext(TableAnalysisContext);
  const isNumeric = colIndex !== undefined && numericColumns.has(colIndex);
  const isRank = colIndex !== undefined && rankColumns.has(colIndex);
  const hoisted =
    (colIndex !== undefined ? hoistedCitations.get(colIndex) : undefined) ?? [];
  const headerText = textOf(node as MarkdownNode);
  const alreadyStated = new Set(citationsIn(headerText));
  const toAppend = hoisted.filter((n) => !alreadyStated.has(n));
  const tailGaps = countWords(splitHeaderTail(headerText)[1]) - 1;

  return (
    <th
      // An explicit markdown alignment arrives in `style` and wins over the
      // class.
      className={`border border-border px-4 pb-2 pt-3 font-medium ${getCellAlignClass(
        { isRank, isNumeric },
      )}`}
      style={style}
    >
      {renderWithCitations(joinHeaderTail(children, tailGaps), sources)}
      {/* A non-breaking space keeps a hoisted marker on the line of the word
          before it. */}
      {toAppend.map((n) => (
        <span key={n}>
          {NO_BREAK_SPACE}
          <CitationChip n={n} sources={sources} />
        </span>
      ))}
    </th>
  );
}

/** The kinds of column that decide a table cell's alignment. */
interface CellColumnKind {
  isRank: boolean;
  isNumeric: boolean;
}

/**
 * Returns a table cell's alignment class: centered in a rank column, flush
 * right in a value column, and flush left otherwise.
 */
function getCellAlignClass({ isRank, isNumeric }: CellColumnKind): string {
  if (isRank) return 'text-center';
  if (isNumeric) return 'text-right';
  return 'text-left';
}

/** A space that never wraps, keeping the words on either side together. */
const NO_BREAK_SPACE = '\u00A0';

/**
 * Turns the last `gaps` spaces of a header cell's children, trailing
 * whitespace aside, into non-breaking spaces, so the header's ending (see
 * `splitHeaderTail`) wraps as one word and a citation never sits alone on a
 * line below the unit and year it belongs to. Text children are split into
 * words and spaces first, so this works whether the answer's reveal wrapped
 * each word in its own span or left the header as one string.
 */
function joinHeaderTail(children: ReactNode, gaps: number): ReactNode {
  if (gaps <= 0) return children;
  const parts = (Array.isArray(children) ? children : [children]).flatMap(
    (child: ReactNode) =>
      typeof child === 'string' ? splitStreamTokens(child) : [child],
  );
  let remaining = gaps;
  let seenWord = false;
  for (let i = parts.length - 1; i >= 0 && remaining > 0; i--) {
    const part = parts[i];
    const isSpace = typeof part === 'string' && part.trim() === '';
    if (!isSpace) {
      seenWord = true;
    } else if (seenWord) {
      parts[i] = NO_BREAK_SPACE;
      remaining--;
    }
  }
  return parts;
}

/**
 * A body cell, set right when its column holds values, or centered in a rank
 * column, whose short ordinals read better under a centered header.
 * `tabular-nums` too: proportional digits leave the decimal points ragged
 * even when flush right.
 */
function DataCell({ children, colIndex, style, sources }: MarkdownCellProps) {
  const { numericColumns, hoistedCitations, rankColumns, columnPrecision } =
    useContext(TableAnalysisContext);
  const isNumeric = colIndex !== undefined && numericColumns.has(colIndex);
  const isRank = colIndex !== undefined && rankColumns.has(colIndex);
  const hoisted = colIndex !== undefined && hoistedCitations.has(colIndex);
  const precision =
    colIndex !== undefined ? columnPrecision.get(colIndex) : undefined;

  return (
    <td
      // An explicit markdown alignment arrives in `style` and wins over the
      // class.
      className={`border border-border px-4 py-2 ${getCellAlignClass({
        isRank,
        isNumeric,
      })}${isRank || isNumeric ? ' tabular-nums' : ''}`}
      style={style}
    >
      <HideCitationsProvider value={hoisted}>
        <NumericPrecisionProvider value={precision}>
          {renderWithCitations(children, sources)}
        </NumericPrecisionProvider>
      </HideCitationsProvider>
    </td>
  );
}

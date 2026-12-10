/**
 * @fileoverview Provides the SSE chat hook: streams agent responses and reduces events into chat turns.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { withBaseUrl } from '@/src/config/base_url';
import {
  CANCELED_TURN_ERROR,
  DEFAULT_REFUSAL_MESSAGE,
  DEFAULT_TURN_ERROR,
  formatHttpError,
  HIGH_TRAFFIC_ERROR,
  INTERRUPTED_TURN_ERROR,
  TRANSCRIPT_REJECTED_ERROR,
  VERIFICATION_CANCELED_ERROR,
  VERIFICATION_FAILED_ERROR,
} from '@/src/config/copy_chat';
import { getRuntimeConfig } from '@/src/config/runtime_config';
import {
  type ClientTurnTimings,
  computeElapsedMs,
  recordStreamEventTiming,
  recordTimingMilestone,
} from '@/src/hooks/turn_timings';
import { isDebugUrlEnabled } from '@/src/hooks/use_debug_mode';
import {
  RECAPTCHA_ACTION_TOKEN_TTL_MS,
  useRecaptchaVerification,
  type VerificationModalState,
  type VerificationOutcome,
} from '@/src/hooks/use_recaptcha_verification';
import {
  parseServerDebugReport,
  type ServerDebugReport,
} from '@/src/types/debug_report';

export type { ClientTurnTimings, VerificationModalState };
export { RECAPTCHA_ACTION_TOKEN_TTL_MS };

/** SSE framing: events are separated by a blank line (after line-ending normalization). */
const SSE_EVENT_SEPARATOR = '\n\n';
/** SSE framing: the event name line is prefixed with `event:`. */
const SSE_EVENT_NAME_PREFIX = 'event:';
/** SSE framing: payload lines are prefixed with `data:`. */
const SSE_EVENT_DATA_PREFIX = 'data:';
/** Specifies the base-36 radix used for the random suffix of a fallback idempotency key. */
const FALLBACK_KEY_RADIX = 36;
/** Specifies how many random characters are kept after the leading "0." in a fallback idempotency key. */
const FALLBACK_KEY_RANDOM_CHARS = 8;

/**
 * Represents a tool invocation emitted by the `/agent/chat/stream` endpoint.
 * Mirrors the tool-call records that `workflows/mcp_loop.py` builds.
 */
export interface ToolCallEvent {
  name: string;
  arguments: Record<string, unknown>;
  status?: 'success' | 'error';
  /**
   * The tool's raw response, as the MCP server returned it. The agent has
   * always sent this and the reducer used to discard it; it is kept now because
   * it is the only place the facet-to-provenance mapping exists, which is what
   * makes "which source did this answer actually use" answerable in the UI.
   * Untruncated by design, so it can be large.
   */
  result?: string;
  round?: number;
  duration_ms?: number;
}

/** A reasoning snippet emitted while the agent works, tagged by pipeline phase. */
export interface ThoughtEvent {
  text: string;
  phase: 'discovery' | 'synthesis';
  round?: number;
}

/**
 * One chart to render in the UI's camelCase domain shape, produced by
 * {@link mapRawChartItem} from the snake_case {@link RawChartItem} wire format.
 */
export interface ChartItem {
  vizType:
    | 'line'
    | 'bar'
    | 'map'
    | 'ranking'
    | 'highlight'
    | 'scatter'
    | 'slider';
  title?: string;
  variableDcids: string[];
  placeDcids?: string[];
  parentPlace?: string;
  childPlaceType?: string;
  date?: string;
  unit?: string;
  /** Divide each variable by population in the Data Commons web component. */
  perCapita?: boolean;
  /** Maps each charted variable DCID to the facet ID that served its table. */
  facetIds?: Record<string, string>;
  /** How many places a ranking lists from each end. */
  rankingCount?: number;
  /** Show both the highest and the lowest places of a ranking. */
  showHighestLowest?: boolean;
  /** Show the lowest places of a ranking instead of the highest. */
  showLowest?: boolean;
  /** Sort order of a bar chart's places. */
  sort?: 'ascending' | 'descending';
  /**
   * Inclusive first date a line chart draws (`YYYY`, `YYYY-MM`, or
   * `YYYY-MM-DD`).
   */
  startDate?: string;
  /**
   * Inclusive last date a line chart draws (`YYYY`, `YYYY-MM`, or
   * `YYYY-MM-DD`).
   */
  endDate?: string;
}

/**
 * The chart list a `ChartTile` renders. The tile renders nothing unless
 * `shouldRender` is true and `hideCharts` is unset.
 */
export interface ChartConfig {
  shouldRender: boolean;
  hideCharts?: boolean;
  charts?: ChartItem[];
}

/**
 * Wire format of one chart serialized by `workflows/charts.py` inside a
 * chart block. `snake_case` matches the SSE payload; {@link mapRawChartItem}
 * converts to the camelCase {@link ChartItem} the UI consumes, so an upstream
 * rename only requires updating the mapper.
 */
interface RawChartItem {
  viz_type: ChartItem['vizType'];
  title?: string;
  variable_dcids: string[];
  place_dcids?: string[];
  parent_place?: string;
  child_place_type?: string;
  date?: string;
  unit?: string;
  per_capita?: boolean;
  facet_ids?: Record<string, string>;
  ranking_count?: number;
  show_highest_lowest?: boolean;
  show_lowest?: boolean;
  sort?: ChartItem['sort'];
  start_date?: string;
  end_date?: string;
}

/**
 * The chart kinds `serialize_resolved_chart` in `workflows/charts.py` emits.
 * A chart block of any other kind is dropped.
 */
const CHART_VIZ_TYPES: ReadonlySet<string> = new Set<ChartItem['vizType']>([
  'line',
  'bar',
  'map',
  'ranking',
  'scatter',
  'highlight',
]);

/**
 * Reads a chart's facet mapping from the wire, keeping only the string-valued
 * entries of a plain object. Returns undefined when no entry remains, so a
 * malformed mapping is treated as absent.
 */
function readFacetIds(value: unknown): Record<string, string> | undefined {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    return undefined;
  }
  const entries = Object.entries(value).filter(
    (entry): entry is [string, string] => typeof entry[1] === 'string',
  );
  return entries.length > 0 ? Object.fromEntries(entries) : undefined;
}

/**
 * Reads an optional string field from the wire. Returns undefined for an
 * empty or non-string value, so a malformed field is treated as absent.
 */
function readOptionalString(value: unknown): string | undefined {
  return typeof value === 'string' && value.length > 0 ? value : undefined;
}

/** Converts one raw snake_case chart item into the camelCase domain shape. */
function mapRawChartItem(raw: RawChartItem): ChartItem {
  return {
    vizType: raw.viz_type,
    title: raw.title,
    variableDcids: raw.variable_dcids,
    placeDcids: raw.place_dcids,
    parentPlace: raw.parent_place,
    childPlaceType: raw.child_place_type,
    date: raw.date,
    unit: raw.unit,
    perCapita: raw.per_capita,
    facetIds: readFacetIds(raw.facet_ids),
    rankingCount: raw.ranking_count,
    showHighestLowest: raw.show_highest_lowest,
    showLowest: raw.show_lowest,
    sort: raw.sort,
    startDate: readOptionalString(raw.start_date),
    endDate: readOptionalString(raw.end_date),
  };
}

/**
 * The measures an answer could not cover, which the agent parsed from the
 * answer's closing Data gaps block. `intro` is the line that introduces the
 * list, or `''` when the model wrote none, and `items` is never empty. Both
 * are plain text.
 */
export interface DataGaps {
  intro: string;
  items: string[];
}

/**
 * Wire format of one streamed answer block: a completed Markdown paragraph,
 * or a chart resolved against the turn's cached tables. The text block that
 * is the answer's Data gaps block also carries `data_gaps`.
 */
export type RawAnswerBlock =
  | { type: 'text'; markdown: string; data_gaps?: DataGaps }
  | { type: 'chart'; chart: RawChartItem; standalone?: boolean };

/**
 * One block of an answer in the UI's domain shape, rendered in order. `index`
 * is the block's position in the turn, which the answer panel uses as its key.
 * The position is assigned on arrival, so a dropped malformed block cannot
 * produce duplicate or invalid React keys. A text block with `dataGaps` is
 * the answer's Data gaps block, which the answer panel shows as a section
 * of its own after the answer. A `standalone` chart was supplied
 * by the server, such as a default chart appended after the answer, and is
 * never shown beside the text before it.
 */
export type AnswerBlock =
  | { index: number; type: 'text'; markdown: string; dataGaps?: DataGaps }
  | { index: number; type: 'chart'; chart: ChartItem; standalone?: boolean };

/**
 * Reads a text block's `data_gaps` from the wire. Returns undefined unless
 * `intro` is a string and `items` is a non-empty list of non-empty strings,
 * so a malformed object leaves the block an ordinary text block.
 */
function readDataGaps(value: unknown): DataGaps | undefined {
  if (typeof value !== 'object' || value === null) return undefined;
  const { intro, items } = value as { intro?: unknown; items?: unknown };
  if (
    typeof intro !== 'string' ||
    !Array.isArray(items) ||
    items.length === 0 ||
    !items.every((item) => typeof item === 'string' && item.length > 0)
  ) {
    return undefined;
  }
  return { intro, items };
}

/**
 * Returns the charts a turn renders: the charts of its chart blocks, in order.
 *
 * TODO: No app code calls this; only tests do. Remove it and read the chart
 * blocks in those tests directly.
 */
export function getTurnCharts(turn: ChatTurn): ChartItem[] {
  return turn.blocks.flatMap((block) =>
    block.type === 'chart' ? [block.chart] : [],
  );
}

/**
 * Reports whether a turn has an answer to show. The answer panel is shown
 * only once a turn has answer text: a turn with charts but no prose is a
 * failed turn.
 */
export function hasAnswer(turn: ChatTurn): boolean {
  return turn.text !== '';
}

/** A source attribution (display name + link) surfaced with an answer. */
export interface ProvenanceItem {
  name: string;
  url: string;
  /**
   * License terms, e.g. "Creative Commons Attribution License". Only
   * get_variable_metadata reports this; observation calls yield a bare URL.
   */
  license?: string;
  /**
   * The organization that published the data, e.g. "World Bank". Separate
   * from `name`: a citation names the publisher and the dataset apart.
   * Absent when the data plane reported only a machine identifier.
   */
  provider?: string;
  /** The dataset the numbers came from, e.g. "World Development Indicators". */
  dataset?: string;
  /** The years the source covers, e.g. "1960 – 2023" or a single "2023". */
  dateRange?: string;
  /**
   * DCID of the variable the source is cited for, e.g. "Count_Person". One
   * data source cited for two variables arrives as two items.
   */
  variableDcid?: string;
  /**
   * Human-readable name of that variable, e.g. "Total population". Equals
   * `variableDcid` when the data plane reported no description.
   */
  variableName?: string;
}

/**
 * The identity of a citation: every field the server sends, the variable
 * included. Equal keys are one citation; any difference is another.
 */
export function getCitationKey(source: ProvenanceItem): string {
  return JSON.stringify([
    source.name,
    source.url,
    source.license,
    source.provider,
    source.dataset,
    source.dateRange,
    source.variableDcid,
    source.variableName,
  ]);
}

/**
 * Represents the lifecycle of one chat turn, driven by `status` and `terminal`
 * events. `discovery` covers the loop that finds and fetches data, and
 * `processing` the server-side analysis of the submitted specification, which
 * can hand back to `discovery` on a retry. A `refused` turn is settled with a
 * refusal notice rather than an answer or an error, and is never signed into
 * the multi-turn window.
 */
export type TurnStatus =
  | 'idle'
  | 'classify'
  | 'discovery'
  | 'processing'
  | 'synthesis'
  | 'done'
  | 'refused'
  | 'error';

/** Statuses a turn keeps once it has ended; Stop leaves such a turn alone. */
const SETTLED_STATUSES: ReadonlySet<TurnStatus> = new Set([
  'done',
  'refused',
  'error',
]);

/**
 * Subset of `ErrorType` values (`narratives_agent/telemetry.py`) whose
 * non-retryable `terminal` error frame carries the operator-configured
 * `chat.unavailable_message` in `narratives_agent/workflows/chat_pipeline.py`.
 */
const UNAVAILABLE_MESSAGE_REASONS: ReadonlySet<string> = new Set([
  'chat_disabled',
  'daily_token_budget_exhausted',
  // Pre-registered for server-side hourly token budget enforcement.
  'hourly_token_budget_exhausted',
  'model_armor_unavailable',
  'classifier_unavailable',
]);

/**
 * Reports whether `turn.error` carries the operator-configured
 * `chat.unavailable_message`.
 *
 * Returns `false` when `isRetryable` is `true` or `undefined` (live SSE frames
 * are normalized to a boolean by `applyTerminal`), or when `terminalReason` is
 * outside the allowlist. Callers guard `turn.status === 'error' && turn.error`.
 */
export function isUnavailableMessageError(
  turn: Pick<ChatTurn, 'terminalReason' | 'isRetryable'>,
): boolean {
  return (
    turn.isRetryable === false &&
    turn.terminalReason !== undefined &&
    UNAVAILABLE_MESSAGE_REASONS.has(turn.terminalReason)
  );
}

/** Identifies the HTTP 400 body the agent returns for an unverifiable transcript. */
const TRANSCRIPT_INVALID_REASON = 'transcript_invalid';

/** Lowest HTTP client-error status, the start of the 4xx range. */
const HTTP_CLIENT_ERROR_MIN = 400;

/** Lowest HTTP server-error status, the end of the client-error range. */
const HTTP_SERVER_ERROR_MIN = 500;

/**
 * Client-error statuses that can succeed when sent again: a request that timed
 * out at the server (408) or was rate limited (429).
 */
const HTTP_RETRYABLE_CLIENT_ERRORS: ReadonlySet<number> = new Set([408, 429]);

/** HTTP status Cloud Armor returns when a chat POST requires reCAPTCHA verification. */
const HTTP_FORBIDDEN = 403;

/** Request header carrying the checkbox reCAPTCHA action token to Cloud Armor. */
const RECAPTCHA_TOKEN_HEADER = 'X-Recaptcha-Token';

/**
 * Records the places, variables, and date range of one data query or chart, in
 * the agent's snake_case wire format. The `places`, `parent_place`, and
 * `variables` dicts map each DCID to its display name. It is kept in wire
 * format, rather than mapped to camelCase, because it is covered by the turn's
 * signature and is sent back to the agent unchanged.
 */
export interface QueryScope {
  places: Record<string, string>;
  parent_place: Record<string, string> | null;
  child_place_type: string | null;
  variables: Record<string, string>;
  date_range: [string, string] | null;
}

/** Holds the query scopes (places, variables, and date ranges) from a turn, in wire format. */
export interface ConversationStateSlots {
  scopes: QueryScope[];
}

/** Accumulated UI state for one user message and its streamed response. */
export interface ChatTurn {
  userMessage: string;
  status: TurnStatus;
  toolCalls: ToolCallEvent[];
  thoughts: ThoughtEvent[];
  /**
   * The answer's prose: the text blocks joined by blank lines, which is the
   * string the agent signs. Chart blocks are not part of it.
   */
  text: string;
  /** The answer's text and chart blocks in emission order. */
  blocks: AnswerBlock[];
  /**
   * The answer's title, written by the agent to label the data the answer
   * presents. Only an answer with data has one; it arrives before the first
   * block.
   */
  title?: string;
  provenance: ProvenanceItem[];
  /** Holds self-contained follow-up questions emitted by the agent after the terminal event. */
  followUps?: string[];
  error?: string;
  /**
   * Set on an error turn unless the failure is identified as permanent; every
   * other failure can be retried by sending the same question again.
   */
  isRetryable?: boolean;
  /** Holds the refusal notice message when `status === "refused"`. */
  refusalMessage?: string;
  /**
   * Set when the user aborts the turn via Stop. Drives the "Stopped per your
   * request" note in place of the (now-irrelevant) reasoning/answer chrome.
   */
  stopped?: boolean;
  /**
   * Set when the agent ran out of research steps before it was finished, so the
   * answer is built on less data than it meant to gather. Not an error: the
   * answer still arrives with citations and charts, which is exactly why it
   * needs saying out loud.
   */
  truncated?: boolean;
  /**
   * Whether the agent found data for the answer, from `data_status.has_data`.
   * Undefined until the agent reports it. It selects the card header's label;
   * when false, the answer offers no PDF export and the suggested questions
   * are labeled as alternatives rather than follow-ups.
   */
  hasData?: boolean;
  /** Holds the key sent with the turn's request, which the agent signs into the turn. */
  idempotencyKey?: string;
  /**
   * Counts the conversation's signed turns from 0. Set, with `hmac`, from the
   * terminal event, and cleared when the turn leaves the signed window.
   */
  turnIndex?: number;
  /** Holds the agent's signature over the turn; only signed turns are sent as context. */
  hmac?: string;
  /** Holds the scopes the agent extracted from the turn's tool calls. */
  stateSlots?: ConversationStateSlots;
  /**
   * Holds the agent's summary of the turns compacted out of the window. Only
   * the latest signed turn keeps it, since it covers the whole window.
   */
  compactedSummary?: string | null;
  /**
   * Holds the conversation ID the agent signed the window under. Only the
   * latest signed turn keeps it, since it covers the whole window.
   */
  conversationId?: string;
  /** Holds the non-empty machine-readable reason reported by the `terminal` event. */
  terminalReason?: string;
  /** Client-observed submission timestamp and monotonic elapsed milestones for this turn. */
  clientTimings?: ClientTurnTimings;
  serverReport?: ServerDebugReport;
  rawServerReport?: Readonly<Record<string, unknown>>;
}

/** Identifies the terminal state of a turn as reported by its `terminal` event. */
type TerminalState = 'complete' | 'error' | 'refused' | 'canceled';

/**
 * Represents the payload of a `content` event, which carries one content field
 * per frame.
 */
interface ContentPayload {
  block?: RawAnswerBlock;
  /** The answer's title, sent once before its first block. */
  title?: string;
  tool_call?: ToolCallEvent;
  sources?: ProvenanceItem[];
  /**
   * Reports the completeness of the data behind the answer: `truncated`
   * raises the truncation warning, and `has_data` selects the card header's
   * label and, when false, removes PDF export and labels the suggestions as
   * alternative questions. Together they select the header for a search that
   * ended before finding data.
   */
  data_status?: { truncated?: boolean; has_data?: boolean };
}

/** Identifies one turn of the signed window listed in a `terminal` event. */
interface SignedWindowEntry {
  turn_index: number;
  idempotency_key: string;
  hmac: string;
}

/**
 * Represents the payload of a `terminal` event. An `error` event carries a
 * user-safe `error` message, a machine-readable `reason` (for example,
 * `mcp_timeout`), and `is_retryable`, which is false only when the failure is
 * identified as permanent. A `refused` event carries a `reason` (for example, `adversarial`,
 * `off_domain`, or `safety_blocked`) and a user-facing `message` with no
 * `error`. A `complete` event for a signed turn also carries the turn's
 * `turn_index`, `hmac`, and `state_slots`, the window's `compacted_summary`
 * and `conversation_id`, and `window`, which lists every turn the next
 * request must send with its current signature.
 */
interface TerminalPayload {
  state: TerminalState;
  error?: string;
  reason?: string;
  is_retryable?: boolean;
  message?: string;
  idempotency_key: string;
  turn_index?: number;
  hmac?: string;
  state_slots?: ConversationStateSlots;
  compacted_summary?: string | null;
  conversation_id?: string;
  window?: SignedWindowEntry[];
}

/** Represents the wire format of one signed turn sent back to the agent as context. */
export interface WireTurn {
  turn_index: number;
  idempotency_key: string;
  user_query: string;
  model_response: string;
  state_slots: ConversationStateSlots;
  hmac: string;
}

/** Represents one decoded event from `/agent/chat/stream`, discriminated by its `event:` name. */
export type ChatStreamEvent =
  | {
      event: 'status';
      data: {
        phase: 'classify' | 'discovery' | 'processing' | 'synthesis';
        message?: string;
      };
    }
  | {
      event: 'thought';
      data: {
        thought: string;
        phase?: ThoughtEvent['phase'];
        round?: number;
      };
    }
  | { event: 'content'; data: ContentPayload }
  | { event: 'terminal'; data: TerminalPayload }
  | { event: 'follow_ups'; data: { follow_up_questions: string[] } }
  | { event: 'heartbeat'; data: Record<string, never> }
  | { event: 'debug_report'; data: Record<string, unknown> };

const CHAT_STREAM_EVENTS: ReadonlySet<string> = new Set<
  ChatStreamEvent['event']
>([
  'status',
  'thought',
  'content',
  'terminal',
  'follow_ups',
  'heartbeat',
  'debug_report',
]);

const newTurn = (
  userMessage: string,
  idempotencyKey: string,
  submittedAt: string,
): ChatTurn => ({
  userMessage,
  status: 'idle',
  toolCalls: [],
  thoughts: [],
  text: '',
  blocks: [],
  provenance: [],
  idempotencyKey,
  clientTimings: { submittedAt },
});

/** The separator between text blocks in the signed answer text. */
const TEXT_BLOCK_SEPARATOR = '\n\n';

/** Represents a turn that carries everything needed to send it back as signed context. */
type SignedTurn = ChatTurn & {
  idempotencyKey: string;
  turnIndex: number;
  hmac: string;
  stateSlots: ConversationStateSlots;
};

/** Reports whether a turn is a completed turn the agent signed. */
function isSignedTurn(turn: ChatTurn): turn is SignedTurn {
  return (
    turn.status === 'done' &&
    !turn.stopped &&
    Boolean(turn.hmac) &&
    turn.idempotencyKey !== undefined &&
    turn.turnIndex !== undefined &&
    turn.stateSlots !== undefined
  );
}

/**
 * Labels every answer's citations so one number means one citation
 * thread-wide.
 *
 * A citation keeps the number it was first given, keyed by
 * {@link getCitationKey}; anything new, including one source cited for another
 * variable, takes the next free one. Returns one array per turn, parallel to
 * that turn's `provenance`.
 *
 * A turn that renders no answer (stopped, or with no answer text, such as
 * one that errored before any text) takes no numbers, matching the condition
 * `TurnView` renders `AnswerPanel` on. Numbering one would retire `[1]` and
 * `[2]` to a turn with no Citations list, and the next answer would open at
 * `[3]`.
 */
export function assignCitationNumbers(turns: ChatTurn[]): number[][] {
  const assigned = new Map<string, number>();
  let next = 1;
  return turns.map((turn) => {
    if (!hasAnswer(turn) || turn.stopped) {
      return [];
    }
    return turn.provenance.map((source) => {
      const key = getCitationKey(source);
      const existing = assigned.get(key);
      if (existing !== undefined) return existing;
      assigned.set(key, next);
      return next++;
    });
  });
}

/**
 * Builds the transcript fields of a request from the signed turns. The query
 * and answer are sent exactly as stored, because the agent verifies them
 * against the turn's signature.
 */
export function transcriptRequestFields(turns: ChatTurn[]): {
  turns: WireTurn[];
  compacted_summary: string | null;
  conversation_id: string | null;
} {
  const signed = turns.filter(isSignedTurn);
  return {
    turns: signed.map((turn) => ({
      turn_index: turn.turnIndex,
      idempotency_key: turn.idempotencyKey,
      user_query: turn.userMessage,
      model_response: turn.text,
      state_slots: turn.stateSlots,
      hmac: turn.hmac,
    })),
    compacted_summary: signed.at(-1)?.compactedSummary ?? null,
    conversation_id: signed.at(-1)?.conversationId ?? null,
  };
}

/** Returns the turn without its signature, so it is no longer sent as context. */
function withoutSignature(turn: ChatTurn): ChatTurn {
  return turn.hmac === undefined
    ? turn
    : {
        ...turn,
        hmac: undefined,
        turnIndex: undefined,
        stateSlots: undefined,
        compactedSummary: undefined,
        conversationId: undefined,
      };
}

/**
 * Applies the signed window of a `complete` terminal event to every turn.
 *
 * The turn with `idempotencyKey` receives its signature, state slots, and the
 * window's summary and conversation ID, which every other turn drops so that
 * each is stored once.
 * Compaction re-signs the whole window, so each other signed turn takes the
 * signature the window lists for its idempotency key, and a turn the window
 * no longer lists, because it was compacted into the summary, loses its
 * signature.
 */
export function applySignedWindow(
  turns: ChatTurn[],
  idempotencyKey: string,
  terminal: TerminalPayload,
): ChatTurn[] {
  const { window, hmac, turn_index, state_slots } = terminal;
  if (!window || !hmac || turn_index === undefined || !state_slots) {
    return turns;
  }
  const signatures = new Map(
    window.map((entry) => [entry.idempotency_key, entry]),
  );
  return turns.map((turn) => {
    if (turn.idempotencyKey === idempotencyKey) {
      return {
        ...turn,
        turnIndex: turn_index,
        hmac,
        stateSlots: state_slots,
        compactedSummary: terminal.compacted_summary ?? null,
        conversationId: readOptionalString(terminal.conversation_id),
      };
    }
    if (turn.hmac === undefined) return turn;
    const entry =
      turn.idempotencyKey === undefined
        ? undefined
        : signatures.get(turn.idempotencyKey);
    return entry
      ? {
          ...turn,
          hmac: entry.hmac,
          turnIndex: entry.turn_index,
          compactedSummary: undefined,
          conversationId: undefined,
        }
      : withoutSignature(turn);
  });
}

/** Reports whether an error response is the agent rejecting the transcript. */
async function isTranscriptRejection(resp: Response): Promise<boolean> {
  if (resp.status !== 400) return false;
  try {
    const body: unknown = await resp.json();
    if (typeof body !== 'object' || body === null) return false;
    const detail: unknown = (body as { detail?: unknown }).detail;
    return (
      typeof detail === 'object' &&
      detail !== null &&
      (detail as { reason?: unknown }).reason === TRANSCRIPT_INVALID_REASON
    );
  } catch {
    return false;
  }
}

/** Returns a fresh idempotency key for one submission. */
function newIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) {
    return crypto.randomUUID();
  }
  // `crypto.randomUUID` exists only in secure contexts (HTTPS or localhost),
  // so a deployment served over plain HTTP lands here, as do old browsers.
  const random = Math.random()
    .toString(FALLBACK_KEY_RADIX)
    .slice(2, 2 + FALLBACK_KEY_RANDOM_CHARS);
  return `k_${Date.now()}_${random}`;
}

/**
 * Decodes one SSE frame (the lines between two blank lines). Returns null for
 * frames that carry no known event, such as comments, unknown event names,
 * malformed JSON, or JSON values that are not objects, so the caller can skip
 * them without interrupting the stream.
 */
function decodeFrame(frame: string): ChatStreamEvent | null {
  let event = 'message';
  const dataLines: string[] = [];
  for (const line of frame.split('\n')) {
    // Only `event:` and `data:` lines are used. Other lines, such as `id:`
    // fields and `:` comments, are ignored.
    if (line.startsWith(SSE_EVENT_NAME_PREFIX)) {
      event = line.slice(SSE_EVENT_NAME_PREFIX.length).trim();
    } else if (line.startsWith(SSE_EVENT_DATA_PREFIX)) {
      dataLines.push(line.slice(SSE_EVENT_DATA_PREFIX.length).trimStart());
    }
  }
  if (!CHAT_STREAM_EVENTS.has(event) || dataLines.length === 0) return null;
  let data: unknown;
  try {
    data = JSON.parse(dataLines.join('\n'));
  } catch {
    data = undefined;
  }
  // Every event's payload is an object; the reducer reads fields off it.
  if (typeof data !== 'object' || data === null || Array.isArray(data)) {
    console.warn('Skipping malformed SSE payload:', dataLines.join('\n'));
    return null;
  }
  return { event, data } as ChatStreamEvent;
}

/** Converts CRLF and CR line endings to LF. */
function normalizeLineEndings(text: string): string {
  return text.replace(/\r\n?/g, '\n');
}

/**
 * Parses the SSE byte stream into typed events.
 *
 * Normalizes CRLF and CR line endings (the agent sends CRLF), splits on the
 * blank-line frame boundary, and decodes each frame's `event:` name and
 * `data:` payload.
 *
 * Each chunk is normalized and searched for frame boundaries once, when it
 * arrives, so the work done stays proportional to the size of the stream. A
 * `tool_call` frame carries a full MCP result and can span many chunks;
 * rescanning the whole buffer on every chunk would make parsing it
 * quadratic.
 */
export async function* parseSseStream(
  reader: ReadableStreamDefaultReader<Uint8Array>,
): AsyncGenerator<ChatStreamEvent, void, unknown> {
  const decoder = new TextDecoder();
  let buffer = '';
  // Set when a chunk ends in CR, which is held back until the next chunk
  // shows whether it is the first half of a CRLF pair.
  let pendingCr = false;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      let chunk = decoder.decode(value, { stream: true });
      if (pendingCr) chunk = `\r${chunk}`;
      pendingCr = chunk.endsWith('\r');
      if (pendingCr) chunk = chunk.slice(0, -1);
      // A separator that straddles the previous chunk and this one starts in
      // the last character of the existing buffer, so the search starts
      // there.
      let searchFrom = Math.max(
        0,
        buffer.length - (SSE_EVENT_SEPARATOR.length - 1),
      );
      buffer += normalizeLineEndings(chunk);
      let separatorIndex = buffer.indexOf(SSE_EVENT_SEPARATOR, searchFrom);
      while (separatorIndex >= 0) {
        const frame = buffer.slice(0, separatorIndex);
        buffer = buffer.slice(separatorIndex + SSE_EVENT_SEPARATOR.length);
        searchFrom = 0;
        const event = decodeFrame(frame);
        if (event) yield event;
        separatorIndex = buffer.indexOf(SSE_EVENT_SEPARATOR, searchFrom);
      }
    }
  } finally {
    // This block runs even when the caller stops reading early. It cancels
    // the download and releases the stream. If the stream has already
    // failed, `cancel` returns a rejected promise, which is ignored.
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

/** Outcome of posting a chat request with single-retry reCAPTCHA fallback. */
type PostChatResult =
  | { status: 'response'; resp: Response }
  | { status: 'canceled' }
  | { status: 'verification_failed' }
  | { status: 'aborted' };

/** Inputs for {@link postWithRecaptchaRetry}. */
interface PostWithRecaptchaRetryParams {
  endpoint: string;
  body: string;
  signal: AbortSignal;
  getActiveToken: () => string | null;
  clearToken: () => void;
  requestVerification: (
    checkboxSiteKey: string,
  ) => Promise<VerificationOutcome>;
}

/** Cancels an unused response body so its underlying connection can release. */
function cancelResponseBody(resp: Response): void {
  if (typeof resp.body?.cancel === 'function') {
    void resp.body.cancel().catch(() => undefined);
  }
}

/**
 * Posts a chat request with any cached checkbox reCAPTCHA token. On HTTP 403
 * when a checkbox site key is configured, evicts any stale token, prompts for
 * interactive verification, and retries the identical payload once.
 */
async function postWithRecaptchaRetry({
  endpoint,
  body,
  signal,
  getActiveToken,
  clearToken,
  requestVerification,
}: PostWithRecaptchaRetryParams): Promise<PostChatResult> {
  const post = (actionToken: string | null): Promise<Response> => {
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
    };
    if (actionToken !== null) {
      headers[RECAPTCHA_TOKEN_HEADER] = actionToken;
    }
    return fetch(endpoint, {
      method: 'POST',
      headers,
      body,
      signal,
    });
  };

  const initialResp = await post(getActiveToken());
  if (signal.aborted) return { status: 'aborted' };
  if (initialResp.status !== HTTP_FORBIDDEN) {
    return { status: 'response', resp: initialResp };
  }

  clearToken();
  const { recaptchaCheckboxSiteKey } = getRuntimeConfig();
  if (recaptchaCheckboxSiteKey === '') {
    return { status: 'response', resp: initialResp };
  }

  cancelResponseBody(initialResp);
  const outcome = await requestVerification(recaptchaCheckboxSiteKey);
  if (signal.aborted || outcome.status === 'aborted') {
    return { status: 'aborted' };
  }
  if (outcome.status === 'canceled') {
    return { status: 'canceled' };
  }

  const retryResp = await post(outcome.token);
  if (signal.aborted) return { status: 'aborted' };
  if (retryResp.status === HTTP_FORBIDDEN) {
    // Evict a token rejected on retry instead of looping into another modal
    // prompt for the same turn; a manual retry opens a fresh challenge.
    clearToken();
    cancelResponseBody(retryResp);
    return { status: 'verification_failed' };
  }
  return { status: 'response', resp: retryResp };
}

/** Identifies the open request: its abort handle, its turn's key, and its start timestamp. */
interface InFlightRequest {
  controller: AbortController;
  idempotencyKey: string;
  submittedPerfMs: number;
}

/** Public surface of {@link useSseChat}. */
export interface UseSseChatResult {
  isStreaming: boolean;
  error: string | null;
  send: (message: string) => Promise<void>;
  stop: () => void;
  verificationModal: VerificationModalState;
  completeVerification: (token: string) => void;
  cancelVerification: () => void;
}

/**
 * Configures {@link useSseChat}. This is a controlled hook: turns live in the
 * parent (`ChatSessionProvider`), which empties them for "New chat"; this hook
 * reads and writes whichever turns array it is given.
 */
export interface UseSseChatProps {
  endpoint?: string;
  turns: ChatTurn[];
  setTurns: (updater: (prev: ChatTurn[]) => ChatTurn[]) => void;
}

/**
 * Streams a chat message to the agent and reduces the SSE events into the
 * controlled `turns` array as they arrive.
 */
export function useSseChat(props: UseSseChatProps): UseSseChatResult {
  const {
    endpoint = withBaseUrl('/agent/chat/stream'),
    turns,
    setTurns,
  } = props;
  const [isStreaming, setIsStreaming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inFlightRef = useRef<InFlightRequest | null>(null);
  const {
    verificationModal,
    getActiveToken,
    clearToken,
    requestVerification,
    abortVerification,
    completeVerification,
    cancelVerification,
  } = useRecaptchaVerification();

  // Abort any in-flight HTTP stream on unmount.
  useEffect(() => {
    return () => {
      const inFlight = inFlightRef.current;
      inFlightRef.current = null;
      inFlight?.controller.abort();
    };
  }, []);

  // Settles the open request now; once aborted, it writes nothing more.
  const stop = useCallback(() => {
    const inFlight = inFlightRef.current;
    inFlightRef.current = null;
    abortVerification();
    setIsStreaming(false);
    setError(null);
    if (!inFlight) return;
    const totalMs = computeElapsedMs(inFlight.submittedPerfMs);
    inFlight.controller.abort();
    setTurns((prev) =>
      prev.map((turn) => {
        if (turn.idempotencyKey !== inFlight.idempotencyKey) return turn;
        const settled: ChatTurn = SETTLED_STATUSES.has(turn.status)
          ? turn
          : { ...turn, status: 'done', stopped: true };
        return recordTimingMilestone(settled, 'totalMs', totalMs);
      }),
    );
  }, [setTurns, abortVerification]);

  const send = useCallback(
    async (message: string) => {
      // One stream at a time: a follow-up click or double-submit while a
      // response is streaming would open a second SSE connection and corrupt
      // the turns array. Empty/whitespace-only input is rejected upstream by
      // the prompt component (see data_agent.tsx handleSend), so we don't
      // re-validate the message text here.
      if (isStreaming || inFlightRef.current) return;
      const idempotencyKey = newIdempotencyKey();
      const submittedAt = new Date().toISOString();
      const submittedPerfMs = performance.now();
      setTurns((prev) => [
        ...prev,
        newTurn(message, idempotencyKey, submittedAt),
      ]);
      setIsStreaming(true);
      setError(null);

      // Context sent to the agent excludes the current turn and is limited to
      // the turns the agent signed: a stopped, errored, or unsigned turn is
      // left out, and the agent rejects any change to a signed one.
      const transcript = transcriptRequestFields(turns);

      const controller = new AbortController();
      inFlightRef.current = { controller, idempotencyKey, submittedPerfMs };

      // Applies a mutation to this request's turn, found by its key.
      const patch = (mutate: (turn: ChatTurn) => ChatTurn) =>
        setTurns((prev) =>
          prev.map((turn) =>
            turn.idempotencyKey === idempotencyKey ? mutate(turn) : turn,
          ),
        );

      // Holds the terminal event payload once it arrives. If an error or abort
      // occurs after that point while follow-up questions are streaming, the
      // turn keeps the state set by its terminal event.
      let terminal: TerminalPayload | null = null;
      // Tracks whether the HTTP response headers have arrived. Any network
      // error after this point is reported as an interrupted stream.
      let streamStarted = false;
      const requestDebug =
        typeof window !== 'undefined' &&
        isDebugUrlEnabled(window.location.search);
      const requestBody = JSON.stringify({
        message,
        ...transcript,
        idempotency_key: idempotencyKey,
        ...(requestDebug ? { debug: true } : {}),
      });

      try {
        const postResult = await postWithRecaptchaRetry({
          endpoint,
          body: requestBody,
          signal: controller.signal,
          getActiveToken,
          clearToken,
          requestVerification,
        });
        if (postResult.status === 'aborted') return;
        if (postResult.status !== 'response') {
          const errText =
            postResult.status === 'canceled'
              ? VERIFICATION_CANCELED_ERROR
              : VERIFICATION_FAILED_ERROR;
          patch((turn) => ({
            ...turn,
            status: 'error',
            error: errText,
            isRetryable: true,
          }));
          setError(errText);
          return;
        }
        const { resp } = postResult;

        const headersReceivedMs = computeElapsedMs(submittedPerfMs);
        patch((turn) =>
          recordTimingMilestone(turn, 'headersReceivedMs', headersReceivedMs),
        );
        const rejected = await isTranscriptRejection(resp);
        if (controller.signal.aborted) return;
        if (rejected) {
          // The signatures no longer verify, as after a key rotation or an
          // agent restart without a shared key. Clearing them lets the user
          // continue without earlier context instead of failing every turn.
          setTurns((prev) =>
            prev.map((turn) =>
              turn.idempotencyKey === idempotencyKey
                ? {
                    ...turn,
                    status: 'error',
                    error: TRANSCRIPT_REJECTED_ERROR,
                    isRetryable: true,
                  }
                : withoutSignature(turn),
            ),
          );
          setError(TRANSCRIPT_REJECTED_ERROR);
          return;
        }
        if (!resp.ok || !resp.body) {
          // Only a 4xx other than 408 and 429 rejects the request itself, so
          // sending it again fails the same way; any other response is
          // retryable.
          const isRejected =
            resp.status >= HTTP_CLIENT_ERROR_MIN &&
            resp.status < HTTP_SERVER_ERROR_MIN &&
            !HTTP_RETRYABLE_CLIENT_ERRORS.has(resp.status);
          const isRetryable = !isRejected;
          const errText = isRetryable
            ? HIGH_TRAFFIC_ERROR
            : formatHttpError(resp.status, resp.statusText);
          patch((turn) => ({
            ...turn,
            status: 'error',
            error: errText,
            isRetryable,
          }));
          setError(errText);
          return;
        }

        streamStarted = true;
        const reader = resp.body.getReader();
        for await (const evt of parseSseStream(reader)) {
          if (controller.signal.aborted) return;
          // Heartbeat frames carry no state changes, so skipping them avoids
          // an unnecessary re-render.
          if (evt.event === 'heartbeat') continue;
          const eventElapsedMs = computeElapsedMs(submittedPerfMs);
          patch((turn) =>
            recordStreamEventTiming(
              turn,
              applyEvent(turn, evt),
              evt,
              eventElapsedMs,
            ),
          );
          if (evt.event === 'terminal') {
            const payload = evt.data;
            terminal = payload;
            if (payload.state === 'complete') {
              setTurns((prev) =>
                applySignedWindow(prev, idempotencyKey, payload),
              );
            } else if (payload.state !== 'refused') {
              setError(terminalError(payload));
            }
          }
        }
        // A turn is finished only once its terminal event arrives. A stream
        // that ends without one was cut off, however much text it delivered.
        if (!terminal && !controller.signal.aborted) {
          patch((turn) => ({
            ...turn,
            status: 'error',
            error: INTERRUPTED_TURN_ERROR,
            isRetryable: true,
          }));
          setError(INTERRUPTED_TURN_ERROR);
        }
      } catch (e) {
        // Its terminal event, or Stop, has already settled the turn.
        if (terminal || controller.signal.aborted) return;
        // Before the response starts, report the browser's fetch error; once
        // the stream has started, report the fixed interrupted-stream error
        // because browser stream error messages vary across engines.
        const msg = streamStarted
          ? INTERRUPTED_TURN_ERROR
          : e instanceof Error
            ? e.message
            : String(e);
        patch((turn) => ({
          ...turn,
          status: 'error',
          error: msg,
          isRetryable: true,
        }));
        setError(msg);
      } finally {
        if (!controller.signal.aborted) {
          const totalMs = computeElapsedMs(submittedPerfMs);
          patch((turn) => recordTimingMilestone(turn, 'totalMs', totalMs));
          inFlightRef.current = null;
          setIsStreaming(false);
        }
      }
    },
    [
      endpoint,
      turns,
      setTurns,
      isStreaming,
      getActiveToken,
      clearToken,
      requestVerification,
    ],
  );

  return {
    isStreaming,
    error,
    send,
    stop,
    verificationModal,
    completeVerification,
    cancelVerification,
  };
}

/** Returns the message shown for a terminal event that ends the turn in `error`. */
function terminalError(terminal: TerminalPayload): string {
  if (terminal.error) return terminal.error;
  if (terminal.state === 'canceled') {
    return CANCELED_TURN_ERROR;
  }
  return DEFAULT_TURN_ERROR;
}

/**
 * Applies a `terminal` event to the turn state. A `refused` event settles the
 * turn with a notice message and no `error`, because a refusal is a normal
 * terminal outcome rather than a request failure.
 */
function applyTerminal(turn: ChatTurn, terminal: TerminalPayload): ChatTurn {
  const reasonPatch = terminal.reason
    ? { terminalReason: terminal.reason }
    : {};
  if (terminal.state === 'complete') {
    return { ...turn, ...reasonPatch, status: 'done' };
  }
  if (terminal.state === 'refused') {
    return {
      ...turn,
      ...reasonPatch,
      status: 'refused',
      refusalMessage: terminal.message || DEFAULT_REFUSAL_MESSAGE,
    };
  }
  return {
    ...turn,
    ...reasonPatch,
    status: 'error',
    error: terminalError(terminal),
    isRetryable:
      terminal.state === 'canceled' || terminal.is_retryable === true,
  };
}

/**
 * Appends one answer block to the turn at position `blocks.length`. A text
 * block also extends `text`, the signed answer, with the same separator the
 * agent joins its text blocks by, so the two stay byte for byte equal.
 * Malformed blocks are ignored: unrecognized types, empty text blocks, and
 * chart blocks whose kind is not one the agent emits or whose variables are
 * missing or not all non-empty strings. A text block keeps a well-formed
 * `data_gaps` as `dataGaps`.
 */
function applyBlock(turn: ChatTurn, raw: RawAnswerBlock): ChatTurn {
  const blocks = turn.blocks;
  const index = blocks.length;
  if (raw.type === 'chart') {
    if (
      typeof raw.chart !== 'object' ||
      raw.chart === null ||
      !CHART_VIZ_TYPES.has(raw.chart.viz_type) ||
      !Array.isArray(raw.chart.variable_dcids) ||
      raw.chart.variable_dcids.length === 0 ||
      !raw.chart.variable_dcids.every(
        (dcid: unknown) => typeof dcid === 'string' && dcid.length > 0,
      )
    ) {
      console.warn('Ignoring a malformed chart block.');
      return turn;
    }
    const block: AnswerBlock = {
      index,
      type: 'chart',
      chart: mapRawChartItem(raw.chart),
      ...(raw.standalone === true ? { standalone: true } : {}),
    };
    return { ...turn, blocks: [...blocks, block] };
  }
  if (
    raw.type !== 'text' ||
    typeof raw.markdown !== 'string' ||
    raw.markdown.length === 0
  ) {
    console.warn('Ignoring a malformed or empty answer block.');
    return turn;
  }
  const dataGaps = readDataGaps(raw.data_gaps);
  const block: AnswerBlock = {
    index,
    type: 'text',
    markdown: raw.markdown,
    ...(dataGaps === undefined ? {} : { dataGaps }),
  };
  const text = turn.text
    ? turn.text + TEXT_BLOCK_SEPARATOR + raw.markdown
    : raw.markdown;
  return { ...turn, blocks: [...blocks, block], text };
}

/** Applies one `content` payload to the turn state. */
function applyContent(turn: ChatTurn, content: ContentPayload): ChatTurn {
  let next = turn;
  if (content.block && typeof content.block === 'object') {
    next = applyBlock(next, content.block);
  }
  if (typeof content.title === 'string' && content.title.trim()) {
    next = { ...next, title: content.title.trim() };
  }
  if (content.tool_call) {
    next = { ...next, toolCalls: [...next.toolCalls, content.tool_call] };
  }
  if (Array.isArray(content.sources)) {
    // Keyed by the whole citation, not the URL: the server lists one source
    // once per variable, and `[n]` in the answer is position n of this list.
    const seen = new Set(next.provenance.map(getCitationKey));
    const merged = [...next.provenance];
    for (const source of content.sources) {
      if (!source || !source.url) continue;
      const key = getCitationKey(source);
      if (!seen.has(key)) {
        merged.push(source);
        seen.add(key);
      }
    }
    next = { ...next, provenance: merged };
  }
  // Sticky: once a turn is known to be truncated it stays truncated, so a later
  // event without data_status cannot quietly clear the warning.
  if (content.data_status?.truncated) {
    next = { ...next, truncated: true };
  }
  if (typeof content.data_status?.has_data === 'boolean') {
    next = { ...next, hasData: content.data_status.has_data };
  }
  return next;
}

/** Applies one typed SSE event to the turn state. */
export function applyEvent(turn: ChatTurn, evt: ChatStreamEvent): ChatTurn {
  switch (evt.event) {
    case 'status':
      if (
        evt.data.phase === 'classify' ||
        evt.data.phase === 'discovery' ||
        evt.data.phase === 'processing' ||
        evt.data.phase === 'synthesis'
      ) {
        return { ...turn, status: evt.data.phase };
      }
      return turn;
    case 'thought': {
      const round =
        typeof evt.data.round === 'number' && Number.isFinite(evt.data.round)
          ? evt.data.round
          : undefined;
      return {
        ...turn,
        thoughts: [
          ...turn.thoughts,
          {
            text: evt.data.thought,
            phase: evt.data.phase ?? 'synthesis',
            ...(round !== undefined ? { round } : {}),
          },
        ],
      };
    }
    case 'content':
      return applyContent(turn, evt.data);
    case 'terminal':
      return applyTerminal(turn, evt.data);
    case 'follow_ups':
      return Array.isArray(evt.data.follow_up_questions)
        ? { ...turn, followUps: evt.data.follow_up_questions }
        : turn;
    case 'heartbeat':
      return turn;
    case 'debug_report': {
      const parsed = parseServerDebugReport(evt.data);
      if (parsed !== null) {
        return {
          ...turn,
          serverReport: parsed,
          rawServerReport: evt.data,
        };
      }
      console.warn('Ignoring a malformed debug_report frame.');
      return turn;
    }
  }
}

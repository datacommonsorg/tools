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
 * @fileoverview User-facing copy for chat turn errors, notices, actions, and
 * reasoning progress.
 */

import type { TurnStatus } from '@/src/hooks/use_sse_chat';

/** Heading of the answer's closing list of measures Data Commons lacks. */
export const DATA_GAPS_HEADING = 'Data gaps';

/** Label of the inline button that resubmits a retryable failed turn's query. */
export const RETRY_LABEL = 'Try again';

/** Label of the button at the end of finished reasoning that collapses it. */
export const CLOSE_REASONING_LABEL = 'Close reasoning details';

/** Reasoning header label once the turn has stopped streaming. */
export const REASONING_DONE_LABEL = 'Reasoning details';

/**
 * Reasoning header label for each streaming phase. The server's `status`
 * events move a turn through these phases.
 */
export const REASONING_PHASE_LABELS: Partial<Record<TurnStatus, string>> = {
  classify: 'Understanding your question',
  discovery: 'Querying data tools',
  processing: 'Analyzing data',
  synthesis: 'Synthesizing answer',
};

/** Reasoning header label while streaming in a status with no phase label. */
export const REASONING_DEFAULT_PHASE_LABEL = 'Thinking';

/** Reasoning header label while paused awaiting reCAPTCHA verification. */
export const REASONING_VERIFYING_LABEL = 'Verifying…';

/** Reasoning body shown while paused awaiting reCAPTCHA verification. */
export const REASONING_PLACEHOLDER_VERIFYING = 'Waiting for security check…';

/** Reasoning body shown during classification, before any thought arrives. */
export const REASONING_PLACEHOLDER_CLASSIFY = 'Reviewing your question…';

/** Reasoning body shown while later phases stream with no thoughts. */
export const REASONING_PLACEHOLDER_STREAMING =
  'Searching Data Commons for relevant indicators and observations…';

/** Reasoning body shown for a finished data turn that emitted no thoughts. */
export const REASONING_PLACEHOLDER_DONE =
  'Analyzed the query and retrieved relevant data from Data Commons.';

/**
 * Error message shown when an upstream response other than a permanent HTTP
 * 4xx (for example, 408, 429, or 5xx) prevents the chat stream from opening.
 */
export const HIGH_TRAFFIC_ERROR =
  'Data Commons is experiencing unusually high traffic right now.';

/**
 * Error message shown when an open chat stream ends without a terminal event
 * because the connection dropped mid-turn.
 */
export const INTERRUPTED_TURN_ERROR =
  'The connection was interrupted before Data Commons could finish the answer.';

/**
 * Error message shown when the agent rejects the signed conversation history,
 * for example after its signing key changed, and clears earlier signatures.
 */
export const TRANSCRIPT_REJECTED_ERROR =
  'Data Commons started a fresh conversation because earlier messages could not be loaded. Restate any details from previous turns if needed.';

/** Error message shown when a terminal frame settles in `canceled` without an error string. */
export const CANCELED_TURN_ERROR =
  'This answer was canceled before Data Commons finished.';

/** Fallback error message shown when an `error` terminal frame omits `error`. */
export const DEFAULT_TURN_ERROR =
  'Data Commons ran into an unexpected problem.';

/**
 * Error message shown when the user dismisses the reCAPTCHA verification modal
 * before completing the security check for a pending chat turn.
 */
export const VERIFICATION_CANCELED_ERROR =
  'Verification was canceled before Data Commons could send your question.';

/**
 * Error message shown when a chat submission is still rejected with HTTP 403
 * after completing the reCAPTCHA checkbox check.
 */
export const VERIFICATION_FAILED_ERROR =
  'Security verification could not be completed.';

/** Heading of the fallback reCAPTCHA checkbox verification dialog. */
export const RECAPTCHA_MODAL_TITLE = 'Quick security check';

/** Supporting copy explaining why the reCAPTCHA verification dialog opened. */
export const RECAPTCHA_MODAL_DESCRIPTION =
  'Please complete the verification below to continue exploring Data Commons.';

/** Status label announced while the reCAPTCHA checkbox widget is loading. */
export const RECAPTCHA_MODAL_LOADING_LABEL = 'Loading security check…';

/**
 * Error message shown inside the verification dialog when `enterprise.js`
 * fails to load (for example, blocked by a content blocker or offline network).
 */
export const RECAPTCHA_MODAL_LOAD_ERROR =
  'Unable to load the security check. Disable any content blocker for this site or check your connection, then try again.';

/**
 * Error message shown inside the verification dialog if the reCAPTCHA widget
 * reports a transient error before producing a token.
 */
export const RECAPTCHA_MODAL_WIDGET_ERROR =
  'The security check ran into an error. Please try again.';

/**
 * Inline status note shown inside the verification dialog when a solved token
 * expires before submission and the user needs to check the box again.
 */
export const RECAPTCHA_MODAL_EXPIRED_NOTE =
  'Verification expired. Please complete the check again.';

/**
 * Label in the answer card's header when the agent's search finished and
 * found no matching data.
 */
export const NO_MATCHING_DATA_HEADER = 'No exact data match found';

/**
 * Question shown under an answer whose search finished and found no matching
 * data. The {@link SUGGEST_DATASET_LINK_LABEL} link follows it.
 */
export const SUGGEST_DATASET_PROMPT =
  'Know of a public dataset to add to the Data Commons Knowledge Graph?';

/** Label of the link to the dataset intake form. */
export const SUGGEST_DATASET_LINK_LABEL = 'Suggest a dataset';

/** Address of the form for proposing a dataset to Data Commons. */
export const SUGGEST_DATASET_URL =
  'https://docs.google.com/forms/d/e/1FAIpQLScC8MMm1PXchOwBiVJv7gG08M3pEL21-4-xa6IELU0toh7iWQ/viewform';

/**
 * Label in the answer card's header when the agent's search ended early, at
 * its step or time limit, before it found data.
 */
export const SEARCH_ENDED_HEADER = 'Search ended before finding data';

/** Label in the answer card's header when the answer presents data. */
export const ANSWER_HEADER_LABEL = 'Overview of available data';

/** The facts of a turn that select the answer card's header. */
export interface AnswerHeaderFacts {
  /** Whether the agent found data; `undefined` when the turn never says. */
  hasData: boolean | undefined;
  /** Whether the agent's search ended before it finished. */
  isTruncated: boolean;
  /** Number of citations listed under the answer. */
  citationCount: number;
}

/**
 * Formats the answer card's header. An answer with data gets the data label
 * and its citation count; an answer without data gets a label saying whether
 * the search finished; a turn that never reports data, such as a clarifying
 * question, gets an empty header.
 */
export const formatAnswerHeader = ({
  hasData,
  isTruncated,
  citationCount,
}: AnswerHeaderFacts): string => {
  if (hasData === undefined) return '';
  if (!hasData) {
    return isTruncated ? SEARCH_ENDED_HEADER : NO_MATCHING_DATA_HEADER;
  }
  if (citationCount <= 0) return ANSWER_HEADER_LABEL;
  const noun = citationCount === 1 ? 'citation' : 'citations';
  return `${ANSWER_HEADER_LABEL} • ${citationCount} ${noun}`;
};

/** Fallback notice message shown when a `refused` terminal frame omits `message`. */
export const DEFAULT_REFUSAL_MESSAGE =
  'Data Commons is not able to help with that.';

/**
 * Formats the error message shown when the agent, or a proxy in front of it,
 * rejects a request with an HTTP status before the chat stream opens. The
 * status text is often empty over HTTP/2, so the status line is trimmed.
 */
export const formatHttpError = (status: number, statusText: string): string => {
  const statusLine = `HTTP ${status} ${statusText}`.trim();
  return `Data Commons ran into an error. ${statusLine}.`;
};

/** Question beside the vote buttons under a finished answer. */
export const FEEDBACK_PROMPT = 'Was this data response useful?';

/** Accessible name and tooltip of the vote that marks the answer useful. */
export const FEEDBACK_UP_LABEL = 'Useful';

/** Accessible name and tooltip of the vote that marks the answer not useful. */
export const FEEDBACK_DOWN_LABEL = 'Not useful';

/** Toast shown once an answer vote has been submitted. */
export const FEEDBACK_SUBMITTED_MESSAGE = 'Thanks for your feedback';

/** Toast shown when an answer vote could not be submitted. */
export const FEEDBACK_FAILED_MESSAGE = 'Feedback could not be sent';

/** Toast shown once a cleared answer vote has been submitted. */
export const FEEDBACK_CLEARED_MESSAGE = 'Feedback removed';

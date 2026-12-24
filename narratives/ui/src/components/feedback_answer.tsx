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
 * @fileoverview Renders the up/down vote asking whether an answer was useful.
 */

import { type ComponentType, useState } from 'react';
import {
  type IconProps,
  ThumbDownIcon,
  ThumbUpIcon,
} from '@/src/components/icons';
import { Toast } from '@/src/components/toast';
import { Tooltip } from '@/src/components/tooltip';
import {
  FEEDBACK_CLEARED_MESSAGE,
  FEEDBACK_DOWN_LABEL,
  FEEDBACK_FAILED_MESSAGE,
  FEEDBACK_PROMPT,
  FEEDBACK_SUBMITTED_MESSAGE,
  FEEDBACK_UP_LABEL,
} from '@/src/config/copy_chat';

/** A vote the reader can cast on an answer. */
export type AnswerVote = 'up' | 'down';

interface AnswerFeedbackProps {
  /**
   * Sends a vote to the feedback endpoint, or `null` when the reader clears
   * theirs. Resolves once it is stored and rejects when it could not be sent;
   * the component reports either outcome in a toast and reverts the selection
   * on failure. Left undefined, submissions resolve at once, until an endpoint
   * exists to send them to.
   */
  onSubmit?: (vote: AnswerVote | null) => Promise<void>;
}

interface VoteOption {
  vote: AnswerVote;
  label: string;
  Icon: ComponentType<IconProps>;
}

/** The toast on screen; `shownAt` keys it so a repeat vote restarts it. */
interface FeedbackToast {
  message: string;
  shownAt: number;
}

const VOTE_OPTIONS: readonly VoteOption[] = [
  { vote: 'up', label: FEEDBACK_UP_LABEL, Icon: ThumbUpIcon },
  { vote: 'down', label: FEEDBACK_DOWN_LABEL, Icon: ThumbDownIcon },
];

// A 32px circle; the `after:` overlay pads the hit area to 44px, the minimum
// touch target, without growing the visible button.
const VOTE_BUTTON_CLASSES =
  "relative w-8 h-8 flex items-center justify-center rounded-full transition-colors disabled:opacity-60 after:absolute after:-inset-1.5 after:content-['']";
const VOTE_SELECTED_CLASSES = 'bg-button-hover text-on-surface';
const VOTE_IDLE_CLASSES = 'hover:bg-button-hover text-on-surface-variant';

// ponytail: stands in until a feedback endpoint exists; pass `onSubmit` then.
const submitWithoutEndpoint = (): Promise<void> => Promise.resolve();

/**
 * Asks whether the answer was useful, with an up and a down vote. Casting a
 * vote, or clearing it by clicking the selected vote again, submits it through
 * `onSubmit` and reports the result in a toast.
 */
export function AnswerFeedback({
  onSubmit = submitWithoutEndpoint,
}: AnswerFeedbackProps) {
  const [selectedVote, setSelectedVote] = useState<AnswerVote | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [toast, setToast] = useState<FeedbackToast | null>(null);

  const submitVote = async (vote: AnswerVote | null) => {
    const previousVote = selectedVote;
    setSelectedVote(vote);
    setIsSubmitting(true);
    try {
      await onSubmit(vote);
      const message =
        vote === null ? FEEDBACK_CLEARED_MESSAGE : FEEDBACK_SUBMITTED_MESSAGE;
      setToast({ message, shownAt: Date.now() });
    } catch {
      setSelectedVote(previousVote);
      setToast({ message: FEEDBACK_FAILED_MESSAGE, shownAt: Date.now() });
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="px-2 pt-1 flex items-center justify-end m-0">
      <p className="text-on-surface-variant text-caption mr-2">
        {FEEDBACK_PROMPT}
      </p>
      {VOTE_OPTIONS.map(({ vote, label, Icon }) => {
        const isSelected = selectedVote === vote;
        return (
          <Tooltip key={vote} label={label}>
            <button
              type="button"
              aria-label={label}
              aria-pressed={isSelected}
              disabled={isSubmitting}
              onClick={() => submitVote(isSelected ? null : vote)}
              className={`${VOTE_BUTTON_CLASSES} ${
                isSelected ? VOTE_SELECTED_CLASSES : VOTE_IDLE_CLASSES
              }`}
            >
              <Icon />
            </button>
          </Tooltip>
        );
      })}
      {toast !== null && (
        <Toast
          key={toast.shownAt}
          message={toast.message}
          onDismiss={() => setToast(null)}
        />
      )}
    </div>
  );
}

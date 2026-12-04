/*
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
 * @fileoverview Renders the prompt box shared by the landing view and the chat
 * footer: an autosizing textarea with a submit (or stop) button, an elevated
 * pill that expands into a card as the text wraps, and a rotating gradient
 * ring while it holds focus.
 */

import { type RefObject, useEffect, useRef, useState } from 'react';
import { SendIcon } from '@/src/components/icons';
import { Tooltip } from '@/src/components/tooltip';
import { REDUCED_MOTION_QUERY, TOUCH_QUERY } from '@/src/config/motion';
import { useTextareaAutosize } from '@/src/hooks/use_textarea_autosize';

/** Streaming placeholder: a raised `⋅` walks across the last two dots. */
const THINKING_FRAMES = ['Thinking...', 'Thinking.⋅.', 'Thinking..⋅'];
const THINKING_FRAME_MS = 400;

interface PromptInputProps {
  value: string;
  /** Also the textarea's accessible name; replaced on screen while streaming. */
  placeholder: string;
  onValueChange: (value: string) => void;
  onSubmit: () => void;
  /** While true the textarea is locked and the button becomes a stop control. */
  isStreaming?: boolean;
  onStop?: () => void;
  /** Lets the caller focus the textarea, e.g. when a toast above it closes. */
  textareaRef?: RefObject<HTMLTextAreaElement | null>;
}

/**
 * Prompt box: a 56px pill while the text fits on one line, the expanded input
 * radius once it wraps. The focus ring is a sibling stacked in the same grid
 * cell as the content, so it overlays the box without absolute positioning.
 */
export function PromptInput({
  value,
  placeholder,
  onValueChange,
  onSubmit,
  isStreaming = false,
  onStop,
  textareaRef: externalTextareaRef,
}: PromptInputProps) {
  const formRef = useRef<HTMLFormElement>(null);
  const ownTextareaRef = useRef<HTMLTextAreaElement>(null);
  const textareaRef = externalTextareaRef ?? ownTextareaRef;
  // Focuses the textarea on mount and when a stream ends (disabling it drops
  // focus in most browsers), unless focus has left <body> and this form or
  // text is selected, which focusing would clear. Skipped on touch.
  useEffect(() => {
    if (isStreaming || window.matchMedia(TOUCH_QUERY).matches) {
      return;
    }
    if (window.getSelection()?.isCollapsed === false) {
      return;
    }
    const active = document.activeElement;
    const isFocusUnmoved =
      active === null ||
      active === document.body ||
      active === document.documentElement ||
      formRef.current?.contains(active);
    if (isFocusUnmoved) {
      textareaRef.current?.focus({ preventScroll: true });
    }
  }, [isStreaming, textareaRef]);
  const { isExpanded, isScrolling } = useTextareaAutosize(textareaRef, value);
  // The placeholder is a pseudo-element CSS cannot animate per character, so
  // a timer steps through the frames; under reduced motion it holds at the
  // first. Stopping resets to the first so the next stream starts there.
  const [frame, setFrame] = useState(0);
  useEffect(() => {
    if (!isStreaming || window.matchMedia(REDUCED_MOTION_QUERY).matches) {
      return;
    }
    const id = setInterval(
      () => setFrame((f) => (f + 1) % THINKING_FRAMES.length),
      THINKING_FRAME_MS,
    );
    return () => {
      clearInterval(id);
      setFrame(0);
    };
  }, [isStreaming]);
  const actionLabel = isStreaming ? 'Stop Response' : 'Submit';
  // The one gate for every submit path: the button, the form and Enter.
  const canSubmit = !isStreaming && value.trim().length > 0;
  const submit = () => {
    if (canSubmit) onSubmit();
  };

  return (
    <form
      ref={formRef}
      onSubmit={(e) => {
        e.preventDefault();
        submit();
      }}
      // Pill radius is exactly half the 56px min-height, not rounded-full: a
      // 9999px radius stays visually round for the whole transition and snaps
      // to rounded-input at the end.
      className={`group grid w-full max-w-prompt mx-auto bg-surface shadow-elevated motion-safe:transition-[border-radius] duration-200 ease-out ${
        isExpanded ? 'rounded-input' : 'rounded-pill'
      }`}
    >
      <span
        aria-hidden="true"
        className="glow-ring col-start-1 row-start-1 pointer-events-none opacity-0 group-focus-within:opacity-100 group-focus-within:[animation-play-state:running] motion-safe:transition-opacity duration-200 ease-linear"
      />

      {/* 8px + 40px button + 8px = the 56px pill. The button stays on the
          last row; once the text scrolls it drops to its own row. */}
      <div
        className={`col-start-1 row-start-1 flex p-2 ${
          isScrolling ? 'flex-col gap-1' : 'items-end gap-3'
        }`}
      >
        <textarea
          ref={textareaRef}
          value={value}
          onChange={(e) => onValueChange(e.target.value)}
          // The accessible name stays the prompt's own placeholder while the
          // visible one reports the stream.
          placeholder={isStreaming ? THINKING_FRAMES[frame] : placeholder}
          aria-label={placeholder}
          disabled={isStreaming}
          rows={1}
          // Caps at four lines (max-h-24); the autosize hook turns scrolling
          // on only past that cap.
          className={`bg-transparent outline-none resize-none max-h-24 overflow-y-hidden thin-scrollbar text-body-large leading-6 text-on-surface caret-theme-primary placeholder:text-placeholder disabled:placeholder:text-placeholder/50 pl-4 my-2 motion-safe:transition-[height] duration-200 ease-out ${
            isScrolling ? 'pr-4 mr-4.5' : 'flex-1'
          }`}
          onKeyDown={(e) => {
            // Shift+Enter inserts a newline; Enter mid-IME-composition commits
            // the composition rather than submitting.
            if (
              e.key === 'Enter' &&
              !e.shiftKey &&
              !e.nativeEvent.isComposing
            ) {
              e.preventDefault();
              submit();
            }
          }}
        />
        {/* One button, two jobs — so its name changes with its job. */}
        <Tooltip label={actionLabel}>
          <button
            type={isStreaming ? 'button' : 'submit'}
            onClick={isStreaming ? onStop : undefined}
            disabled={!isStreaming && !canSubmit}
            aria-label={actionLabel}
            // Expanded: nudge the button in from the corner so it clears the
            // larger card radius. Translated, not margined, so the textarea
            // beside it does not reflow during the transition. The ::before
            // widens the 40px circle to a 44px touch target without changing
            // the 56px pill.
            className={`relative before:absolute before:-inset-0.5 w-10 h-10 shrink-0 self-end rounded-full flex items-center justify-center bg-surface-blue enabled:hover:bg-button-hover transition-colors motion-safe:transition-[translate,background-color] duration-200 ease-out disabled:opacity-50 ${
              isExpanded ? '-translate-x-1.25 -translate-y-1.25' : ''
            }`}
          >
            {isStreaming ? (
              <div className="w-3 h-3 rounded-sm bg-theme-primary" />
            ) : (
              <SendIcon size="xs" />
            )}
          </button>
        </Tooltip>
      </div>
    </form>
  );
}

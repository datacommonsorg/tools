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
 * @fileoverview Renders a modal window as a native `<dialog>`, and exports the
 * card and button styling every modal shares.
 */

import { type ReactNode, useEffect, useRef } from 'react';
import { createPortal } from 'react-dom';

/**
 * Card max-width utilities a modal can use, written out in full so Tailwind's
 * scanner emits them.
 */
type ModalWidth = 'max-w-198' | 'max-w-160';

/** Default card width: the widest of the app's modals. */
const DEFAULT_MODAL_WIDTH: ModalWidth = 'max-w-198';

/**
 * Card styling shared by every modal, including ones that cannot use
 * {@link Modal}. Width is applied separately so each modal can set its own.
 */
export const MODAL_CARD_CLASSES = 'rounded-dialog shadow-elevated text-left';

/**
 * The filled primary action of a modal. Temporary: a button component
 * replaces it in a follow-up.
 */
export const PRIMARY_BUTTON_CLASSES =
  'h-14 px-6 rounded-full text-body-large-emphasized bg-theme-primary text-on-theme-primary hover:opacity-90 transition-opacity';

interface ModalProps {
  open: boolean;
  /**
   * How the user can close the modal, mirroring the native `closedby`
   * attribute: `any` (the default) on Escape or a backdrop click, and
   * `closerequest` on Escape only.
   */
  closedBy?: 'any' | 'closerequest';
  /**
   * Called when the user closes the dialog, not when `open` changes to
   * `false`.
   */
  onClose: () => void;
  'aria-labelledby': string;
  /** Max-width utility that replaces {@link DEFAULT_MODAL_WIDTH}. */
  width?: ModalWidth;
  /**
   * Surface and container classes for the card. Set the width with `width`;
   * padding and layout belong on the children, inside the scroll area.
   */
  className?: string;
  children: ReactNode;
}

/**
 * A modal native `<dialog>`, opened with `showModal()` while `open` is true.
 * The browser supplies the top layer, the focus trap, Escape, `inert` on the
 * rest of the page, and focus return to the opener; `closedBy` sets which of
 * Escape and a backdrop click close it. On open, focus goes to the dialog
 * itself, so reading starts at its top rather than at its first link or
 * button. It is portaled to `document.body` because a `<dialog>` cannot sit
 * inside phrasing content such as a `<p>`.
 */
export function Modal({
  open,
  closedBy = 'any',
  onClose,
  'aria-labelledby': labelledBy,
  width = DEFAULT_MODAL_WIDTH,
  className = '',
  children,
}: Readonly<ModalProps>) {
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog === null) return;
    if (open && !dialog.open) {
      dialog.showModal();
      dialog.focus();
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  return createPortal(
    <dialog
      ref={dialogRef}
      aria-labelledby={labelledBy}
      // Focusable by script only, as the initial focus target.
      tabIndex={-1}
      closedby={closedBy}
      // `close()` in the effect above also fires `close`; `open` is already
      // false then, so only user-initiated closes reach `onClose`.
      onClose={() => {
        if (open) onClose();
      }}
      // On narrow screens, the dialog is 2rem narrower than the viewport,
      // which leaves 16px of space on each side. Content taller than the
      // dialog's default `max-height` scrolls in the inner wrapper: a
      // scrollbar on the dialog itself would paint over its rounded corners.
      // `outline-none`: the dialog is a container, not a control.
      className={`m-auto w-[calc(100%-2rem)] ${width} ${MODAL_CARD_CLASSES} open:flex flex-col overflow-clip outline-none dialog-motion backdrop:bg-scrim/30 ${className}`}
    >
      <div className="min-h-0 overflow-y-auto">{children}</div>
    </dialog>,
    document.body,
  );
}

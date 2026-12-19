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
 * @fileoverview Renders the tonal pill that exports the answer panel to PDF.
 */

import { ExportIcon } from '@/src/components/icons';
import { Tooltip } from '@/src/components/tooltip';

interface ExportPdfButtonProps {
  onExport: () => void;
  busy?: boolean;
  /** `sm` sits in the card toolbar; `md` sits in the answer body. */
  size?: 'sm' | 'md';
}

/**
 * Per-size padding, plus a pseudo-element that pads the pill out to a 44px
 * touch target without changing the layout.
 */
const SIZE_CLASSES = {
  sm: 'py-1.5 after:-inset-y-1.5',
  md: 'py-2.5 after:-inset-y-0.5',
} as const;

const ICON_SIZE = { sm: 'xs', md: 'sm' } as const;

/**
 * Tonal "Export PDF" pill. One control shared by the toolbar and the answer
 * body, so the two placements cannot drift apart.
 */
export function ExportPdfButton({
  onExport,
  busy = false,
  size = 'md',
}: ExportPdfButtonProps) {
  return (
    <Tooltip label="Download this answer as a PDF">
      <button
        type="button"
        onClick={onExport}
        disabled={busy}
        className={`relative inline-flex items-center justify-center gap-2 px-4 rounded-full bg-theme-container text-on-theme-container text-label-large after:absolute after:inset-x-0 enabled:hover:opacity-90 disabled:opacity-60 focus-visible:outline-offset-2 motion-safe:transition-opacity ${SIZE_CLASSES[size]}`}
      >
        <ExportIcon size={ICON_SIZE[size]} />
        <span>{busy ? 'Preparing…' : 'Export PDF'}</span>
      </button>
    </Tooltip>
  );
}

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
 * @fileoverview Shared inline SVG icon components and their size-token system.
 */

import type { SVGProps } from 'react';

/**
 * Icon pixel sizes keyed by a semantic token. Centralized here so icon sizing
 * is consistent and adjustable in one place, rather than hard-coded as magic
 * numbers at each call site.
 *
 * TODO(theme): Ideally these come from the theme layer so a downstream
 * instance can rescale icons; kept local until the theme exposes a size scale.
 */
const ICON_SIZES = {
  xs: 16,
  sm: 20,
  md: 22,
  lg: 24,
} as const;

/** Semantic icon-size token; maps to a pixel dimension via {@link ICON_SIZES}. */
export type IconSizeToken = keyof typeof ICON_SIZES;

/**
 * Props shared by every icon: all standard SVG attributes (className, style,
 * event handlers, aria-*, …) plus a semantic `size` token. Rotation/animation
 * are the caller's responsibility via `className` — icons are not aware of it.
 */
export interface IconProps extends Omit<SVGProps<SVGSVGElement>, 'size'> {
  size?: IconSizeToken;
}

/**
 * Builds the common <svg> attributes for an icon from a size token, spreading
 * any caller-supplied SVG props on top and composing their `className` with the
 * shared base classes.
 */
export function getSvgProps(
  size: IconSizeToken = 'md',
  props: Omit<SVGProps<SVGSVGElement>, 'size'> = {},
): SVGProps<SVGSVGElement> {
  const dimension = ICON_SIZES[size];
  return {
    width: dimension,
    height: dimension,
    fill: 'currentColor',
    'aria-hidden': true,
    ...props,
    className: `shrink-0 select-none ${props.className ?? ''}`.trim(),
  };
}

/**
 * `send` — the paper-plane glyph inside the query input's action button. Only
 * the glyph: the 40px circle behind it is button chrome in JSX, themed via
 * `bg-surface-blue`, so it is not duplicated here.
 */
export function SendIcon({ size = 'xs', ...props }: IconProps) {
  // The source asset was a 40x40 button, so its coordinate space includes the
  // circular background; the glyph itself only spans x 13-26.7, y 14.4-25.7.
  // The viewBox is tightened to a 16-unit square centered on that, otherwise the
  // arrow renders at roughly a third of the requested size inside its button.
  //
  // Size defaults to `xs` (16px) because the asset draws the arrow at 34% of
  // its 40px button; a 16px render reproduces that ratio in the 40px chrome.
  return (
    <svg
      aria-hidden="true"
      viewBox="11.85 12.05 16 16"
      {...getSvgProps(size, props)}
    >
      <path d="M14.0208 25.5833C13.7708 25.6806 13.5347 25.6597 13.3125 25.5208C13.1042 25.3681 13 25.1597 13 24.8958V22L19 20L13 18V15.1042C13 14.8403 13.1042 14.6389 13.3125 14.5C13.5347 14.3472 13.7708 14.3194 14.0208 14.4167L26.25 19.3125C26.5694 19.4375 26.7292 19.6667 26.7292 20C26.7292 20.3333 26.5694 20.5625 26.25 20.6875L14.0208 25.5833Z" />
    </svg>
  );
}

/**
 * `pen_spark` — New chat.
 *
 * The fractional viewBox bounds are intentional: includes extra padding so the
 * glyph optically matches the scale of adjacent Material icons (matching
 * Material's 20dp live area in a 24dp box).
 */
export function NewChatIcon({ size = 'lg', ...props }: IconProps) {
  return (
    <svg
      aria-hidden="true"
      viewBox="-1.458 -1.457 17.483 17.483"
      {...getSvgProps(size, props)}
    >
      <path d="M1.55547 14.5691C1.11797 14.5691 0.749219 14.4191 0.449219 14.1191C0.149219 13.8191 -0.000781 13.4504 -0.000781 13.0129V3.22539C-0.000781 2.78789 0.149219 2.41914 0.449219 2.11914C0.749219 1.81914 1.11797 1.66914 1.55547 1.66914H6.01797C6.28047 1.66914 6.47422 1.75039 6.59922 1.91289C6.73672 2.07539 6.80547 2.25039 6.80547 2.43789C6.80547 2.63789 6.73672 2.81914 6.59922 2.98164C6.47422 3.14414 6.28047 3.22539 6.01797 3.22539H1.55547V13.0129H11.343V9.00039C11.343 8.73789 11.4242 8.54414 11.5867 8.41914C11.7492 8.29414 11.9305 8.23164 12.1305 8.23164C12.318 8.23164 12.493 8.29414 12.6555 8.41914C12.818 8.54414 12.8992 8.73789 12.8992 9.00039V13.0129C12.8992 13.4504 12.7492 13.8191 12.4492 14.1191C12.1492 14.4191 11.7805 14.5691 11.343 14.5691H1.55547ZM4.57422 9.22539V7.66914C4.57422 7.46914 4.61172 7.27539 4.68672 7.08789C4.76172 6.90039 4.87422 6.72539 5.02422 6.56289L11.1555 0.45039C11.3055 0.28789 11.4742 0.17539 11.6617 0.112889C11.8492 0.0378898 12.043 0.000390053 12.243 0.000390053C12.443 0.000390053 12.6367 0.0378898 12.8242 0.112889C13.0117 0.17539 13.1867 0.28789 13.3492 0.45039L14.118 1.21914C14.2805 1.38164 14.393 1.55664 14.4555 1.74414C14.5305 1.93164 14.568 2.12539 14.568 2.32539C14.568 2.52539 14.5305 2.71914 14.4555 2.90664C14.393 3.09414 14.2805 3.26914 14.118 3.43164L8.00547 9.54414C7.84297 9.69414 7.66797 9.80664 7.48047 9.88164C7.29297 9.95664 7.09922 9.99414 6.89922 9.99414H5.36172C5.14922 9.99414 4.96172 9.91914 4.79922 9.76914C4.64922 9.61914 4.57422 9.43789 4.57422 9.22539ZM13.143 2.32539L12.243 1.42539L13.143 2.32539ZM6.03672 8.53164H6.93672L11.2305 4.23789L10.7992 3.76914L10.3305 3.33789L6.03672 7.63164V8.53164ZM10.7992 3.76914L10.3305 3.33789L10.7992 3.76914L11.2305 4.23789L10.7992 3.76914Z" />
    </svg>
  );
}

/** `menu` — hamburger / accordion toggle. */
export function MenuIcon({ size = 'lg', ...props }: IconProps) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" {...getSvgProps(size, props)}>
      <path d="M4.25 17.625C4.03333 17.625 3.85 17.5583 3.7 17.425C3.56667 17.275 3.5 17.1 3.5 16.9C3.5 16.6833 3.56667 16.5 3.7 16.35C3.85 16.2 4.03333 16.125 4.25 16.125H19.75C19.9667 16.125 20.1417 16.2 20.275 16.35C20.425 16.5 20.5 16.6833 20.5 16.9C20.5 17.1 20.425 17.275 20.275 17.425C20.1417 17.5583 19.9667 17.625 19.75 17.625H4.25ZM4.25 12.75C4.03333 12.75 3.85 12.6833 3.7 12.55C3.56667 12.4 3.5 12.2167 3.5 12C3.5 11.7833 3.56667 11.6083 3.7 11.475C3.85 11.325 4.03333 11.25 4.25 11.25H19.75C19.9667 11.25 20.1417 11.325 20.275 11.475C20.425 11.6083 20.5 11.7833 20.5 12C20.5 12.2167 20.425 12.4 20.275 12.55C20.1417 12.6833 19.9667 12.75 19.75 12.75H4.25ZM4.25 7.875C4.03333 7.875 3.85 7.8 3.7 7.65C3.56667 7.5 3.5 7.325 3.5 7.125C3.5 6.90833 3.56667 6.73333 3.7 6.6C3.85 6.45 4.03333 6.375 4.25 6.375H19.75C19.9667 6.375 20.1417 6.45 20.275 6.6C20.425 6.73333 20.5 6.90833 20.5 7.125C20.5 7.325 20.425 7.5 20.275 7.65C20.1417 7.8 19.9667 7.875 19.75 7.875H4.25Z" />
    </svg>
  );
}

/**
 * `expand_more` — downward chevron. Not responsible for its own rotation: the
 * caller rotates it via `className` (e.g. `-rotate-90` when collapsed).
 */
export function ChevronDownIcon({ size = 'xs', ...props }: IconProps) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" {...getSvgProps(size, props)}>
      <path d="M12 15.4L6 9.4L7.4 8L12 12.6L16.6 8L18 9.4L12 15.4Z" />
    </svg>
  );
}

/**
 * `output` — an arrow leaving a container; leading glyph on the Export PDF
 * button. Supersedes the `edit` pencil Figma had left in as a placeholder.
 */
export function ExportIcon({ size = 'sm', ...props }: IconProps) {
  return (
    <svg aria-hidden="true" viewBox="0 0 15 14" {...getSvgProps(size, props)}>
      <path d="M1.5 14C1.08333 14 0.729167 13.8542 0.4375 13.5625C0.145834 13.2708 1.19209e-07 12.9167 1.19209e-07 12.5V1.5C1.19209e-07 1.08333 0.145834 0.729166 0.4375 0.437499C0.729167 0.145833 1.08333 -4.76837e-07 1.5 -4.76837e-07H12.5C12.9167 -4.76837e-07 13.2708 0.145833 13.5625 0.437499C13.8542 0.729166 14 1.08333 14 1.5V3H12.5V1.5H1.5V12.5H12.5V11H14V12.5C14 12.9167 13.8542 13.2708 13.5625 13.5625C13.2708 13.8542 12.9167 14 12.5 14H1.5ZM11 11L9.9375 9.9375L12.125 7.75H5V6.25H12.125L9.9375 4.0625L11 3L15 7L11 11Z" />
    </svg>
  );
}

/**
 * `bug_report` — the Material Symbols Outlined 24px bug glyph on the debug panel
 * trigger button.
 */
export function BugReportIcon({ size = 'sm', ...props }: IconProps) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 -960 960 960"
      {...getSvgProps(size, props)}
    >
      <path d="M480-200q66 0 113-47t47-113v-160q0-66-47-113t-113-47q-66 0-113 47t-47 113v160q0 66 47 113t113 47Zm-80-120h160v-80H400v80Zm0-160h160v-80H400v80Zm80 40Zm0 320q-65 0-120.5-32T272-240H160v-80h84q-3-20-3.5-40t-.5-40h-80v-80h80q0-20 .5-40t3.5-40h-84v-80h112q14-23 31.5-43t40.5-35l-64-66 56-56 86 86q28-9 57-9t57 9l88-86 56 56-66 66q23 15 41.5 34.5T688-640h112v80h-84q3 20 3.5 40t.5 40h80v80h-80q0 20-.5 40t-3.5 40h84v80H688q-32 56-87.5 88T480-120Z" />
    </svg>
  );
}

/**
 * `thumb_up` — upvote on the answer feedback row. The source asset was cropped
 * to the glyph (15x13); the viewBox pads it to the same 24-unit box as
 * {@link ThumbDownIcon} so the pair renders at matching scale.
 */
export function ThumbUpIcon({ size = 'sm', ...props }: IconProps) {
  return (
    <svg
      aria-hidden="true"
      viewBox="-4.8 -4.8 24 24"
      {...getSvgProps(size, props)}
    >
      <path d="M11.1992 12.7992H3.59922V4.79922L8.39922 -0.000782013L8.93255 0.365885C9.12144 0.499218 9.26589 0.67144 9.36589 0.882551C9.46589 1.08255 9.49366 1.29366 9.44922 1.51588L9.43255 1.59922L8.79922 4.79922H13.1992C13.5326 4.79922 13.8159 4.91588 14.0492 5.14922C14.2826 5.38255 14.3992 5.66588 14.3992 5.99922V6.94922C14.3992 7.03811 14.3881 7.12144 14.3659 7.19922C14.3548 7.26589 14.3326 7.33811 14.2992 7.41588L12.3159 12.0659C12.2159 12.2881 12.0659 12.4659 11.8659 12.5992C11.6659 12.7326 11.4437 12.7992 11.1992 12.7992ZM4.79922 11.5992H11.1992L13.1992 6.94922V5.99922H7.33255L8.14922 1.94922L4.79922 5.29922V11.5992ZM4.79922 5.29922V5.99922V7.19922V11.5992V5.29922ZM3.59922 4.79922V5.99922H1.19922V11.5992H3.59922V12.7992H-0.000781059V4.79922H3.59922Z" />
    </svg>
  );
}

/** `thumb_down` — downvote on the answer feedback row. */
export function ThumbDownIcon({ size = 'sm', ...props }: IconProps) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" {...getSvgProps(size, props)}>
      <path d="M8 6.4H15.6V14.4L10.8 19.2L10.2667 18.8333C10.0778 18.7 9.93333 18.5333 9.83333 18.3333C9.73333 18.1222 9.70556 17.9056 9.75 17.6833L9.76667 17.6L10.4 14.4H6C5.66667 14.4 5.38333 14.2833 5.15 14.05C4.91667 13.8167 4.8 13.5333 4.8 13.2V12.25C4.8 12.1611 4.80556 12.0833 4.81667 12.0167C4.83889 11.9389 4.86667 11.8611 4.9 11.7833L6.88333 7.13333C6.97222 6.91111 7.11667 6.73333 7.31667 6.6C7.52778 6.46667 7.75556 6.4 8 6.4ZM14.4 7.6H8L6 12.25V13.2H11.8667L11.05 17.25L14.4 13.9V7.6ZM14.4 13.9V13.2V12V7.6V13.9ZM15.6 14.4V13.2H18V7.6H15.6V6.4H19.2V14.4H15.6Z" />
    </svg>
  );
}

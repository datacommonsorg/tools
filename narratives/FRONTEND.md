# Frontend Conventions — narratives

> [!IMPORTANT]
> This document covers **narratives frontend** work only. It augments the
> repository-root [`FRONTEND.md`](../FRONTEND.md); it does not replace it. Where
> the two differ, this document takes precedence.
> General engineering rules — simplicity, file organization, software design and
> module boundaries, naming, TypeScript language rules, error handling, testing,
> security — live in [`CODING_GUIDELINES.md`](../CODING_GUIDELINES.md) at the
> repository root and apply here in full. Narratives has no local
> coding-guidelines copy; project layout, commands, and workflows are in
> [`AGENTS.md`](AGENTS.md).

## 1. Styling — Tailwind v4

Tailwind is the styling stack for this app. No SCSS, no CSS modules, no inline
styles.

- **Standard utilities only** (`w-px`, `mt-0.5`). Avoid arbitrary values
  (`h-[3px]`) unless the dimension is genuinely non-standard.
- **No inline hex.** Reusable colors, fonts, and assets belong in the Tailwind
  theme in `src/index.css`.
- **Stacking uses the `--z-index-*` layers** in `src/index.css`, consumed as
  `z-<layer>` utilities or `var(--z-index-<layer>)` in CSS. Never write a raw
  z-index (`z-10`, `z-[5]`). A layer that must clear the sticky bars from
  inside an animated or transformed ancestor is portalled to `document.body`.
- **Theme values come from CSS custom properties** written as
  `var(--theme-*, <fallback>)`. The fallback after the comma is the Base Data
  Commons default, overridden when `--theme-*` properties are defined in
  `<style id="theme-tokens">` in `index.html`. Never hardcode a theme color.
- **Instance configuration comes from `#instance-config`** in `index.html`.
  Components read `instanceName`, `logoUrl`, `logoText`, `logoAlt`, `logoHref`,
  `headline`, `tagline`, `taglineLink`, `suggestions`, `navigation`, `metrics`,
  `thinkingIndicatorUrl`, and `doneIndicatorUrl` synchronously via
  `getInstanceConfig()` in `src/config/instance_config.ts`, which parses
  `<script id="instance-config" type="application/json">` and falls back to the
  Base Data Commons defaults when the tag is empty.
- **Runtime settings come from `#runtime-config`** in `index.html`.
  Components read the chat availability (`isChatEnabled`, `unavailableTitle`,
  `unavailableMessage`), chart hosts (`webComponentUrl`,
  `webComponentApiRoot`), and optional reCAPTCHA Enterprise site keys
  (`recaptchaSessionSiteKey`, `recaptchaCheckboxSiteKey`) synchronously via
  `getRuntimeConfig()` in `src/config/runtime_config.ts`, which defaults chat
  to enabled and optional hosts and site keys to `""` when the tag is empty,
  disables chat when its JSON is malformed, and resolves missing or invalid
  hosts or site keys to `""` without affecting chat. Under `pnpm dev:ui`, the
  Vite dev server copies the element from the agent at `AGENT_URL`; agent
  values take precedence, and `RECAPTCHA_SESSION_SITE_KEY` /
  `RECAPTCHA_CHECKBOX_SITE_KEY` from `narratives/.env.local` act as a dev-only
  fallback when the agent omits them or cannot be reached.
- **Variants and state are expressed as conditional utility classes**, the
  Tailwind idiom — not `data-*` attributes, which belong to a stylesheet-driven
  stack. Lift any condition more complex than a single ternary out of the JSX
  into a named constant or lookup object.

## 2. Imports

- **Import through the `@/` alias, never a relative path:**
  `@/src/hooks/use_sse_chat`, not `./use_sse_chat` or `../hooks/use_sse_chat`.
  This is stricter than [`CODING_GUIDELINES.md`](../CODING_GUIDELINES.md)
  §3.1, which bans only `../`. Biome's `noRestrictedImports` enforces it.
- Config files (`*.config.*`) and `scripts/**` are exempt. Vite loads
  `ui/vite.config.ts` before the alias exists, and scripts run directly in
  Node, where `@/` is not defined.

## 3. Accessibility — compact touch targets

The root [`FRONTEND.md`](../FRONTEND.md) §6 sets a 44×44 CSS px minimum for
interactive controls. That figure is the Level AAA
[WCAG 2.2 SC 2.5.5 Target Size (Enhanced)](https://www.w3.org/WAI/WCAG22/Understanding/target-size-enhanced.html).
The Level AA requirement,
[WCAG 2.2 SC 2.5.8 Target Size (Minimum)](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html),
is 24×24 CSS px.

- **Compact text buttons may have a 28px minimum height** instead of 44px. Use
  `BUTTON_COMPACT_CLASSES` from `src/components/button_classes.ts`
  (`min-h-7 py-1`). They are for dense lists of text actions, such as the follow-up
  questions under an answer.
- 28px stays above the 24px AA minimum, so these targets meet SC 2.5.8 on
  size alone and do not rely on its spacing exception.
- All other controls keep the 44px minimum. New icon-only buttons use
  `ButtonIcon` from `src/components/button_icon.tsx`, whose sizes either
  measure 44px or more, or pad the hit area out to 44px with a pseudo-element.
  The toast close button and the prompt's submit button keep their own markup:
  the toast needs an inverse-surface hover, and the submit button changes type
  while a response streams.

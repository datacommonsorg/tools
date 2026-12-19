/**
 * @fileoverview Downloads an answer panel as a PDF file, without a print dialog.
 */

import { dcChartRenderState } from '@/src/utils/datacommons_component';

/** The Data Commons chart web components. */
const CHART_HOSTS = [
  'datacommons-line',
  'datacommons-bar',
  'datacommons-ranking',
  'datacommons-map',
  'datacommons-highlight',
  'datacommons-gauge',
  'datacommons-pie',
  'datacommons-scatter',
].join(',');

/** A4 at 96dpi, less ~12mm margins — the width the export is laid out at. */
const PAGE_WIDTH_PX = 717;
/** A4 aspect, used to slice the rendered canvas into pages. */
const A4_WIDTH_MM = 210;
const A4_HEIGHT_MM = 297;
const MARGIN_MM = 12;
/** The box a page image is placed into, once the margins are taken off. */
const A4_CONTENT_WIDTH_MM = A4_WIDTH_MM - MARGIN_MM * 2;
const A4_CONTENT_HEIGHT_MM = A4_HEIGHT_MM - MARGIN_MM * 2;

/** Rasterization factor. 2 keeps chart labels legible without huge files. */
const CANVAS_SCALE = 2;
/** JPEG quality for the page images. */
const JPEG_QUALITY = 0.92;
/**
 * Ceiling on chart scaling. Charts are redrawn at the page width, so they
 * print at scale 1 with their text at its screen size. Only a chart that could
 * not be redrawn, and falls back to its on-screen drawing, can differ: wider
 * than the page it shrinks to fit, narrower it stays as drawn, centered.
 */
export const MAX_CHART_SCALE = 1;
/**
 * The tallest a chart card may be, as a fraction of the page.
 *
 * A card no taller than a page can always start a page whole, so pageBreak
 * never has to cut it. Short of a full page, so a card can only cross a
 * boundary once it starts at least the remaining tenth of the way down: a
 * break moved above it never leaves a page that is nearly blank. The rare
 * chart that comes out taller is scaled down until it fits — the one case a
 * chart prints below scale 1.
 */
export const MAX_CARD_PAGE_FILL = 0.9;
/**
 * Slack, in CSS px, taken off the height cap.
 *
 * pageBreak works in whole canvas pixels and floors the page height, so a card
 * sized to exactly the cap could come out a fraction of a pixel taller than it
 * and land a hair the wrong side of the boundary by that rounding alone.
 */
const CARD_HEIGHT_SLACK_PX = 4;

/** How long to wait for charts before exporting whatever has drawn. */
const CHART_TIMEOUT_MS = 20000;
const CHART_POLL_MS = 250;

/**
 * Computed properties copied onto cloned nodes.
 *
 * The chart lives in a shadow root styled with emotion (CSS-in-JS), so its
 * rules do not exist anywhere the clone can reach. Copying the *computed*
 * value of each property makes every cloned node self-describing, which is
 * what lets the chart survive being lifted into the light DOM.
 */
const STYLE_PROPS = [
  'display',
  'position',
  'top',
  'left',
  'right',
  'bottom',
  'float',
  'clear',
  'width',
  'height',
  'min-width',
  'min-height',
  'max-width',
  'max-height',
  'margin-top',
  'margin-right',
  'margin-bottom',
  'margin-left',
  'padding-top',
  'padding-right',
  'padding-bottom',
  'padding-left',
  'box-sizing',
  'overflow',
  'flex-direction',
  'flex-wrap',
  'justify-content',
  'align-items',
  'align-self',
  'flex-grow',
  'flex-shrink',
  'flex-basis',
  'gap',
  'grid-template-columns',
  'grid-template-rows',
  'color',
  'background-color',
  'opacity',
  'visibility',
  'border-top-width',
  'border-right-width',
  'border-bottom-width',
  'border-left-width',
  'border-top-color',
  'border-right-color',
  'border-bottom-color',
  'border-left-color',
  'border-top-style',
  'border-right-style',
  'border-bottom-style',
  'border-left-style',
  'border-radius',
  'font-family',
  'font-size',
  'font-weight',
  'font-style',
  'line-height',
  'letter-spacing',
  'text-align',
  'text-decoration',
  'text-transform',
  'white-space',
  'vertical-align',
  // SVG paint and geometry.
  'fill',
  'fill-opacity',
  'fill-rule',
  'stroke',
  'stroke-width',
  'stroke-opacity',
  'stroke-dasharray',
  'stroke-linecap',
  'stroke-linejoin',
  'text-anchor',
  'dominant-baseline',
  'shape-rendering',
  'transform',
  'transform-origin',
];

/** True when a chart host has settled: drawn, or drawn empty. */
function chartIsDrawn(host: Element): boolean {
  return dcChartRenderState(host) !== 'pending';
}

/**
 * Waits for every chart to draw, resolving early once they all have.
 *
 * Resolves on timeout regardless: charts load unevenly and one occasionally
 * never finishes, and a stuck chart must not mean no PDF at all.
 */
function whenChartsDrawn(root: HTMLElement): Promise<void> {
  // A chart in a hidden row is not printed, so it is not waited for.
  const hosts = Array.from(root.querySelectorAll(CHART_HOSTS)).filter(
    (host) => host.getClientRects().length > 0,
  );
  if (hosts.length === 0) return Promise.resolve();
  if (hosts.every(chartIsDrawn)) return Promise.resolve();

  return new Promise((resolve) => {
    const started = Date.now();
    const timer = window.setInterval(() => {
      if (
        hosts.every(chartIsDrawn) ||
        Date.now() - started > CHART_TIMEOUT_MS
      ) {
        window.clearInterval(timer);
        resolve();
      }
    }, CHART_POLL_MS);
  });
}

/**
 * Deep-clones an element, writing each node's computed style inline.
 *
 * Walking both trees in parallel relies on cloneNode(true) preserving element
 * order exactly, which it does — querySelectorAll returns document order on
 * both sides.
 */
function cloneWithComputedStyles(source: Element): Element {
  const copy = source.cloneNode(true) as Element;
  const sourceNodes = [source, ...Array.from(source.querySelectorAll('*'))];
  const copyNodes = [copy, ...Array.from(copy.querySelectorAll('*'))];

  for (let i = 0; i < sourceNodes.length && i < copyNodes.length; i++) {
    const computed = window.getComputedStyle(sourceNodes[i]);
    const declarations: string[] = [];
    for (const prop of STYLE_PROPS) {
      const value = computed.getPropertyValue(prop);
      // Every non-empty value is copied, including "none". Dropping it is not
      // a harmless size saving: a line chart's path carries `fill: none`, and
      // without it SVG's default fill applies and every line renders as a
      // black blob.
      if (value) declarations.push(`${prop}:${value}`);
    }
    copyNodes[i].setAttribute('style', declarations.join(';'));
  }
  return copy;
}

/**
 * Replaces each chart web component in `clone` with a plain-DOM copy of what
 * that component drew.
 *
 * html2canvas cannot see into a shadow root, so without this every chart would
 * rasterize as an empty box. `clone` is the mounted copy, whose chart hosts
 * redrew themselves at the page width; `original` is the live panel, whose
 * drawings stand in for any copy that did not finish.
 */
export function inlineCharts(clone: HTMLElement, original: HTMLElement) {
  const originalHosts = Array.from(original.querySelectorAll(CHART_HOSTS));
  const cloneHosts = Array.from(clone.querySelectorAll(CHART_HOSTS));

  originalHosts.forEach((originalHost, index) => {
    const target = cloneHosts[index];
    if (!target) return;
    // The copy redrew itself at the page width once mounted. A copy that did
    // not settle in time falls back to the on-screen drawing.
    const host =
      dcChartRenderState(target) === 'pending' ? originalHost : target;
    const root = (host as Element & { shadowRoot: ShadowRoot | null })
      .shadowRoot;
    const content = root?.firstElementChild;

    // Two boxes: an outer one that flows in the document and reserves the
    // scaled height, and an inner one held at the drawing's own width, so a
    // drawing that does not match the page can be scaled to it.
    const box = document.createElement('div');
    box.style.width = '100%';
    box.style.overflow = 'visible';

    const inner = document.createElement('div');
    inner.dataset.chartInner = 'true';
    inner.style.width = `${Math.round(host.getBoundingClientRect().width)}px`;
    inner.style.transformOrigin = 'top left';
    box.appendChild(inner);

    if (content) {
      const drawn = cloneWithComputedStyles(content);
      // The legend sits at the bottom edge of the chart and was being sliced in
      // half by a container that clips on screen. Nothing here relies on CSS
      // clipping for correctness -- the charts clip their plot area with SVG
      // clipPath, which this does not touch.
      drawn.querySelectorAll<HTMLElement>('*').forEach((el) => {
        if (el.style.overflow === 'hidden') el.style.overflow = 'visible';
      });
      inner.appendChild(drawn);
    } else {
      // A chart that never drew. Say so in the document rather than leaving a
      // silent gap the reader cannot interpret.
      inner.style.width = '100%';
      inner.textContent = '[chart unavailable]';
      inner.style.color = '#5C5F5E';
      inner.style.fontStyle = 'italic';
    }
    target.replaceWith(box);
  });
}

/**
 * Scales each inlined chart toward the page width, up to MAX_CHART_SCALE, once
 * the stage is mounted.
 *
 * Has to run after mounting: the scale factor needs the outer box's laid-out
 * width, and the reserved height needs the chart's rendered height, neither of
 * which exists while the clone is detached.
 */
function scaleChartsToWidth(stage: HTMLElement) {
  stage.querySelectorAll<HTMLElement>('[data-chart-inner]').forEach((inner) => {
    const box = inner.parentElement;
    if (!box) return;
    const available = box.clientWidth;
    const natural = inner.offsetWidth;
    if (!available || !natural) return;

    applyChartScale(inner, box, chartScaleFactor(available, natural));
  });
}

/**
 * Scales one inlined chart and reserves the room it takes in the flow.
 *
 * The factor is recorded on the node because the height pass below scales the
 * same chart a second time, and it needs to compose with this factor rather
 * than replace it — reading it back off the transform would mean parsing a
 * matrix.
 */
function applyChartScale(inner: HTMLElement, box: HTMLElement, factor: number) {
  inner.dataset.chartScale = String(factor);
  inner.style.transform = `scale(${factor})`;
  // The transform does not affect layout, so the flow height must be reserved
  // explicitly or the chart overlaps whatever follows it.
  box.style.height = `${Math.round(inner.offsetHeight * factor)}px`;
  // A chart held back by the height cap or MAX_CHART_SCALE is narrower than
  // its card. Center it, rather than leaving it pinned left against a ragged
  // gutter.
  const slack = box.clientWidth - inner.offsetWidth * factor;
  inner.style.marginLeft = slack > 1 ? `${Math.round(slack / 2)}px` : '0';
}

/**
 * Shrinks any chart card that came out taller than a page can safely hold.
 *
 * Fitting to the page width alone can leave a card half as tall again as it was
 * on screen: a chart drawn in the two-column grid is upscaled to fill a
 * single-column page, and the height follows the width. A card that big is the
 * one thing pageBreak cannot keep whole — it either overruns a page outright or
 * starts too near the top of one for moving the break to be worth it, and
 * either way the chart is cut through the middle, plot on one page and axis
 * labels and legend on the next. Capping the height puts both cases out of
 * reach.
 */
function fitCardsToPage(stage: HTMLElement, pageHeight: number) {
  const maxHeight = pageHeight * MAX_CARD_PAGE_FILL - CARD_HEIGHT_SLACK_PX;
  stage.querySelectorAll<HTMLElement>('.dc-chart-card').forEach((card) => {
    const inners = Array.from(
      card.querySelectorAll<HTMLElement>('[data-chart-inner]'),
    );
    if (inners.length === 0) return;
    const chartHeight = inners.reduce(
      (total, inner) =>
        total + (inner.parentElement?.getBoundingClientRect().height ?? 0),
      0,
    );
    const shrink = cardShrinkFactor(
      card.getBoundingClientRect().height,
      chartHeight,
      maxHeight,
    );
    if (shrink >= 1) return;
    inners.forEach((inner) => {
      const box = inner.parentElement;
      if (!box) return;
      const already = Number(inner.dataset.chartScale ?? 1);
      applyChartScale(inner, box, already * shrink);
    });
  });
}

/**
 * How much further to scale a card's charts so the card fits `maxHeight`.
 *
 * Only the charts shrink. The card's own chrome — its border, its padding,
 * anything sitting beside the chart — is a fixed cost that comes out of the
 * budget first. Returns 1 when the card already fits, and when the chrome alone
 * overruns the budget: no scale factor helps there, and shrinking the chart
 * towards nothing chasing it would be worse than the split it is avoiding.
 */
export function cardShrinkFactor(
  cardHeight: number,
  chartHeight: number,
  maxHeight: number,
): number {
  if (cardHeight <= maxHeight) return 1;
  if (chartHeight <= 0) return 1;
  const room = maxHeight - (cardHeight - chartHeight);
  if (room <= 0) return 1;
  return room / chartHeight;
}

/**
 * The page's content height, in the CSS pixels the stage is laid out in.
 *
 * Taken from the clone's laid-out width rather than PAGE_WIDTH_PX so it tracks
 * the ratio the canvas is actually sliced by: the page image is placed at the
 * full content width, whatever width the clone ended up taking.
 */
function pageHeightFor(clone: HTMLElement): number {
  const width = clone.getBoundingClientRect().width || PAGE_WIDTH_PX;
  return (width * A4_CONTENT_HEIGHT_MM) / A4_CONTENT_WIDTH_MM;
}

/**
 * The factor that fits a chart of `natural` width into `available` width.
 *
 * A chart redrawn at the page width comes out at 1. A fallback drawing wider
 * than the page shrinks to fit, because any amount of overflow is a crop and
 * the box is pinned to the drawing's pixel width; one narrower than the page
 * is never blown up past MAX_CHART_SCALE.
 */
export function chartScaleFactor(available: number, natural: number): number {
  if (!available || !natural) return 1;
  return Math.min(available / natural, MAX_CHART_SCALE);
}

/**
 * Vertical bands, in canvas pixels, that should not be split across a page.
 *
 * Measured after mounting and scaling, relative to the clone's own top, then
 * multiplied by the rasterization scale so the numbers are directly comparable
 * with canvas offsets during pagination.
 */
function unbreakableBands(clone: HTMLElement): Band[] {
  const origin = clone.getBoundingClientRect().top;
  const bands: Band[] = [];
  clone.querySelectorAll<HTMLElement>('.dc-chart-card, table').forEach((el) => {
    // A table is measured by the frame around it, when it has one, so the
    // frame's top edge moves to the next page with the table.
    const frame =
      el.tagName === 'TABLE' && el.parentElement?.childElementCount === 1
        ? el.parentElement
        : el;
    const rect = frame.getBoundingClientRect();
    if (rect.height <= 0) return;
    bands.push({
      top: (rect.top - origin) * CANVAS_SCALE,
      bottom: (rect.bottom - origin) * CANVAS_SCALE,
    });
  });
  return bands.sort((a, b) => a.top - b.top);
}

/** A vertical span of the canvas, in canvas pixels. */
export interface Band {
  top: number;
  bottom: number;
}

/**
 * Chooses where to end a page.
 *
 * Slicing the canvas at fixed intervals cut straight through whatever happened
 * to be at the boundary -- a chart's plot ended one page and its axis labels
 * and legend began the next, sheared through the middle. If the natural break
 * falls inside a chart or a table, this moves the break up to that block's top
 * so the block starts the next page whole.
 *
 * A block that fits on a page moves to the next one whatever that leaves
 * behind. Only a block taller than a page falls through to the naive break:
 * it has to be split, there is nowhere else to put it. fitCardsToPage keeps
 * every chart card within a page, so only a long table can be split.
 */
export function pageBreak(
  offset: number,
  pageHeight: number,
  canvasHeight: number,
  bands: Band[],
): number {
  const naive = Math.min(pageHeight, canvasHeight - offset);
  const breakAt = offset + naive;
  if (breakAt >= canvasHeight) return naive;

  const straddled = bands.find((b) => b.top < breakAt && b.bottom > breakAt);
  if (!straddled) return naive;
  if (straddled.bottom - straddled.top > pageHeight) return naive;

  const shortened = straddled.top - offset;
  // At or above the page top, the block already starts this page.
  if (shortened <= 0) return naive;
  return shortened;
}

/** The four sides, as they appear in CSS property names. */
const SIDES = ['top', 'right', 'bottom', 'left'] as const;

/**
 * Takes the frames off the blocks in the mounted clone, so the document's
 * content runs flush to the page margins.
 *
 * A block is any element bordered on all four sides: a chart's card, a boxed
 * section. Its border goes, and so does its side padding, which only inset
 * the content from a border that is no longer there. Tables keep their cell
 * borders, which are the grid, and the frame that wraps a table stays too:
 * its cells drop their outer edges because the frame draws them, so without
 * it the table would print with no outside border. The clone's own sections lose
 * their side padding too, since the page margin already insets them.
 *
 * Reads every computed style before writing any inline one, as
 * flattenForPrint does.
 */
export function removeBlockFrames(clone: HTMLElement) {
  const framed = Array.from(clone.querySelectorAll<HTMLElement>('*')).filter(
    (el) => {
      if (el.closest('table, .sr-only')) return false;
      if (el.querySelector(':scope > table')) return false;
      const computed = window.getComputedStyle(el);
      return SIDES.every(
        (side) =>
          Number.parseFloat(computed.getPropertyValue(`border-${side}-width`)) >
            0 && computed.getPropertyValue(`border-${side}-style`) !== 'none',
      );
    },
  );
  for (const el of framed) {
    el.style.border = '0';
    el.style.paddingLeft = '0';
    el.style.paddingRight = '0';
  }
  for (const section of Array.from(clone.children) as HTMLElement[]) {
    section.style.paddingLeft = '0';
    section.style.paddingRight = '0';
  }
}

/**
 * Readies the mounted clone for paper: no panel backgrounds, and nothing that
 * clips text.
 *
 * Runs after mounting, since it reads computed styles. Inlined charts keep
 * their own styling, as a legend swatch is a background color, and
 * screen-reader-only text stays clipped out of sight.
 *
 * Reads every computed style before writing any inline one: interleaving the
 * two would force a style recalculation per element.
 */
export function flattenForPrint(clone: HTMLElement) {
  const snapshots = Array.from(clone.querySelectorAll<HTMLElement>('*'))
    .filter((el) => !el.closest('[data-chart-inner], .sr-only'))
    .map((el) => {
      const computed = window.getComputedStyle(el);
      return {
        el,
        clipsOverflow:
          computed.overflowX !== 'visible' || computed.overflowY !== 'visible',
        truncatesText: computed.textOverflow === 'ellipsis',
      };
    });
  for (const { el, clipsOverflow, truncatesText } of snapshots) {
    el.style.backgroundColor = 'transparent';
    el.style.backgroundImage = 'none';
    if (clipsOverflow) {
      el.style.overflow = 'visible';
    }
    if (truncatesText) {
      el.style.textOverflow = 'clip';
      el.style.whiteSpace = 'normal';
    }
  }
  // A table scrolls sideways on screen, but paper has no scrollbar: fit it to
  // the page, letting cells break long values only when nothing else fits.
  clone
    .querySelectorAll<HTMLElement>('.markdown-body table')
    .forEach((table) => {
      table.style.width = '100%';
      table.style.minWidth = '0';
      table.querySelectorAll<HTMLElement>('th, td').forEach((cell) => {
        cell.style.whiteSpace = 'normal';
        cell.style.overflowWrap = 'anywhere';
      });
    });
}

/**
 * Writes `heading` into the header row of `clone` and styles it as the
 * document's heading.
 *
 * The row shows the answer's data label on screen; in the document it shows
 * `heading`, the answer's title when it has one. The row is sized for one line
 * on screen, so it is let grow to fit a heading that wraps.
 */
export function writePrintHeading(clone: HTMLElement, heading: string) {
  clone.querySelectorAll<HTMLElement>('.print-heading').forEach((label) => {
    label.textContent = heading;
    label.style.whiteSpace = 'normal';
    label.style.textOverflow = 'clip';
    label.style.overflow = 'visible';
    // Above the 22px section headings (Citations, Data gaps), so the
    // document title tops the hierarchy.
    label.style.fontSize = '26px';
    label.style.lineHeight = '32px';
    label.style.fontWeight = '700';
    label.style.color = '#000000';
    const row = label.parentElement;
    if (row) {
      row.style.height = 'auto';
      row.style.minHeight = '0';
      row.style.alignItems = 'flex-start';
      row.style.padding = '0 0 12px 0';
      row.style.borderBottom = '0';
    }
  });
}

/**
 * Stacks every chart card in `clone` at the full page width.
 *
 * On screen a chart tile lays its rows out as a flex column and each row as a
 * grid, which can set charts side by side, and an answer section sets its
 * stats beside its chart. Setting all of them to `display: block` puts every
 * block on a line of its own at the full width, spaced by the card's bottom
 * margin. A row hidden on screen is skipped, so it stays out of the layout.
 */
export function stackChartsForPrint(clone: HTMLElement) {
  clone
    .querySelectorAll<HTMLElement>(
      '.dc-charts-container, .dc-charts-row:not(.hidden), .answer-pair',
    )
    .forEach((layout) => {
      layout.style.display = 'block';
    });
}

/** The rule between the document's parts. */
const RULE_STYLE =
  'border:0;border-top:1px solid #DADCE0;margin:8px 0;height:0';

/**
 * Draws a horizontal rule under the heading and before every section after the
 * first block, so the parts of the document read apart once their on-screen
 * frames are gone.
 */
export function addRulesForPrint(clone: HTMLElement) {
  const rule = () => {
    const hr = document.createElement('hr');
    hr.setAttribute('style', RULE_STYLE);
    return hr;
  };
  clone.querySelector('.print-heading')?.parentElement?.after(rule());
  clone.querySelectorAll('section').forEach((section) => {
    if (section.parentElement?.closest('section')) return;
    if (section.previousElementSibling) section.before(rule());
  });
}

/**
 * Turns the heading into a filesystem-safe basename.
 *
 * Letters and digits of any script are kept; Latin accents are dropped so
 * "México" reads "mexico" rather than "m-xico".
 */
export function fileNameFor(heading: string): string {
  const slug = heading
    .normalize('NFD')
    // Only Latin accents fold; other scripts' marks (Japanese dakuten, Hindi
    // vowel signs) are part of the word.
    .replace(/(\p{Script=Latin})\p{M}+/gu, '$1')
    .normalize('NFC')
    .toLowerCase()
    .replace(/[^\p{L}\p{M}\p{N}]+/gu, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60);
  return `${slug || 'data-commons-answer'}.pdf`;
}

/**
 * Renders `target` to a PDF and downloads it.
 *
 * Deliberately not the browser print pipeline: window.print() can only open
 * the platform print dialog, and the requirement is a file that downloads on
 * click. The trade-off is that the page is rasterized, so the PDF has no
 * selectable text layer.
 *
 * Elements marked `data-non-print` are dropped, so the exported document is
 * the heading and the answer without the UI affordances around them.
 * `heading` replaces the header row's text and names the file: the answer's
 * title, or the question when the answer has none.
 */
export async function downloadPdf(
  target: HTMLElement | null,
  heading: string,
): Promise<void> {
  if (!target || !target.isConnected) return;

  // Leave the live panel's layout untouched so the card does not jump on
  // export: the page-width layout and chart scaling happen on the copy.
  await whenChartsDrawn(target);
  await renderToPdf(target, heading);
}

/**
 * Clones the panel, lays the copy out at page width, and writes the PDF.
 *
 * jsPDF and html2canvas are imported here rather than at module scope: together
 * they are ~600KB, needed only when someone actually exports, and statically
 * importing them tripled the initial bundle for a button most sessions never
 * press. Vite splits them into their own chunk, fetched on first export.
 */
async function renderToPdf(
  target: HTMLElement,
  heading: string,
): Promise<void> {
  const [{ default: html2canvas }, { jsPDF }] = await Promise.all([
    import('html2canvas'),
    import('jspdf'),
  ]);

  // Lay the copy out at page width off-screen. It has to be rendered (not
  // display:none) for getComputedStyle and html2canvas to measure it, so it is
  // positioned far off-canvas instead of hidden.
  const stage = document.createElement('div');
  stage.style.position = 'fixed';
  stage.style.left = '-10000px';
  stage.style.top = '0';
  stage.style.width = `${PAGE_WIDTH_PX}px`;
  stage.style.background = '#ffffff';

  const clone = target.cloneNode(true) as HTMLElement;
  clone.style.width = `${PAGE_WIDTH_PX}px`;
  clone.style.maxWidth = `${PAGE_WIDTH_PX}px`;
  clone.style.border = '0';
  clone.style.borderRadius = '0';
  clone.style.overflow = 'visible';
  clone.style.background = '#ffffff';

  // Drop everything the printed document should not carry: the export buttons,
  // the provenance icon.
  clone.querySelectorAll('[data-non-print="true"]').forEach((el) => {
    el.remove();
  });

  // Remove hover styling for print layout.
  clone.querySelectorAll<HTMLElement>('.dc-numeric').forEach((numeric) => {
    numeric.style.textDecoration = 'none';
    numeric.style.cursor = 'auto';
  });

  writePrintHeading(clone, heading);

  // Chart cards clip their contents on screen to keep rounded corners tidy.
  // In a document there is no viewport to fit, so let them grow instead --
  // otherwise the legend and the source row are cut off mid-line.
  clone.querySelectorAll<HTMLElement>('.dc-chart-card').forEach((card) => {
    card.style.height = 'auto';
    card.style.maxHeight = 'none';
    card.style.overflow = 'visible';
    card.style.width = '100%';
    card.style.maxWidth = '100%';
    card.style.marginBottom = '16px';
  });
  stackChartsForPrint(clone);
  addRulesForPrint(clone);

  stage.appendChild(clone);
  document.body.appendChild(stage);

  try {
    // Before the charts draw: the padding it removes widens the room they
    // draw into.
    removeBlockFrames(clone);
    // The copied chart elements render afresh once mounted, at the width the
    // page gives them, so they print at scale 1.
    await whenChartsDrawn(clone);
    inlineCharts(clone, target);
    flattenForPrint(clone);
    // Again, for the frames the inlined charts brought with them.
    removeBlockFrames(clone);
    scaleChartsToWidth(stage);
    fitCardsToPage(stage, pageHeightFor(clone));

    const canvas = await html2canvas(clone, {
      scale: CANVAS_SCALE,
      backgroundColor: '#ffffff',
      useCORS: true,
      logging: false,
      windowWidth: PAGE_WIDTH_PX,
    });

    const pdf = new jsPDF({
      unit: 'mm',
      format: 'a4',
      orientation: 'portrait',
    });
    // How many canvas pixels fit on one page, at the scale the image is placed.
    const pxPerMm = canvas.width / A4_CONTENT_WIDTH_MM;
    const pageHeightPx = Math.floor(A4_CONTENT_HEIGHT_MM * pxPerMm);

    const bands = unbreakableBands(clone);
    let offset = 0;
    let first = true;
    while (offset < canvas.height) {
      const sliceHeight = pageBreak(offset, pageHeightPx, canvas.height, bands);
      if (sliceHeight <= 0) break;
      const slice = document.createElement('canvas');
      slice.width = canvas.width;
      slice.height = sliceHeight;
      const ctx = slice.getContext('2d');
      if (!ctx) break;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, slice.width, slice.height);
      ctx.drawImage(
        canvas,
        0,
        offset,
        canvas.width,
        sliceHeight,
        0,
        0,
        canvas.width,
        sliceHeight,
      );

      if (!first) pdf.addPage();
      pdf.addImage(
        // JPEG, not PNG: the same three pages came to ~18MB as PNG, which is
        // not a file anyone wants to receive. At this quality the difference
        // is not visible on chart labels.
        slice.toDataURL('image/jpeg', JPEG_QUALITY),
        'JPEG',
        MARGIN_MM,
        MARGIN_MM,
        A4_CONTENT_WIDTH_MM,
        sliceHeight / pxPerMm,
      );
      first = false;
      offset += sliceHeight;
    }

    pdf.save(fileNameFor(heading));
  } finally {
    stage.remove();
  }
}

/**
 * @fileoverview Tests for the PDF export's layout arithmetic.
 *
 * These two functions decide whether a chart is cropped at the page edge and
 * whether one is sliced in half by a page break — both reported as bugs against
 * exported PDFs, and both awkward to reproduce through a browser because they
 * depend on how many charts an answer happens to return.
 */

import { describe, expect, it } from 'vitest';
import {
  addRulesForPrint,
  type Band,
  cardShrinkFactor,
  chartScaleFactor,
  fileNameFor,
  flattenForPrint,
  inlineCharts,
  MAX_CARD_PAGE_FILL,
  MAX_CHART_SCALE,
  pageBreak,
  removeBlockFrames,
  stackChartsForPrint,
  writePrintHeading,
} from '@/src/utils/download_pdf';

/** A4 content box at scale 2, roughly: 717px wide, 273mm tall. */
const PAGE = 2000;
const CANVAS = 10000;

describe('chartScaleFactor', () => {
  it('prints a chart redrawn at the page width at scale 1', () => {
    expect(chartScaleFactor(717, 717)).toBe(1);
  });

  it('shrinks a fallback drawing that is wider than the page', () => {
    // The reported crop: a single-column chart drawn at 784px on screen, into
    // a 717px page. Left unscaled, its right edge ran off the page.
    const factor = chartScaleFactor(717, 784);
    expect(factor).toBeLessThan(1);
    expect(784 * factor).toBeCloseTo(717, 5);
  });

  it('never blows up a fallback drawing narrower than the page', () => {
    // Two-column layout: the drawing is about half the page wide.
    expect(chartScaleFactor(717, 379)).toBe(MAX_CHART_SCALE);
    expect(MAX_CHART_SCALE).toBe(1);
  });

  it('never caps shrinking — any overflow is a crop', () => {
    const factor = chartScaleFactor(717, 5000);
    expect(5000 * factor).toBeCloseTo(717, 5);
  });

  it('falls back to 1 on a zero measurement rather than dividing by zero', () => {
    expect(chartScaleFactor(0, 400)).toBe(1);
    expect(chartScaleFactor(717, 0)).toBe(1);
  });
});

describe('pageBreak', () => {
  it('uses the full page when nothing is in the way', () => {
    expect(pageBreak(0, PAGE, CANVAS, [])).toBe(PAGE);
  });

  it('returns only the remainder on the last page', () => {
    expect(pageBreak(9500, PAGE, CANVAS, [])).toBe(500);
  });

  it('ends the page early rather than slicing a chart in half', () => {
    // The reported bug: a chart spanning the boundary had its plot on one page
    // and its axis labels and legend on the next, sheared through the middle.
    const chart: Band = { top: 1800, bottom: 2600 };
    expect(pageBreak(0, PAGE, CANVAS, [chart])).toBe(1800);
  });

  it('leaves a chart alone when it does not cross the boundary', () => {
    expect(pageBreak(0, PAGE, CANVAS, [{ top: 200, bottom: 900 }])).toBe(PAGE);
  });

  it('splits a block taller than a page, such as a long table, having nowhere else to put it', () => {
    // Moving the break would not help: it cannot fit on the next page either.
    const tall: Band = { top: 1500, bottom: 4200 };
    expect(pageBreak(0, PAGE, CANVAS, [tall])).toBe(PAGE);
  });

  it('moves a block to the next page however empty that leaves this one', () => {
    // A table or chart starting 100px into a 2000px page, which fits on a
    // page: it is never cut.
    const early: Band = { top: 100, bottom: 2050 };
    expect(pageBreak(0, PAGE, CANVAS, [early])).toBe(100);
  });

  it('measures the break from the page start, not the canvas start', () => {
    // Second page: offset 2000, chart at 2700 is 700px in — past the threshold.
    const band: Band = { top: 2700, bottom: 4500 };
    expect(pageBreak(2000, PAGE, CANVAS, [band])).toBe(700);
  });

  it('picks the band that actually straddles the boundary', () => {
    const bands: Band[] = [
      { top: 100, bottom: 500 },
      { top: 1900, bottom: 2400 },
      { top: 3000, bottom: 3500 },
    ];
    expect(pageBreak(0, PAGE, CANVAS, bands)).toBe(1900);
  });

  it('never returns a non-positive height, which would loop forever', () => {
    // A band starting exactly at the offset would otherwise shorten to zero.
    const band: Band = { top: 2000, bottom: 3000 };
    expect(pageBreak(2000, PAGE, CANVAS, [band])).toBeGreaterThan(0);
  });
});

describe('cardShrinkFactor', () => {
  // A card is chart plus chrome: border, padding, whatever sits beside the
  // chart. Only the chart part can be scaled, so the chrome comes out of the
  // height budget before the factor is worked out.
  const CHROME = 40;

  it('leaves a card that already fits alone', () => {
    expect(cardShrinkFactor(800, 760, 1000)).toBe(1);
  });

  it('shrinks an over-tall card to exactly the cap', () => {
    const factor = cardShrinkFactor(1200, 1200 - CHROME, 900);
    expect(CHROME + (1200 - CHROME) * factor).toBeCloseTo(900, 5);
  });

  it('takes the chrome out of the budget before scaling', () => {
    // Same chart, more chrome — the chart has to shrink further to pay for it.
    const light = cardShrinkFactor(1200, 1200 - 20, 900);
    const heavy = cardShrinkFactor(1200, 1200 - 200, 900);
    expect(heavy).toBeLessThan(light);
  });

  it('gives up when the chrome alone overruns the budget', () => {
    // Nothing a scale factor can do; shrinking the chart towards nothing
    // chasing it would be worse than the split it is avoiding.
    expect(cardShrinkFactor(1200, 100, 80)).toBe(1);
  });

  it('gives up on a card with no measurable chart in it', () => {
    expect(cardShrinkFactor(1200, 0, 900)).toBe(1);
  });
});

describe('the height cap and the page break together', () => {
  // Capping a chart card at a page is what keeps pageBreak's one fall-through
  // for a chart — a block taller than a page — out of reach.
  it('never splits a capped chart card, wherever on the page it lands', () => {
    const height = Math.floor(PAGE * MAX_CARD_PAGE_FILL);
    for (let top = 0; top <= PAGE; top += 7) {
      const card: Band = { top, bottom: top + height };
      const boundary = pageBreak(0, PAGE, CANVAS, [card]);
      const split = card.top < boundary && card.bottom > boundary;
      expect(split, `card at ${top}-${card.bottom} split at ${boundary}`).toBe(
        false,
      );
      // A break moved above the card still leaves a tenth of the page used.
      expect(boundary).toBeGreaterThanOrEqual(PAGE * (1 - MAX_CARD_PAGE_FILL));
    }
  });
});

describe('flattenForPrint', () => {
  /** Mounts `html` in a fresh root, flattens it, and returns the root. */
  function flatten(html: string): HTMLElement {
    const root = document.createElement('div');
    root.innerHTML = html;
    document.body.appendChild(root);
    flattenForPrint(root);
    root.remove();
    return root;
  }

  it('clears panel backgrounds but keeps chart and hidden text styling', () => {
    // Test: Backgrounds in the PDF.
    // Situation: A tinted panel, an inlined chart with a colored legend
    //   swatch, and a screen-reader-only span.
    // Expectation: Only the panel loses its background.
    const root = flatten(`
      <div id="panel" style="background-color: rgb(245, 250, 255)"></div>
      <div data-chart-inner="true">
        <i id="swatch" style="background-color: rgb(11, 87, 208)"></i>
      </div>
      <span id="hidden" class="sr-only" style="overflow: hidden"></span>
    `);
    const byId = (id: string) => root.querySelector<HTMLElement>(`#${id}`);

    expect(byId('panel')?.style.backgroundColor).toBe('transparent');
    expect(byId('panel')?.style.backgroundImage).toBe('none');
    expect(byId('swatch')?.style.backgroundColor).toBe('rgb(11, 87, 208)');
    expect(byId('hidden')?.style.overflow).toBe('hidden');
  });

  it('lets clipped text and wide tables show in full', () => {
    // Test: Text clipping in the PDF.
    // Situation: A scrolling table wrapper and a truncated line.
    // Expectation: Neither clips; the table fits the page and its cells wrap.
    const root = flatten(`
      <div class="markdown-body">
        <div id="frame" style="overflow-x: auto">
          <table style="min-width: 100%"><tr><td>84.0412195122</td></tr></table>
        </div>
        <span id="line" style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap">long</span>
      </div>
    `);
    const frame = root.querySelector<HTMLElement>('#frame');
    const line = root.querySelector<HTMLElement>('#line');
    const table = root.querySelector<HTMLElement>('table');
    const cell = root.querySelector<HTMLElement>('td');

    expect(frame?.style.overflow).toBe('visible');
    expect(line?.style.overflow).toBe('visible');
    expect(line?.style.whiteSpace).toBe('normal');
    expect(table?.style.width).toBe('100%');
    expect(cell?.style.overflowWrap).toBe('anywhere');
  });
});

describe('writePrintHeading', () => {
  it('replaces the header row label with the heading and lets the row grow', () => {
    // Test: The PDF heading.
    // Situation: A header row whose label shows the on-screen data label.
    // Expectation: The label's text becomes the heading, and its row's
    //   one-line height is released so a wrapped heading fits.
    const root = document.createElement('div');
    root.innerHTML = `
      <div class="header-row" style="height: 48px">
        <span class="print-heading">Overview of available data • 2 citations</span>
      </div>
    `;

    writePrintHeading(root, 'Life expectancy in Japan and Germany');

    const label = root.querySelector<HTMLElement>('.print-heading');
    expect(label?.textContent).toBe('Life expectancy in Japan and Germany');
    expect(label?.parentElement?.style.height).toBe('auto');
    // Larger than the 22px section headings it sits above.
    expect(label?.style.fontSize).toBe('26px');
  });
});

describe('stackChartsForPrint', () => {
  it('sets the chart tile and each of its rows to block layout', () => {
    // Test: Chart layout in the PDF.
    // Situation: A chart tile laid out as a flex column holding a grid row of
    //   two cards and a grid row of one card.
    // Expectation: The tile and both rows are set to `display: block`, so
    //   every card stacks at the full page width, and the cards keep their
    //   own display.
    const root = document.createElement('div');
    root.innerHTML = `
      <div class="dc-charts-container" style="display: flex">
        <div class="dc-charts-row" style="display: grid">
          <div class="dc-chart-card"></div>
          <div class="dc-chart-card"></div>
        </div>
        <div class="dc-charts-row" style="display: grid">
          <div class="dc-chart-card"></div>
        </div>
      </div>
    `;

    stackChartsForPrint(root);

    const container = root.querySelector<HTMLElement>('.dc-charts-container');
    const rows = Array.from(
      root.querySelectorAll<HTMLElement>('.dc-charts-row'),
    );
    expect(container?.style.display).toBe('block');
    expect(rows.map((row) => row.style.display)).toEqual(['block', 'block']);
    for (const card of root.querySelectorAll<HTMLElement>('.dc-chart-card')) {
      expect(card.style.display).toBe('');
    }
  });

  it('leaves a row hidden on screen out of the PDF', () => {
    // Test: A row whose charts all reported no data.
    // Situation: A chart tile holding a visible row and a row hidden by the
    //   `hidden` class, whose one card is hidden with inline `display: none`.
    // Expectation: Only the visible row is set to block layout; the hidden
    //   row keeps no inline display, so its `hidden` class still applies, and
    //   its card keeps `display: none`.
    const root = document.createElement('div');
    root.innerHTML = `
      <div class="dc-charts-container flex flex-col gap-6">
        <div class="dc-charts-row grid gap-6 grid-cols-1">
          <div class="dc-chart-card" id="shown"></div>
        </div>
        <div class="dc-charts-row hidden">
          <div class="dc-chart-card" id="empty" style="display: none"></div>
        </div>
      </div>
    `;

    stackChartsForPrint(root);

    const rows = Array.from(
      root.querySelectorAll<HTMLElement>('.dc-charts-row'),
    );
    expect(rows.map((row) => row.style.display)).toEqual(['block', '']);
    expect(root.querySelector<HTMLElement>('#empty')?.style.display).toBe(
      'none',
    );
    expect(root.querySelector<HTMLElement>('#shown')?.style.display).toBe('');
  });
});

describe('fileNameFor', () => {
  it('drops Latin accents and keeps other scripts whole', () => {
    // Test: File names for headings outside ASCII.
    // Situation: An accented Spanish heading, Japanese and Hindi ones whose
    //   words carry combining marks, and one with no letters at all.
    // Expectation: Latin accents fold, other scripts keep their marks, and
    //   an empty slug falls back to the default name.
    expect(fileNameFor('Población de México')).toBe('poblacion-de-mexico.pdf');
    expect(fileNameFor('日本のガス')).toBe('日本のガス.pdf');
    expect(fileNameFor('भारत की जनसंख्या')).toBe('भारत-की-जनसंख्या.pdf');
    expect(fileNameFor('?!')).toBe('data-commons-answer.pdf');
  });
});

describe('removeBlockFrames', () => {
  it('unframes blocks and their sections, but keeps table borders', () => {
    // Test: Borders and side padding in the PDF.
    // Situation: A padded section holding a bordered, padded block, a box
    //   bordered on one side only, a table with bordered cells, and a frame
    //   wrapping a table.
    // Expectation: The block loses its border and side padding, the section
    //   its side padding; the one-sided rule, the cell borders, and the
    //   table's frame stay.
    const frame =
      'border-top:1px solid #000;border-right:1px solid #000;' +
      'border-bottom:1px solid #000;border-left:1px solid #000;';
    const root = document.createElement('div');
    root.innerHTML = `
      <div id="section" style="padding-left:24px;padding-right:24px">
        <div id="block" style="${frame}padding-left:16px;padding-right:16px;padding-top:8px"></div>
        <div id="rule" style="border-bottom:1px solid #000"></div>
        <table><tbody><tr><td id="cell" style="${frame}"></td></tr></tbody></table>
        <div id="table-frame" style="${frame}"><table></table></div>
      </div>
    `;
    document.body.appendChild(root);
    removeBlockFrames(root);
    root.remove();

    const byId = (id: string) => root.querySelector<HTMLElement>(`#${id}`);
    expect(byId('block')?.style.borderTopWidth).toBe('0px');
    expect(byId('block')?.style.paddingLeft).toBe('0px');
    expect(byId('block')?.style.paddingTop).toBe('8px');
    expect(byId('section')?.style.paddingRight).toBe('0px');
    expect(byId('rule')?.style.borderBottom).toBe('1px solid #000');
    expect(byId('cell')?.style.borderLeftWidth).toBe('1px');
    expect(byId('table-frame')?.style.borderTopWidth).toBe('1px');
  });
});

describe('stackChartsForPrint on answer sections', () => {
  it('stacks the stats of a section above its chart at the full width', () => {
    // Test: Answer section layout in the PDF.
    // Situation: A section row that sets its stats beside its chart.
    // Expectation: The row is set to block layout.
    const root = document.createElement('div');
    root.innerHTML = '<div class="answer-pair" style="display: grid"></div>';

    stackChartsForPrint(root);

    expect(root.querySelector<HTMLElement>('.answer-pair')?.style.display).toBe(
      'block',
    );
  });
});

describe('addRulesForPrint', () => {
  it('rules off the heading and every section after the first block', () => {
    // Test: Horizontal rules in the PDF.
    // Situation: A heading row, then a body opening with a section, a
    //   paragraph, and a section holding a nested section.
    // Expectation: One rule under the heading row and one before the second
    //   top-level section; none before the first, which opens the body, and
    //   none before the nested one.
    const root = document.createElement('div');
    root.innerHTML = `
      <div id="row"><span class="print-heading">Title</span></div>
      <div id="body">
        <section id="first"></section>
        <p>Text</p>
        <section id="second"><p>Lead</p><section id="nested"></section></section>
      </div>
    `;

    addRulesForPrint(root);

    const tagBefore = (id: string) =>
      root.querySelector(`#${id}`)?.previousElementSibling?.tagName;
    expect(root.querySelector('#row')?.nextElementSibling?.tagName).toBe('HR');
    expect(tagBefore('first')).toBeUndefined();
    expect(tagBefore('second')).toBe('HR');
    expect(tagBefore('nested')).toBe('P');
    expect(root.querySelectorAll('hr')).toHaveLength(2);
  });
});

describe('inlineCharts', () => {
  /** A chart host whose shadow root holds `html`. */
  function chartHost(html: string): HTMLElement {
    const host = document.createElement('datacommons-line');
    host.attachShadow({ mode: 'open' }).innerHTML = html;
    return host;
  }
  /** A panel holding one chart card around `host`. */
  function panel(host: HTMLElement): HTMLElement {
    const root = document.createElement('div');
    const card = document.createElement('div');
    card.className = 'dc-chart-card';
    card.appendChild(host);
    root.appendChild(card);
    return root;
  }
  const DRAWN = (id: string) =>
    `<div class="chart-container"><svg id="${id}"></svg></div>`;

  it('prints the copy that redrew at page width', () => {
    // Test: The chart drawing the PDF carries.
    // Situation: The copy's chart drew, as did the on-screen chart.
    // Expectation: The copy's drawing replaces its host.
    const clone = panel(chartHost(DRAWN('redrawn')));
    const original = panel(chartHost(DRAWN('screen')));

    inlineCharts(clone, original);

    expect(clone.querySelector('datacommons-line')).toBeNull();
    expect(clone.querySelector('[data-chart-inner] #redrawn')).not.toBeNull();
    expect(clone.querySelector('#screen')).toBeNull();
  });

  it('falls back to the on-screen drawing when the copy is still loading', () => {
    // Test: A copy that did not finish redrawing.
    // Situation: The copy's chart is still loading; the on-screen one drew.
    // Expectation: The on-screen drawing stands in for it.
    const clone = panel(
      chartHost('<div class="chart-container loading"></div>'),
    );
    const original = panel(chartHost(DRAWN('screen')));

    inlineCharts(clone, original);

    expect(clone.querySelector('[data-chart-inner] #screen')).not.toBeNull();
  });
});

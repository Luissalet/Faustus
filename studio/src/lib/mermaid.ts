/**
 * Mermaid source → SVG text, drawn with the colours of the theme on screen.
 *
 * The library is large, so it loads the first time a diagram shows up and
 * never before. It keeps one global configuration: renders go one at a time.
 */
type Engine = (typeof import('mermaid'))['default'];

let loading: Promise<Engine> | null = null;
const engine = (): Promise<Engine> => (loading ??= import('mermaid').then((m) => m.default, (error) => {
  loading = null; // a failed download must not stick: the next diagram tries again
  throw error;
}));

/** A theme token as the engine can read it (`#rrggbb`): it parses neither `var()` nor `color-mix()`. */
function tokenReader(host: Element): (token: string) => string {
  const probe = document.createElement('span');
  probe.hidden = true;
  host.appendChild(probe);
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const read = (token: string) => {
    probe.style.color = `var(${token})`;
    const value = getComputedStyle(probe).color;
    if (!ctx) return value;
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = value;
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data;
    return '#' + [r, g, b].map((n) => n.toString(16).padStart(2, '0')).join('');
  };
  queueMicrotask(() => probe.remove());
  return read;
}

function themeVariables(host: Element): Record<string, string | boolean> {
  const c = tokenReader(host);
  const series = ['--fs-info', '--fs-success', '--fs-warning', '--fs-brand', '--fs-kind-config', '--fs-kind-component', '--fs-kind-pattern', '--fs-kind-feature'].map(c);
  const ink = c('--fs-canvas');
  const numbered = (name: string, from: number, values: string[]) => Object.fromEntries(values.map((v, i) => [`${name}${i + from}`, v]));
  return {
    darkMode: getComputedStyle(document.documentElement).colorScheme.includes('dark'),
    background: c('--fs-surface-1'),
    fontSize: '14px',
    primaryColor: c('--fs-surface-3'),
    primaryTextColor: c('--fs-text-1'),
    primaryBorderColor: c('--fs-border-strong'),
    secondaryColor: c('--fs-surface-2'),
    secondaryTextColor: c('--fs-text-1'),
    secondaryBorderColor: c('--fs-border-strong'),
    tertiaryColor: c('--fs-surface-1'),
    tertiaryTextColor: c('--fs-text-2'),
    tertiaryBorderColor: c('--fs-border'),
    textColor: c('--fs-text-1'),
    titleColor: c('--fs-text-1'),
    lineColor: c('--fs-text-3'),
    clusterBkg: c('--fs-surface-2'),
    clusterBorder: c('--fs-border'),
    edgeLabelBackground: c('--fs-surface-1'),
    noteBkgColor: c('--fs-surface-2'),
    noteTextColor: c('--fs-text-2'),
    noteBorderColor: c('--fs-border-strong'),
    errorBkgColor: c('--fs-surface-3'),
    errorTextColor: c('--fs-danger'),
    pieTitleTextColor: c('--fs-text-1'),
    pieLegendTextColor: c('--fs-text-2'),
    pieSectionTextColor: ink,
    pieStrokeColor: c('--fs-surface-1'),
    pieOuterStrokeColor: c('--fs-border'),
    ...numbered('pie', 1, series),
    ...numbered('cScale', 0, series),
    ...numbered('cScaleLabel', 0, series.map(() => ink)),
    ...numbered('git', 0, series),
    ...numbered('gitBranchLabel', 0, series.map(() => ink)),
  };
}

let queue: Promise<unknown> = Promise.resolve();
let count = 0;

/** Draws `code` with the tokens in force at `host`. Throws with the parser's own message when it is not valid. */
export function drawMermaid(code: string, host: Element): Promise<string> {
  const job = queue.then(async () => {
    const mermaid = await engine();
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      suppressErrorRendering: true,
      theme: 'base',
      themeVariables: themeVariables(host),
      fontFamily: getComputedStyle(host).fontFamily,
      // Plain SVG text: HTML labels do not survive outside a browser.
      htmlLabels: false,
      flowchart: { htmlLabels: false },
    });
    await mermaid.parse(code);
    // Laid out where it will be shown: the engine measures its text in the
    // page, and what `body` gives it (other spacing, or no box at all) cuts
    // labels or breaks the drawing.
    const box = document.createElement('div');
    box.className = 'fs-mermaid__measure';
    box.setAttribute('aria-hidden', 'true');
    host.appendChild(box);
    try {
      return (await mermaid.render(`fs-mermaid-${(count += 1)}`, code, box)).svg;
    } finally {
      box.remove();
    }
  });
  queue = job.catch(() => undefined);
  return job;
}

/** The drawing's own size, from its viewBox. */
export function svgSize(svg: string): { width: number; height: number } {
  const box = /viewBox="([^"]+)"/.exec(svg)?.[1].trim().split(/[\s,]+/).map(Number) ?? [];
  return { width: Math.ceil(box[2] || 600), height: Math.ceil(box[3] || 400) };
}

/** The SVG as a file of its own: real dimensions and the background it was
 *  coloured for, or light text ends up on a white page. */
export function standaloneSvg(svg: string, background: string): string {
  const root = new DOMParser().parseFromString(svg, 'text/html').querySelector('svg');
  if (!root) return svg;
  const { width, height } = svgSize(svg);
  const [x = 0, y = 0] = (root.getAttribute('viewBox') ?? '').split(/[\s,]+/).map(Number);
  root.setAttribute('width', String(width));
  root.setAttribute('height', String(height));
  root.removeAttribute('style');
  const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
  for (const [name, value] of Object.entries({ x, y, width, height, fill: background })) rect.setAttribute(name, String(value));
  root.insertBefore(rect, root.firstChild);
  return new XMLSerializer().serializeToString(root);
}

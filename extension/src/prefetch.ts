// Gallery prefetch for paged readers.
//
// On a paged reader only the current page is mounted, so a batch can never grow
// past what the reader has already laid out and every page costs a click plus a
// wait. The remaining pages exist only as links: each is fetched as its own
// document, its page image resolved, then translated and stored, so paging
// forward paints from the store instead of paying for a fresh request.
//
// Deliberately DOM-free of chrome.* so it runs under jsdom in unit tests.

export interface PrefetchJob {
  /** Page-image URL of one page number, or null when that page is unreadable. */
  resolve: (page: number) => Promise<string | null>;
  /** Translate and store one page image; false means this page failed. */
  translate: (url: string) => Promise<boolean>;
  /** True when the page is already translated and needs no request. */
  storeHas: (url: string) => boolean;
  /** Checked between pages, so a stop never waits for the current request. */
  shouldStop: () => boolean;
  onProgress?: (seen: number, total: number) => void;
}

export interface PrefetchTally {
  done: number;
  skipped: number;
  failed: number;
}

/** `/g/<id>` or `/g/<id>/<n>` — the gallery prefix plus the page in it. */
const PAGE_PATH = /^(\/[^/]+\/[^/]+)(?:\/(\d+))?\/?$/;

/**
 * Page numbers a gallery has ahead of the current page, from its own links.
 *
 * A reader links to its neighbours (previous, next, first, last), so the highest
 * page number in the document is the gallery's last page. Returns null when the
 * document shows nothing to fetch — a one-page gallery, or a host whose links
 * are not page numbers.
 */
export function galleryPages(
  doc: ParentNode,
  pathname: string,
): { prefix: string; current: number; last: number } | null {
  const match = PAGE_PATH.exec(pathname);
  if (!match) return null;
  const prefix = match[1];
  const current = Math.max(1, Number.parseInt(match[2] ?? "1", 10));
  const base = `${prefix}/`;
  let last = 0;
  for (const a of doc.querySelectorAll("a[href]")) {
    const href = a.getAttribute("href");
    if (!href) continue;
    let path: string;
    try {
      // Any base works: only the pathname is compared, and same-origin hrefs
      // keep their path either way.
      path = new URL(href, "https://gallery.invalid").pathname;
    } catch {
      continue;
    }
    if (!path.startsWith(base)) continue;
    const rest = path.slice(base.length).replace(/\/+$/, "");
    if (!/^\d+$/.test(rest)) continue;
    last = Math.max(last, Number(rest));
  }
  return last > current ? { prefix, current, last } : null;
}

/**
 * The reader document's page image.
 *
 * shortcut: the first raster <img> of the document is taken as the page, since
 * a reader document holds exactly one. Upgrade if a site puts a raster logo or
 * a comment avatar above the page.
 */
export function readerImageUrl(doc: ParentNode): string | null {
  for (const img of doc.querySelectorAll("img[src]")) {
    const src = img.getAttribute("src") ?? "";
    if (!/^https?:\/\//i.test(src)) continue;
    if (/\.svg(?:$|[?#])/i.test(src)) continue;
    return src;
  }
  return null;
}

/**
 * Translate `pages` in order, skipping what the store already holds and
 * continuing past failures: one unreadable page must not strand the rest of
 * the gallery.
 */
export async function prefetchPages(
  pages: readonly number[],
  job: PrefetchJob,
): Promise<PrefetchTally> {
  const tally: PrefetchTally = { done: 0, skipped: 0, failed: 0 };
  let seen = 0;
  for (const page of pages) {
    if (job.shouldStop()) break;
    const url = await job.resolve(page);
    if (url === null) {
      tally.failed += 1;
    } else if (job.storeHas(url)) {
      tally.skipped += 1;
    } else if (await job.translate(url)) {
      tally.done += 1;
    } else {
      tally.failed += 1;
    }
    seen += 1;
    job.onProgress?.(seen, pages.length);
  }
  return tally;
}

// The discovery pass and coverage accounting.
// Deliberately DOM-free of chrome.* so it runs under jsdom in unit tests.

import { isMangaCandidate, isVisibleCandidate } from "./discover";

export type Coverage = "complete" | "progressive";

export interface ScanOptions {
  wholeDocument: boolean;
  padPx: number;
  /**
   * Host-keyed subtrees to leave out of discovery (see `ignoredSubtrees` in
   * sites.ts). Comment-section images can pass every size filter, and their
   * containers carry no generic "comment" token, so the site itself declares
   * which selectors to skip. Empty on hosts with no entry.
   */
  ignoredSubtrees: readonly string[];
}

// Background-carried pages have no dedicated tag and carry no state attributes
// before their first translation, so the selector also matches any element whose
// inline style declares background-image — the only place a page bitmap can live
// for the paths this extension reads.
const SELECTOR = 'img, [style*="background-image"]';

/**
 * Candidates in DOM order, which is also reading order for every reader this
 * extension supports. Nothing here ranks by size or visibility: `prev_context`
 * is only correct if pages are translated in the order a person reads them.
 *
 * Note what this does NOT check: rendered size. `isVisibleCandidate` gates the
 * dispatch site, and a scan-time size filter would reject every unloaded lazy
 * image — its rect is still 0x0 — which is most of a lazy reader.
 */
export function scan(root: ParentNode, opts: ScanOptions): Element[] {
  const out: Element[] = [];
  const all = root instanceof Element && root.matches(SELECTOR)
    ? [root, ...root.querySelectorAll(SELECTOR)]
    : [...root.querySelectorAll(SELECTOR)];
  for (const el of all) {
    // `closest` matches the element itself too, so an ignored container takes
    // out everything nested under it, however deep. Skipped when empty so the
    // unconfigured-host path costs nothing and changes nothing.
    if (opts.ignoredSubtrees.length > 0 && opts.ignoredSubtrees.some((sel) => el.closest(sel))) continue;
    if (!isMangaCandidate(el)) continue;
    if (!opts.wholeDocument) {
      // Feeds and forums: stay near the viewport. A wider pass here would reach
      // every image the user has ever scrolled past in a channel.
      const r = el.getBoundingClientRect();
      if (r.bottom < -opts.padPx || r.top > window.innerHeight + opts.padPx) continue;
    }
    out.push(el);
  }
  return out;
}

/**
 * Whether an element that passed `scan` should be counted as work.
 *
 * `enqueue()` refuses an element whose rendered box is below the dispatch floor
 * (`isVisibleCandidate`), so a laid-out element under MIN_EDGE can never become
 * a translation: counting it would promise work that never happens. A 0x0 rect
 * is not that case — it means "not laid out yet", which is most of a lazy
 * reader, so those stay countable until the reader renders them.
 */
export function isCountableCandidate(el: Element): boolean {
  const r = el.getBoundingClientRect();
  return !(r.width > 0 || r.height > 0) || isVisibleCandidate(el);
}

/**
 * Tracks whether every page of a chapter has been *observed*, which is not the
 * same as whether the document has been fully walked.
 *
 * The caller owns that judgement because only it knows whether its reader has a
 * notion of "end of chapter": a virtualised strip that recycles nodes cannot
 * distinguish "that was the last page" from "the next one has not mounted yet".
 * Guessing here would let a lazy reader claim a whole chapter is translated when
 * half of it has never been rendered, so completeness is asserted, never inferred.
 *
 * Not DOM-aware by design: it keys on source URLs, so a page the reader remounts
 * under a new node is still counted once.
 */
export function trackCoverage(): {
  accept(url: string): void;
  finishTraversal(): void;
  state(): Coverage;
  size(): number;
} {
  const seen = new Set<string>();
  let finished = false;
  return {
    accept(url: string): void {
      // Only a genuinely new URL reopens coverage. Rediscovery re-offers the
      // same URLs constantly, and treating that as new work would mean
      // "complete" could never persist between scans.
      if (seen.has(url)) return;
      seen.add(url);
      finished = false;
    },
    finishTraversal(): void {
      finished = true;
    },
    state(): Coverage {
      return finished ? "complete" : "progressive";
    },
    /** Distinct pages observed. This is what the HUD may present as a total. */
    size(): number {
      return seen.size;
    },
  };
}
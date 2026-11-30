// Translated images, keyed by the URL the page was served from.
//
// Keying by DOM element does not survive a paged reader: MangaDex unmounts the
// <img> (or reassigns its src) when the reader advances, so an element-keyed map
// is destroyed exactly when the user is most likely to come back to a page. The
// reader identifies a page by URL, and that URL outlives the node, so the store
// does too — coming back to page 3 re-applies the existing blob instantly instead
// of paying for the translation again.

import type { Block } from "./types";

/**
 * The heavy half of a finished page: everything an in-place edit needs to
 * re-render locally.
 *
 * Retained for the most recent pages only. An object URL already pins one
 * full-page PNG per entry; the inpainted bitmap is a second one, so it is
 * capped far below the URL cap and dropped for older pages, which a paged
 * reader still re-applies from the URL alone.
 */
export interface PageDetail {
  /** Full-page PNG with the text erased, the canvas base of a local re-render. */
  inpaintedBlob?: Blob;
  /** Blocks of the finished response, so an edit re-lays-out without a request. */
  blocks?: Block[];
}

export interface StoreEntry extends PageDetail {
  objectUrl: string;
  /** The site URL this page first resolved to, preserved across node re-creation. */
  sourceUrl: string;
  /** Stable page identity when the source URL is not enough (MangaDex). */
  stableKey?: string;
}

/** A lookup for callers holding only an element's blob attribute. */
export interface StoreHit {
  url: string;
  entry: StoreEntry;
}

/**
 * Pages whose heavy detail is retained. The plan's per-tab bound is 20 pages of
 * edit history against the 200 entries the URL map holds.
 */
const DETAIL_MAX = 20;

export interface StoreOptions {
  /**
   * Entries retained before the least recently used one is evicted. A chapter is
   * tens of pages and an object URL pins a full-page PNG in memory, so this is
   * the bound on how much translated art one tab can hold.
   */
  max?: number;
  /** Overridable so tests need no real object URLs. */
  revoke?: (objectUrl: string) => void;
}

export class TranslationStore {
  /** url -> entry. Map iteration order is the LRU order: oldest first. */
  private readonly byUrl = new Map<string, StoreEntry>();
  /** Stable page identity -> url. Kept out of Object.keys so no element identity leaks in. */
  readonly #byStable = new Map<string, string>();
  private readonly max: number;
  private readonly revoke: (objectUrl: string) => void;

  constructor(opts: StoreOptions = {}) {
    this.max = opts.max ?? 200;
    this.revoke = opts.revoke ?? ((u) => URL.revokeObjectURL(u));
  }

  get size(): number {
    return this.byUrl.size;
  }

  has(url: string): boolean {
    return this.byUrl.has(url);
  }

  /** The object URL for `url`, and a mark that this page is in active use. */
  get(url: string): string | undefined {
    return this.getEntry(url)?.objectUrl;
  }

  /** The full entry for `url`, and a mark that this page is in active use. */
  getEntry(url: string): StoreEntry | undefined {
    const hit = this.byUrl.get(url);
    if (hit === undefined) return undefined;
    // Re-insert to move the entry to the end of the iteration order, so a reader
    // the user keeps paging back to is the last one evicted.
    this.byUrl.delete(url);
    this.byUrl.set(url, hit);
    return hit;
  }

  /** The entry whose stable page identity matches, if it is still cached. */
  getByStable(stableKey: string): StoreEntry | undefined {
    const url = this.#byStable.get(stableKey);
    return url === undefined ? undefined : this.getEntry(url);
  }

  /** The page an object URL belongs to, for callers that only have the attribute. */
  find(objectUrl: string): StoreHit | undefined {
    for (const [url, entry] of this.byUrl) {
      if (entry.objectUrl === objectUrl) return { url, entry };
    }
    return undefined;
  }

  set(
    url: string,
    objectUrl: string,
    detail: PageDetail = {},
    stableKey?: string,
  ): void {
    // The same page may be remounted under a new site blob URL. Replacing the
    // old entry here keeps one translation per content hash, not one per URL.
    if (stableKey !== undefined) {
      const previous = this.#byStable.get(stableKey);
      if (previous !== undefined && previous !== url) this.delete(previous);
    }
    // Replacing a page drops the blob it superseded; keeping it would pin a
    // full-page PNG that nothing can reach again.
    this.delete(url);
    this.byUrl.set(url, {
      objectUrl,
      sourceUrl: url,
      ...detail,
      ...(stableKey === undefined ? {} : { stableKey }),
    });
    if (stableKey !== undefined) this.#byStable.set(stableKey, url);
    while (this.byUrl.size > this.max) {
      const oldest = this.byUrl.keys().next();
      if (oldest.done) return;
      this.delete(oldest.value);
    }
    this.trimDetails();
  }

  delete(url: string): void {
    const existing = this.byUrl.get(url);
    if (existing === undefined) return;
    this.byUrl.delete(url);
    if (existing.stableKey !== undefined) {
      const mapped = this.#byStable.get(existing.stableKey);
      if (mapped === url) this.#byStable.delete(existing.stableKey);
    }
    this.revoke(existing.objectUrl);
  }

  clear(): void {
    for (const entry of this.byUrl.values()) this.revoke(entry.objectUrl);
    this.byUrl.clear();
    this.#byStable.clear();
  }

  /**
   * Drop the heavy half of every entry past the detail cap. The most recent
   * detailed entries keep it, so the page the user is reading — and any page
   * they paged back to, which `get` moved to the end — stays editable.
   */
  private trimDetails(): void {
    let kept = 0;
    for (const url of [...this.byUrl.keys()].reverse()) {
      const entry = this.byUrl.get(url);
      if (!entry || (entry.inpaintedBlob === undefined && entry.blocks === undefined)) continue;
      if (kept < DETAIL_MAX) {
        kept++;
        continue;
      }
      delete entry.inpaintedBlob;
      delete entry.blocks;
    }
  }
}
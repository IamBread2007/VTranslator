// Reader corrections, persisted in chrome.storage.local.
//
// The in-tab TranslationStore dies with the document, so on its own an edit is
// lost on reload, navigation, a new tab or eviction. Each correction is kept
// here, keyed by the page's persistent identity, and merged onto the server's
// fresh blocks the next time the page is translated.
//
// Block identity is the exact box plus the exact OCR source: the block the
// reader clicked and the text they corrected. Never the id (a reading-order
// position the server renumbers) and never the machine translation.
//
// No DOM use: this runs in the content script, which is a classic script, so no
// import.meta and no top-level await either.

import type { Block, Box } from "./types";

export const EDIT_KEY_PREFIX = "mtEdit:";
/** Edit records may use up to this many bytes of the 10 MiB storage.local quota. */
export const EDIT_BYTE_BUDGET = 4 * 1024 * 1024;
/** Longest correction that is saved; a longer one stays on screen until reload. */
const MAX_EDIT_CHARS = 2000;

export interface BlockEdit {
  /** Block.box at edit time (integer page px): identity part 1. */
  box: Box;
  /** Block.source (OCR text) at edit time: identity part 2. */
  source: string;
  /** The reader's corrected translation; "" is a real edit that erases the block. */
  text: string;
}

export interface PageEdits {
  /** Schema version; any other value is ignored on read. */
  v: 1;
  /** Date.now() of the last save for this page, the eviction order. */
  at: number;
  edits: BlockEdit[];
}

/**
 * Persistent identity of a page: the store's stable key, else an http(s) URL.
 * blob: URLs die with the document, so such pages stay session-only (null).
 */
export function editPageKey(stableKey: string | undefined | null, url: string): string | null {
  if (stableKey) return stableKey;
  return /^https?:/i.test(url) ? url : null;
}

/** Same block: identical box and identical OCR source. Never id, never machine text. */
function sameBlock(a: { box: Box; source: string }, b: { box: Box; source: string }): boolean {
  return a.source === b.source && a.box.x === b.box.x && a.box.y === b.box.y &&
    a.box.w === b.box.w && a.box.h === b.box.h;
}

/** Fresh server blocks with saved corrections applied. Pure; never mutates its input. */
export function mergeEdits(blocks: readonly Block[], edits: readonly BlockEdit[]): Block[] {
  return blocks.map((b) => {
    const hit = edits.find((e) => sameBlock(e, b));
    return hit ? { ...b, translation: hit.text } : b;
  });
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null;
}

function isBox(v: unknown): v is Box {
  return isRecord(v) && Number.isInteger(v.x) && Number.isInteger(v.y) &&
    Number.isInteger(v.w) && Number.isInteger(v.h);
}

function isBlockEdit(v: unknown): v is BlockEdit {
  return isRecord(v) && isBox(v.box) && typeof v.source === "string" && typeof v.text === "string";
}

/**
 * Stored values are untrusted, as in settings.ts: an older or hand-edited
 * record is narrowed rather than cast. A bad entry is dropped on its own, so it
 * cannot take the page's other corrections with it.
 */
function narrowPageEdits(raw: unknown): PageEdits | null {
  if (!isRecord(raw) || raw.v !== 1 || typeof raw.at !== "number" || !Number.isFinite(raw.at)) {
    return null;
  }
  if (!Array.isArray(raw.edits)) return null;
  // Copied field by field so nothing unknown rides along into the next save.
  const edits = raw.edits.filter(isBlockEdit).map((e) => ({
    box: { x: e.box.x, y: e.box.y, w: e.box.w, h: e.box.h },
    source: e.source,
    text: e.text,
  }));
  return { v: 1, at: raw.at, edits };
}

/** Saved corrections applied to `blocks`. Any storage failure returns `blocks` unchanged. */
export async function restoreEdits(pageKey: string | null, blocks: Block[]): Promise<Block[]> {
  if (pageKey === null) return blocks;
  try {
    const key = EDIT_KEY_PREFIX + pageKey;
    const rec = narrowPageEdits((await chrome.storage.local.get(key))[key]);
    return rec ? mergeEdits(blocks, rec.edits) : blocks;
  } catch (err) {
    console.warn("MT: saved edits unavailable:", err);
    return blocks;
  }
}

/**
 * Every save in this content script runs through this chain. A save is a
 * read-modify-write of the page's record, so two quick commits would otherwise
 * read the same record and the later write would drop the earlier edit.
 */
let saveChain: Promise<void> = Promise.resolve();

/**
 * Record one correction. `blocks` is the page as just rendered: saved edits that
 * match none of its blocks are stale (the server re-read the page) and are pruned.
 */
export function saveEdit(
  pageKey: string | null,
  blocks: readonly Block[],
  edit: BlockEdit,
  opts: { now?: number; budget?: number } = {},
): Promise<void> {
  if (pageKey === null) return Promise.resolve();
  const key = EDIT_KEY_PREFIX + pageKey;
  const run = saveChain.then(() => writeEdit(key, blocks, edit, opts));
  // One failed save must not stop the saves queued behind it.
  saveChain = run.catch(() => undefined);
  return run;
}

async function writeEdit(
  key: string,
  blocks: readonly Block[],
  edit: BlockEdit,
  opts: { now?: number; budget?: number },
): Promise<void> {
  // Eviction drops the oldest records until the total fits, so one record over
  // the budget on its own would delete every saved correction, itself included.
  // No speech bubble needs more; the caller keeps the edit on screen until reload.
  if (edit.text.length > MAX_EDIT_CHARS) throw new Error("edit too long to save");
  const stored = narrowPageEdits((await chrome.storage.local.get(key))[key]);
  const kept = (stored?.edits ?? []).filter(
    (e) => !sameBlock(e, edit) && blocks.some((b) => sameBlock(e, b)),
  );
  const rec: PageEdits = { v: 1, at: opts.now ?? Date.now(), edits: [...kept, edit] };
  await chrome.storage.local.set({ [key]: rec });
  // The record is stored by now; a failed clean-up must not report it as lost.
  await evictEdits(opts.budget ?? EDIT_BYTE_BUDGET).catch((err) => console.warn("MT: edit eviction failed:", err));
}

/** Chrome's own quota measure: the key's length plus the UTF-8 JSON of its value. */
function itemBytes(key: string, value: unknown): number {
  return key.length + new TextEncoder().encode(JSON.stringify(value)).length;
}

/**
 * Remove the least recently saved edit records until they fit `budget`.
 *
 * Only keys under EDIT_KEY_PREFIX are ever removed: the provider profile stays.
 * profile share this storage area and must survive any amount of editing.
 */
async function evictEdits(budget: number): Promise<void> {
  // The cheap gate: all of storage.local fits, so the edit records do too. The
  // full scan below runs only once the area as a whole is over budget.
  if ((await chrome.storage.local.getBytesInUse(null)) <= budget) return;
  const all = await chrome.storage.local.get(null);
  const records = Object.entries(all)
    .filter(([key]) => key.startsWith(EDIT_KEY_PREFIX))
    .map(([key, value]) => ({
      key,
      bytes: itemBytes(key, value),
      // An unreadable record is the first to go.
      at: narrowPageEdits(value)?.at ?? 0,
    }))
    .sort((a, b) => a.at - b.at);
  let total = records.reduce((sum, r) => sum + r.bytes, 0);
  const drop: string[] = [];
  for (const r of records) {
    if (total <= budget) break;
    drop.push(r.key);
    total -= r.bytes;
  }
  if (drop.length > 0) await chrome.storage.local.remove(drop);
}

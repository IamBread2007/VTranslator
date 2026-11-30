// Decision for "the site changed the src of an image we already handled".
// Pure DOM module so it runs under jsdom: content.ts owns the queue, the blob
// map, and every chrome.* surface, and none of those may execute at import.
// Exported here because both the MutationObserver and its tests read the same
// attribute contract.

export const STATE = "data-mt-state";
export const ORIG_SRC = "data-mt-original-src";
export const ORIG_SRCSET = "data-mt-original-srcset";
// A <source srcset> inside <picture> outranks the <img>'s own src, so swapIn
// strips it. This keeps a record of each sibling <source srcset>; nothing
// restores it (peek uses ORIG_SRC, a site swap drops it).
export const ORIG_SOURCE_SRCSET = "data-mt-original-source-srcset";

/** The <source> siblings that compete with an <img> for what the browser shows. */
export function pictureSources(img: HTMLImageElement): HTMLSourceElement[] {
  const pic = img.parentElement;
  if (!(pic instanceof HTMLPictureElement)) return [];
  return [...pic.children].filter((c): c is HTMLSourceElement => c instanceof HTMLSourceElement);
}

// Background-carried pages (Pixiv paints each page as a div's background-image):
// the previous inline background-image is saved here while our composed blob is
// on screen, mirroring ORIG_SRC for the img path.
export const ORIG_BG = "data-mt-original-bg";
// Where our own background blob is stashed while the original is shown.
// Exported because the MutationObserver in content.ts must treat a style change
// during the show-original pause as ours, not as a site swap.
export const HIDDEN_BG = "data-mt-hidden-bg";
// The object URL currently painted onto this element. Element-level, not the
// URL-keyed lifetime: this only exists so "show original" can put the same blob
// back on mouseup, and so detaching an element forgets which blob it held.
// store.ts owns when a blob is actually released.
export const APPLIED_BLOB = "data-mt-blob";

/**
 Replace a background element's page image with our composed blob.

 Only the background-image property is touched, never the style attribute as a
 whole: the same inline style carries scroll-snap-align, direction and
 scroll-snap-stop that the reader needs for paging, and rewriting the attribute
 would wipe them. The previous value is saved per property so "show original"
 can put it back.
 */
export function applyBackgroundSwap(el: HTMLElement, objectUrl: string): void {
  const prev = el.style.backgroundImage;
  // Only the first swap saves the site's page. A re-swap — the in-place edit
  // re-rendering a page — would otherwise save our own previous blob as the
  // original, and "show original" could never return to the site's art.
  if (prev && !el.getAttribute(ORIG_BG)) el.setAttribute(ORIG_BG, prev);
  noteOwnStyleWrite(el);
  el.style.backgroundImage = `url("${objectUrl}")`;
}

/** Show the saved original background, stashing our blob for the way back. */
export function restoreOriginalBackground(el: HTMLElement): void {
  const orig = el.getAttribute(ORIG_BG);
  if (!orig) return;
  const ours = el.style.backgroundImage;
  noteOwnStyleWrite(el);
  el.style.backgroundImage = orig;
  if (ours) el.setAttribute(HIDDEN_BG, ours);
}

/** Put our composed background blob back after "show original". */
export function reapplyTranslatedBackground(el: HTMLElement): void {
  const hidden = el.getAttribute(HIDDEN_BG);
  if (!hidden) return;
  noteOwnStyleWrite(el);
  el.style.backgroundImage = hidden;
  el.removeAttribute(HIDDEN_BG);
}

// Style mutations our own swap/show-original produced. The MutationObserver
// consumes this set before inspecting records so a site-driven background
// change is never mistaken for ours (and vice versa): bookkeeping cleared on
// our own write would break "show original" mid-hold.
let ownStyleWrites = new Set<Element>();

/** Record that el's background-image was written by this extension. */
function noteOwnStyleWrite(el: Element): void {
  ownStyleWrites.add(el);
}

/** Elements we wrote to since the last call; clears the set. */
export function takeOwnStyleWrites(): Set<Element> {
  const taken = ownStyleWrites;
  ownStyleWrites = new Set();
  return taken;
}

/**
 * Whether an img attribute value on a translated page is our own peek or
 * release rather than the site swapping the page.
 *
 * Peek writes the saved original back and release writes our blob back. The
 * URL scheme says nothing: on a plain http(s) site the original is an ordinary
 * URL, and treating it as a site swap wiped the translation mid-hold. Every
 * other src still reaches onSiteSourceSwap.
 */
export function isOwnImageWrite(el: HTMLImageElement, attr: string, value: string | null): boolean {
  // Peek and release only touch a page still showing our blob; a node that
  // lost data-mt-blob (detachEl) is the site's again, whatever it writes.
  if (el.getAttribute(STATE) !== "done" || !el.hasAttribute(APPLIED_BLOB)) return false;
  if (attr === "src") {
    // Removing src is never ours; null would otherwise match a dropped data-mt-blob.
    return !!value && (value === el.getAttribute(APPLIED_BLOB) || value === el.getAttribute(ORIG_SRC));
  }
  // Peek restores the saved srcset; release removes it.
  if (attr === "srcset") return !value || value === el.getAttribute(ORIG_SRCSET);
  return false;
}

/**
 * Reset an image whose source the site replaced after we translated it.
 * Returns whether this record concerned the extension, so the caller can tell
 * "stale translation cleared" apart from "an image we never touched".
 *
 * It never queues work: translation starts only from an explicit user trigger,
 * otherwise a site lazy-loader swapping src would silently re-run the pipeline.
 * A pending image is left untouched because its translate request is in flight;
 * dropping it would leak the in-progress job and the blob it is about to own.
 *
 * The site's new source is what stays on screen: re-applying our saved
 * data-mt-original-src would fight the loader that just swapped it, so the
 * bookkeeping attributes are dropped and the element is left as a plain image.
 */
/**
 * Clear a settled retryable state before an explicit user retry.
 *
 * Discovery refuses STATE=empty (see isMangaCandidate), so the deliberate retry
 * paths — per-image chip, HUD summary, context-menu "Dịch ảnh này" — must clear
 * the state before enqueueing or the page is dropped as settled. Errors share
 * the same chip affordance and are equally retryable.
 *
 * Returns whether a retryable state was cleared, so callers can drop the chip
 * only when there was one. Pending and done are never unlocked.
 */
export function resetForRetry(el: Element): boolean {
  const state = el.getAttribute(STATE);
  if (state !== "error" && state !== "empty") return false;
  el.removeAttribute(STATE);
  return true;
}

export function onSiteSourceSwap(
  el: HTMLElement,
  revokeBlob: (el: HTMLElement) => void,
): boolean {
  const state = el.getAttribute(STATE);
  // "empty" is settled too: the unreadable-page chip must not outlive the art
  // it was anchored to when the site loads a new source into the same node.
  if (state !== "done" && state !== "error" && state !== "empty") return false;
  revokeBlob(el);
  el.removeAttribute(STATE);
  el.removeAttribute(ORIG_SRC);
  el.removeAttribute(ORIG_SRCSET);
  if (el instanceof HTMLImageElement) {
    for (const source of pictureSources(el)) source.removeAttribute(ORIG_SOURCE_SRCSET);
  }
  // imgs never carry these attributes, so the removals are no-ops on the img path.
  el.removeAttribute(ORIG_BG);
  el.removeAttribute(HIDDEN_BG);
  return true;
}

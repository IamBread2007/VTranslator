// One shadow root for every node the extension injects into a page.
//
// Light-DOM nodes lose to ordinary reader-site CSS in ways no inline style can
// fix: a transformed <body> becomes the containing block of every fixed
// overlay (the pill ends up at the end of a long strip), a full-page overlay
// added later wins on tree order at the same z-index, and plain rules such as
// `div:empty{display:none}` reach properties we never set. Page CSS cannot
// cross a shadow boundary, the host pins itself from the shadow root with
// :host !important rules (no inline style for user-origin ad-block CSS to
// match), and the top layer puts it above any z-index and outside any transformed
// ancestor (Investigation B measured each case).
//
// The root is open on purpose. CSS isolation is the same in both modes; a
// closed root would only hide the controls from page scripts, which is not the
// defence against them, and would blind the integration suite's locators.

/**
 * Host CSS, applied inside the shadow root as `:host`. Kept out of the style
 * attribute: user-origin ad-block rules such as `[style*="z-index:"]{display:none!important}`
 * hide any host whose inline style carries that substring (and CSSOM expands
 * `all: initial` in an inline style to every longhand, z-index included), while
 * user-origin !important outranks inline !important. Shadow-tree !important
 * still beats page rules and leaves no style attribute to match.
 */
export const HOST_CSS = `
:host {
  all: initial !important;
  display: block !important;
  position: fixed !important;
  inset: 0 !important;
  margin: 0 !important;
  padding: 0 !important;
  border: 0 !important;
  background: none !important;
  overflow: visible !important;
  pointer-events: none !important;
  z-index: 2147483647 !important;
}
[data-mt-overlay] {
  z-index: 2147483647;
}
.mt-edit {
  z-index: 2147483647;
}
`;

export interface UiRoot {
  /** The <mt-ui> element on <html>. Events from inside the root reach page listeners retargeted to it. */
  host: HTMLElement;
  root: ShadowRoot;
}

const mounted = new WeakMap<Document, UiRoot>();
const styled = new WeakSet<ShadowRoot>();

function ensureHostStyle(root: ShadowRoot): void {
  if (styled.has(root)) return;
  styled.add(root);
  if (typeof CSSStyleSheet === "function" && Array.isArray(root.adoptedStyleSheets)) {
    const sheet = new CSSStyleSheet();
    try {
      sheet.replaceSync(HOST_CSS);
      root.adoptedStyleSheets = [...root.adoptedStyleSheets, sheet];
      return;
    } catch (err) {
      console.warn("mt-ui: adopted host stylesheet rejected, using <style> tag:", err);
    }
  }
  const tag = root.ownerDocument.createElement("style");
  tag.setAttribute("data-mt-host-css", "1");
  tag.textContent = HOST_CSS;
  root.appendChild(tag);
}

/**
 * The document's UI root, mounted on first use.
 *
 * There is only ever one host per document. A page that removes or moves it
 * gets the same host back on <html> on the next call: the HUD, overlay and
 * editor hold on to the root they were built with, so a new host would leave
 * them all detached. The host itself is pointer-transparent, so each control
 * opts back in to clicks.
 */
export function uiRoot(doc: Document = document): UiRoot {
  const known = mounted.get(doc);
  if (known) {
    // A move is a removal and an insertion, so it hides the popover just as a
    // removal does while the host stays connected.
    if (known.host.parentNode !== doc.documentElement) {
      doc.documentElement.appendChild(known.host);
      // Removing a popover hides it, so it is shown again.
      promote(known.host);
    }
    return known;
  }

  const host = doc.createElement("mt-ui");
  doc.documentElement.appendChild(host);
  const root = host.attachShadow({ mode: "open" });
  ensureHostStyle(root);
  promote(host);
  const ui = { host, root };
  mounted.set(doc, ui);
  return ui;
}

/**
 * Lift the host into the top layer. The top layer outranks every z-index and
 * is not positioned by transformed ancestors; a manual popover is never
 * light-dismissed. jsdom has no popover API.
 */
function promote(host: HTMLElement): void {
  if (typeof host.showPopover !== "function") return;
  host.setAttribute("popover", "manual");
  host.showPopover();
}

// Font face registration shared by the service worker renderer and the page HUD.
//
// Faces are built from fetched bytes rather than a CSS url(): service workers
// have no DOM to parse CSS in, and a page's font-src CSP blocks a url() load but
// not a FontFace constructed from an ArrayBuffer. Content scripts bundle this
// module, so it must stay free of ./layout and its wasm glue.

/**
 * The project's Vietnamese-covering face, under a name of our own so a page's
 * "Be Vietnam Pro" can never stand in for it. The HUD, the editor and the
 * renderer's narration style all use it.
 */
export const HUD_FONT_FAMILY = "MT Be Vietnam Pro";
/** HUD_FONT_FAMILY's files under the extension's fonts/ directory. */
export const HUD_FONT_REGULAR = "BeVietnamPro-Regular.woff2";
export const HUD_FONT_BOLD = "BeVietnamPro-Bold.woff2";

/** Fetch a font file and add it to `fonts` once it has loaded. */
export async function registerFace(
  fonts: FontFaceSet,
  family: string,
  weight: number,
  url: string,
): Promise<void> {
  const buf = await (await fetch(url)).arrayBuffer();
  const face = new FontFace(family, buf, { weight: String(weight) });
  await face.load();
  fonts.add(face);
}

const pageFonts = new WeakSet<Document>();

/**
 * Register the HUD's HUD_FONT_FAMILY faces (400 and 700) in `doc`, once.
 *
 * FontFaceSet is per document, so the faces also apply inside a shadow root in
 * that document, where an @font-face rule would be ignored. Fire-and-forget: a
 * failed load leaves the pill on its fallback stack. Skipped where there is no
 * extension runtime, as in the jsdom unit tests.
 */
export function ensurePageFonts(doc: Document): void {
  if (pageFonts.has(doc)) return;
  if (typeof chrome === "undefined" || !chrome.runtime?.getURL) return;
  pageFonts.add(doc);
  registerPageFonts(doc.fonts).catch((err: unknown) => {
    console.warn("mt-fonts: HUD font failed to load, using the fallback stack:", err);
  });
}

async function registerPageFonts(fonts: FontFaceSet): Promise<void> {
  await Promise.all([
    registerFace(fonts, HUD_FONT_FAMILY, 400, chrome.runtime.getURL(`fonts/${HUD_FONT_REGULAR}`)),
    registerFace(fonts, HUD_FONT_FAMILY, 700, chrome.runtime.getURL(`fonts/${HUD_FONT_BOLD}`)),
  ]);
}

// @vitest-environment jsdom
// The page's HUD font registration, with every browser font API stubbed: jsdom
// has no FontFace and no document.fonts, and the extension has no runtime here.
import { afterEach, describe, expect, it, vi } from "vitest";
import { ensurePageFonts, HUD_FONT_BOLD, HUD_FONT_FAMILY, HUD_FONT_REGULAR } from "../src/fonts";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** A document of its own: the once-per-document guard has seen the shared one. */
function freshDocument(): { doc: Document; add: ReturnType<typeof vi.fn> } {
  const doc = document.implementation.createHTMLDocument("fonts");
  const add = vi.fn();
  Object.defineProperty(doc, "fonts", { value: { add }, configurable: true });
  return { doc, add };
}

function stubRuntime(fetchImpl: (url: string) => Promise<Response>): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn(fetchImpl);
  vi.stubGlobal("chrome", { runtime: { getURL: (path: string) => `chrome-extension://mt/${path}` } });
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal(
    "FontFace",
    class {
      constructor(
        readonly family: string,
        readonly source: ArrayBuffer,
        readonly descriptors: { weight: string },
      ) {}
      load(): Promise<this> {
        return Promise.resolve(this);
      }
    },
  );
  return fetchMock;
}

/** Let the fire-and-forget registration finish. */
async function settle(): Promise<void> {
  for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 0));
}

describe("ensurePageFonts", () => {
  it("fetches each weight once per document, however often it is called", async () => {
    const fetchMock = stubRuntime(async () => new Response(new ArrayBuffer(8)));
    const { doc, add } = freshDocument();

    ensurePageFonts(doc);
    ensurePageFonts(doc);
    await settle();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls.map(([url]) => url).sort()).toEqual([
      `chrome-extension://mt/fonts/${HUD_FONT_BOLD}`,
      `chrome-extension://mt/fonts/${HUD_FONT_REGULAR}`,
    ]);
    const faces = add.mock.calls.map(([face]) => face as { family: string; descriptors: { weight: string } });
    expect(faces.map((f) => f.family)).toEqual([HUD_FONT_FAMILY, HUD_FONT_FAMILY]);
    expect(faces.map((f) => f.descriptors.weight).sort()).toEqual(["400", "700"]);
  });

  it("warns once and does not throw when a font file cannot be fetched", async () => {
    stubRuntime(async () => {
      throw new TypeError("Failed to fetch");
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const { doc, add } = freshDocument();

    expect(() => ensurePageFonts(doc)).not.toThrow();
    await settle();

    expect(warn).toHaveBeenCalledTimes(1);
    expect(add).not.toHaveBeenCalled();
  });
});

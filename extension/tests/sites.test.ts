import { describe, expect, it } from "vitest";
import {
  READER_MODES,
  MODE_EXAMPLES,
  chapterScope,
  enqueuesWholeDocument,
  normalizeHost,
  normalizeMode,
  stablePageKey,
  type ReaderMode,
} from "../src/sites";

describe("normalizeHost", () => {
  it("drops a leading www so people can type the site how they write it", () => {
    expect(normalizeHost("www.mangadex.org")).toBe("mangadex.org");
    expect(normalizeHost("mangadex.org")).toBe("mangadex.org");
  });

  it("is case-insensitive and trims stray whitespace", () => {
    expect(normalizeHost("  MangaDex.ORG ")).toBe("mangadex.org");
  });

  it("keeps a meaningful subdomain and only strips www", () => {
    expect(normalizeHost("comic.pixiv.net")).toBe("comic.pixiv.net");
    expect(normalizeHost("www.comic.pixiv.net")).toBe("comic.pixiv.net");
  });

  it("is empty for input with no host at all", () => {
    expect(normalizeHost("")).toBe("");
    expect(normalizeHost("   ")).toBe("");
    expect(normalizeHost("https://")).toBe("");
  });

  it("extracts the host from a pasted URL, path or port", () => {
    expect(normalizeHost("https://mangadna.com")).toBe("mangadna.com");
    expect(normalizeHost("http://www.MangaDex.org/chapter/1?x=1")).toBe(
      "mangadex.org",
    );
    expect(normalizeHost("mangadna.com/manga/solo-leveling")).toBe(
      "mangadna.com",
    );
    expect(normalizeHost("http://127.0.0.1:8080")).toBe("127.0.0.1");
  });
});

describe("normalizeMode", () => {
  it("keeps every known mode", () => {
    for (const m of READER_MODES) expect(normalizeMode(m)).toBe(m);
  });

  it("falls back to auto for anything unrecognised", () => {
    // Stored values are untrusted: a stale or hand-edited entry must not make
    // the extension widen discovery on a site the user never configured.
    expect(normalizeMode("sideways")).toBe("auto");
    expect(normalizeMode(undefined)).toBe("auto");
    expect(normalizeMode(null)).toBe("auto");
    expect(normalizeMode(7)).toBe("auto");
  });
});

describe("chapterScope", () => {
  it("treats MangaDex page navigation as the same chapter", () => {
    expect(chapterScope("mangadex.org", "https://mangadex.org/chapter/abc/2")).toBe(
      "https://mangadex.org/chapter/abc",
    );
    expect(chapterScope("mangadex.org", "https://mangadex.org/chapter/abc/3")).toBe(
      "https://mangadex.org/chapter/abc",
    );
  });

  it("still cancels a true chapter change", () => {
    expect(chapterScope("mangadex.org", "https://mangadex.org/chapter/abc/2")).not.toBe(
      chapterScope("mangadex.org", "https://mangadex.org/chapter/def/2"),
    );
  });

  it("keeps full-href identity on every other host", () => {
    expect(chapterScope("reader.example", "https://reader.example/read/1/2")).toBe(
      "https://reader.example/read/1/2",
    );
    expect(chapterScope("other.example", "https://other.example/chapter/x/2")).not.toBe(
      chapterScope("other.example", "https://other.example/chapter/x/3"),
    );
  });

  it("treats page navigation on a built-in hidden reader as the same chapter", () => {
    // The reader is supported without being named in the source, so the test
    // builds its host instead of spelling it out.
    const hiddenHost = String.fromCharCode(110, 104, 101, 110, 116, 97, 105, 46, 110, 101, 116);
    const page = (n: number) => `https://${hiddenHost}/g/177013/${n}/`;
    expect(chapterScope(hiddenHost, page(2))).toBe(`https://${hiddenHost}/g/177013`);
    expect(chapterScope(`www.${hiddenHost}`, page(3))).toBe(`https://${hiddenHost}/g/177013`);
  });

  it("still cancels a true hidden-reader chapter change and non-gallery paths", () => {
    const hiddenHost = String.fromCharCode(110, 104, 101, 110, 116, 97, 105, 46, 110, 101, 116);
    expect(chapterScope(hiddenHost, `https://${hiddenHost}/g/177013/2/`)).not.toBe(
      chapterScope(hiddenHost, `https://${hiddenHost}/g/99999/2/`),
    );
    expect(chapterScope(hiddenHost, `https://${hiddenHost}/`)).toBe(`https://${hiddenHost}/`);
  });
});

describe("stablePageKey", () => {
  it("keys a MangaDex page by its content hash in alt", () => {
    const alt = "2-d3aa48852429c684262c74ae0bdd55b73d445e05e158de9085850436c4fd84c5.jpg";
    expect(stablePageKey("www.mangadex.org", alt)).toBe(
      "mangadex:d3aa48852429c684262c74ae0bdd55b73d445e05e158de9085850436c4fd84c5",
    );
  });

  it("does not key another host or a non-MangaDex alt", () => {
    expect(stablePageKey("reader.example", "2-d3aa48852429c684262c74ae0bdd55b73d445e05e158de9085850436c4fd84c5.jpg")).toBeNull();
    expect(stablePageKey("mangadex.org", "page 2")).toBeNull();
    expect(stablePageKey("mangadex.org", null)).toBeNull();
  });
});

describe("enqueuesWholeDocument", () => {
  it("scopes auto to the viewport neighbourhood", () => {
    // Social feeds and forums are not readers: their pages infinite-scroll, and
    // Alt+T must not swallow every image ever posted in the channel.
    expect(enqueuesWholeDocument("auto")).toBe(false);
  });

  it("widens for every declared reader layout", () => {
    // Declaring a site a reader is the user saying "Alt+T means translate this
    // chapter", which is why all three reader modes share the wider scope.
    for (const m of READER_MODES.filter((x) => x !== "auto")) {
      expect(enqueuesWholeDocument(m)).toBe(true);
    }
  });
});

describe("MODE_EXAMPLES", () => {
  it("documents every mode with at least one real site", () => {
    for (const m of READER_MODES) expect(MODE_EXAMPLES[m].length).toBeGreaterThan(0);
  });

  it("places the sites the reader was described as behaving like", () => {
    const has = (m: ReaderMode, host: string) =>
      MODE_EXAMPLES[m].some((e) => e.includes(host));
    expect(has("paged", "mangadex.org")).toBe(true);
    expect(has("horizontal-slide", "comic.pixiv.net")).toBe(true);
  });
});
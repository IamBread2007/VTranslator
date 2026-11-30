// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { galleryPages, prefetchPages, readerImageUrl } from "../src/prefetch";

const parse = (html: string) => new DOMParser().parseFromString(html, "text/html");

describe("galleryPages", () => {
  it("finds the last page from the reader's own links", () => {
    // Shape captured from the real reader: cover, prev, next and last-page links.
    const doc = parse(`
      <a href="/g/123/">cover</a>
      <a href="/g/123/1/">prev</a>
      <a href="/g/123/3/">next</a>
      <a href="/g/123/34/">last</a>
      <a href="/g/other/9/">another gallery</a>
    `);
    expect(galleryPages(doc, "/g/123/2/")).toEqual({
      prefix: "/g/123",
      current: 2,
      last: 34,
    });
  });

  it("treats the bare gallery URL as page 1", () => {
    const doc = parse(`<a href="/g/123/4/">next</a>`);
    expect(galleryPages(doc, "/g/123/")).toEqual({ prefix: "/g/123", current: 1, last: 4 });
  });

  it("has nothing to fetch on the last page or without page links", () => {
    expect(galleryPages(parse(`<a href="/g/123/33/">prev</a>`), "/g/123/34/")).toBeNull();
    expect(galleryPages(parse(`<a href="/g/123/">cover</a>`), "/g/123/1/")).toBeNull();
  });

  it("ignores a path that is not a gallery", () => {
    expect(galleryPages(parse(`<a href="/g/1/2/">x</a>`), "/read/1/2")).toBeNull();
  });
});

describe("readerImageUrl", () => {
  it("skips vector chrome and returns the page bitmap", () => {
    const doc = parse(`
      <img src="https://host.invalid/logo.svg">
      <img src="https://cdn.invalid/galleries/4202942/2.webp">
    `);
    expect(readerImageUrl(doc)).toBe("https://cdn.invalid/galleries/4202942/2.webp");
  });

  it("returns null when the document holds no raster image", () => {
    expect(readerImageUrl(parse(`<img src="https://host.invalid/logo.svg">`))).toBeNull();
    expect(readerImageUrl(parse(`<img src="data:image/png;base64,AA">`))).toBeNull();
    expect(readerImageUrl(parse(`<p>no image</p>`))).toBeNull();
  });
});

describe("prefetchPages", () => {
  it("translates in order, skipping stored pages and counting failures", async () => {
    const tried: number[] = [];
    const stored = new Set(["u3"]);
    const tally = await prefetchPages([2, 3, 4, 5], {
      resolve: async (n) => (n === 4 ? null : `u${n}`),
      translate: async (url) => {
        tried.push(Number(url.slice(1)));
        return url !== "u5";
      },
      storeHas: (url) => stored.has(url),
      shouldStop: () => false,
    });
    expect(tried).toEqual([2, 5]);
    expect(tally).toEqual({ done: 1, skipped: 1, failed: 2 });
  });

  it("stops between pages when asked", async () => {
    let calls = 0;
    const tally = await prefetchPages([2, 3, 4], {
      resolve: async (n) => `u${n}`,
      translate: async () => {
        calls += 1;
        return true;
      },
      storeHas: () => false,
      shouldStop: () => calls >= 1,
    });
    expect(calls).toBe(1);
    expect(tally.done).toBe(1);
  });

  it("reports progress after every page", async () => {
    const progress: [number, number][] = [];
    await prefetchPages([2, 3], {
      resolve: async (n) => `u${n}`,
      translate: async () => true,
      storeHas: () => false,
      shouldStop: () => false,
      onProgress: (seen, total) => progress.push([seen, total]),
    });
    expect(progress).toEqual([
      [1, 2],
      [2, 2],
    ]);
  });
});

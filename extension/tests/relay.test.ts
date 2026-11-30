import { afterEach, describe, expect, it, vi } from "vitest";

import { needsPageBytes, readPageImage, setPagePixelCapture } from "../src/relay";

const BLOB_URL = "blob:https://mangadex.org/1e2f3a4b";

function blobResponse(bytes: Uint8Array, type: string): Response {
  // TS 7 types a bare Uint8Array as possibly SharedArrayBuffer-backed.
  return new Response(new Blob([bytes as BlobPart], { type }));
}

afterEach(() => {
  setPagePixelCapture(null);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("needsPageBytes", () => {
  it("is true only for the page-scoped blob scheme", () => {
    expect(needsPageBytes(BLOB_URL)).toBe(true);
    expect(needsPageBytes("https://uploads.mangadex.org/data/a.png")).toBe(false);
    expect(needsPageBytes("data:image/png;base64,AAAA")).toBe(false);
  });
});

describe("readPageImage", () => {
  it("reads a blob URL in the page and returns base64 bytes plus mime", async () => {
    const bytes = new Uint8Array([0, 1, 2, 255]);
    const fetchMock = vi.fn(async () => blobResponse(bytes, "image/png"));
    vi.stubGlobal("fetch", fetchMock);

    await expect(readPageImage(BLOB_URL)).resolves.toEqual({
      // btoa(String.fromCharCode(0, 1, 2, 255))
      b64: "AAEC/w==",
      mime: "image/png",
    });
    // The page's own credentials are what MangaDex checks; the worker has none.
    expect(fetchMock).toHaveBeenCalledWith(BLOB_URL, { credentials: "include" });
  });

  it("rasterizes a mime the server may not decode into png once", async () => {
    const source = new Uint8Array([9, 8, 7]);
    const png = new Uint8Array([1, 2, 3, 4]);
    const close = vi.fn();
    const drawImage = vi.fn();
    const convertToBlob = vi.fn(async () => new Blob([png], { type: "image/png" }));
    vi.stubGlobal("fetch", async () => blobResponse(source, "image/avif"));
    vi.stubGlobal("createImageBitmap", async () => ({ width: 2, height: 3, close }));
    vi.stubGlobal(
      "OffscreenCanvas",
      class {
        constructor(
          readonly width: number,
          readonly height: number,
        ) {}
        getContext() {
          return { drawImage };
        }
        convertToBlob = convertToBlob;
      },
    );

    await expect(readPageImage(BLOB_URL)).resolves.toEqual({
      b64: "AQIDBA==",
      mime: "image/png",
    });
    expect(drawImage).toHaveBeenCalled();
    expect(convertToBlob).toHaveBeenCalledWith({ type: "image/png" });
    expect(close).toHaveBeenCalled();
  });

  it("names the page-side fetch failure, because the worker is not involved", async () => {
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("Failed to fetch");
    });

    await expect(readPageImage(BLOB_URL)).rejects.toThrow(/trong trang.*blob/i);
  });

  it("rejects an HTTP failure instead of relaying an error page", async () => {
    vi.stubGlobal("fetch", async () => new Response("nope", { status: 403 }));

    await expect(readPageImage(BLOB_URL)).rejects.toThrow(/HTTP 403/);
  });
});

describe("readPageImage canvas fallback", () => {
  function fakeImg(
    currentSrc: string,
    naturalWidth = 760,
    naturalHeight = 1200,
  ): HTMLImageElement {
    return { currentSrc, naturalWidth, naturalHeight } as unknown as HTMLImageElement;
  }

  it("captures the decoded element pixels when the blob URL was revoked", async () => {
    const img = fakeImg(BLOB_URL);
    const png = new Uint8Array([5, 6, 7]);
    const capture = vi.fn(async () => new Blob([png as BlobPart], { type: "image/png" }));
    setPagePixelCapture(capture);
    // A revoked URL is indistinguishable from any other unreachable blob here:
    // fetch rejects even though the <img> still shows the decoded page.
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("Failed to fetch");
    });

    await expect(readPageImage(BLOB_URL, img)).resolves.toEqual({
      // btoa(String.fromCharCode(5, 6, 7))
      b64: "BQYH",
      mime: "image/png",
    });
    expect(capture).toHaveBeenCalledWith(img);
  });

  it("falls back to the element when the blob URL answers with an error status", async () => {
    const img = fakeImg(BLOB_URL);
    const capture = vi.fn(async () => new Blob([new Uint8Array([1]) as BlobPart]));
    setPagePixelCapture(capture);
    vi.stubGlobal("fetch", async () => new Response("revoked", { status: 404 }));

    await expect(readPageImage(BLOB_URL, img)).resolves.toEqual({
      b64: "AQ==",
      mime: "image/png",
    });
    expect(capture).toHaveBeenCalledWith(img);
  });

  it("never captures a cross-origin http(s) image, where the canvas would be tainted", async () => {
    const img = fakeImg("https://uploads.mangadex.org/data/abc.png");
    const capture = vi.fn(async () => new Blob([new Uint8Array([1]) as BlobPart]));
    setPagePixelCapture(capture);
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("Failed to fetch");
    });

    await expect(readPageImage(BLOB_URL, img)).rejects.toThrow(/trong trang.*blob/i);
    expect(capture).not.toHaveBeenCalled();
  });

  it("rasterizes the element at its natural size through the browser canvas pipeline", async () => {
    const img = fakeImg(BLOB_URL, 760, 1200);
    const png = new Uint8Array([5, 6, 7]);
    const close = vi.fn();
    const drawImage = vi.fn();
    const sizes: Array<[number, number]> = [];
    const convertToBlob = vi.fn(async () => new Blob([png as BlobPart], { type: "image/png" }));
    const createImageBitmapMock = vi.fn(async () => ({ width: 380, height: 600, close }));
    vi.stubGlobal("createImageBitmap", createImageBitmapMock);
    vi.stubGlobal(
      "OffscreenCanvas",
      class {
        constructor(
          readonly width: number,
          readonly height: number,
        ) {
          sizes.push([width, height]);
        }
        getContext() {
          return { drawImage };
        }
        convertToBlob = convertToBlob;
      },
    );
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("Failed to fetch");
    });

    await expect(readPageImage(BLOB_URL, img)).resolves.toEqual({
      b64: "BQYH",
      mime: "image/png",
    });
    expect(createImageBitmapMock).toHaveBeenCalledWith(img);
    // The element's rendered bitmap size wins over the ImageBitmap defaults.
    expect(sizes).toEqual([[760, 1200]]);
    expect(drawImage).toHaveBeenCalled();
    expect(convertToBlob).toHaveBeenCalledWith({ type: "image/png" });
    expect(close).toHaveBeenCalled();
  });

  it("uses a DOM canvas and toBlob when OffscreenCanvas is unavailable", async () => {
    const img = fakeImg(BLOB_URL, 40, 60);
    const png = new Uint8Array([5, 6, 7]);
    const close = vi.fn();
    const drawImage = vi.fn();
    const toBlob = vi.fn((cb: BlobCallback, type?: string) => {
      cb(new Blob([png as BlobPart], { type }));
    });
    const canvas = {
      width: 0,
      height: 0,
      getContext: () => ({ drawImage }),
      toBlob,
    };
    // Unit tests run under node (no DOM); the capture tail only needs this API.
    const createElement = vi.fn(() => canvas);
    vi.stubGlobal("document", { createElement });
    vi.stubGlobal("createImageBitmap", async () => ({ width: 40, height: 60, close }));
    vi.stubGlobal("OffscreenCanvas", undefined);
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("Failed to fetch");
    });

    await expect(readPageImage(BLOB_URL, img)).resolves.toEqual({
      b64: "BQYH",
      mime: "image/png",
    });
    expect(createElement).toHaveBeenCalledWith("canvas");
    expect(canvas.width).toBe(40);
    expect(canvas.height).toBe(60);
    expect(toBlob).toHaveBeenCalledWith(expect.any(Function), "image/png");
    expect(close).toHaveBeenCalled();
  });

  it("reports a page-side read failure when the element cannot be rasterized", async () => {
    const img = fakeImg(BLOB_URL);
    setPagePixelCapture(async () => {
      throw new Error("InvalidStateError: image is broken");
    });
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("Failed to fetch");
    });

    await expect(readPageImage(BLOB_URL, img)).rejects.toThrow(/trong trang.*blob/i);
  });
});

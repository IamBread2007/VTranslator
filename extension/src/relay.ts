// Page-context image reading for URLs the MV3 service worker cannot resolve.
//
// MangaDex (and readers like it) paint pages from page-scoped `blob:` URLs. A
// blob URL belongs to the document that created it, so `fetch()` from the
// background worker fails deterministically — retrying can never help. The
// content script reads those bytes where they are resolvable and hands them to
// the worker, which then only has to talk to the local server.

import type { ImageBytes } from "./types";

// Formats the server's PIL build decodes directly. Anything else (AVIF, HDR,
// SVG…) is rasterized once in the page, where the browser already has a decoder,
// so the server never has to guess.
const RELAY_MIMES = new Set(["image/jpeg", "image/png", "image/webp"]);

const CHUNK = 0x8000;

/** Whether `url` must be read in the page instead of by the service worker. */
export function needsPageBytes(url: string): boolean {
  return url.startsWith("blob:");
}

/**
 * Read a page-scoped image URL and return its bytes for the worker.
 *
 * `img` is the element currently displaying the page. Some readers revoke the
 * object URL as soon as the bitmap has decoded (a memory optimization); the
 * bytes are then gone even in the page, while the decoded pixels stay in the
 * element. In that case the fetch fails and we rasterize those pixels instead.
 *
 * Throws a message that names the page-context failure: the worker never sees
 * this fetch, so "Failed to fetch" alone would send the user looking at the
 * server instead of the reader.
 */
export async function readPageImage(
  url: string,
  img?: HTMLImageElement | null,
): Promise<ImageBytes> {
  let resp: Response;
  try {
    // Same credentials as the page itself: blob URLs still pass through the
    // reader's service worker on some sites.
    resp = await fetch(url, { credentials: "include" });
  } catch {
    return fromElementPixels(url, img, new Error("Không tải được ảnh trong trang (blob)"));
  }
  if (!resp.ok) {
    return fromElementPixels(
      url,
      img,
      new Error(`Không tải được ảnh trong trang (HTTP ${resp.status})`),
    );
  }
  let blob: Blob;
  try {
    blob = await resp.blob();
  } catch {
    return fromElementPixels(url, img, new Error("Không tải được ảnh trong trang (blob)"));
  }
  if (blob.size === 0) {
    return fromElementPixels(url, img, new Error("Ảnh trong trang rỗng (blob)"));
  }

  let mime = blob.type;
  if (!RELAY_MIMES.has(mime)) {
    blob = await toPng(blob);
    mime = "image/png";
  }
  return { b64: await toBase64(blob), mime };
}

/**
 * Fallback for a blob whose URL no longer resolves (revoked after decode).
 *
 * Only a page-scoped `blob:` is guaranteed same-origin with this document, so
 * only then is drawing the element onto a canvas taint-free. An http(s) bitmap
 * would taint the canvas; those URLs stay on the worker's fetch path.
 */
async function fromElementPixels(
  url: string,
  img: HTMLImageElement | null | undefined,
  cause: Error,
): Promise<ImageBytes> {
  if (!needsPageBytes(url) || !img || !img.currentSrc.startsWith("blob:")) throw cause;
  let blob: Blob;
  try {
    blob = await pagePixelCapture(img);
  } catch {
    // createImageBitmap rejects for a broken/undecodable element; name the
    // page-side failure rather than leaking a DOMException to the chip.
    throw new Error("Không tải được ảnh trong trang (blob)");
  }
  if (blob.size === 0) throw new Error("Ảnh trong trang rỗng (blob)");
  return { b64: await toBase64(blob), mime: "image/png" };
}

export type PagePixelCapture = (img: HTMLImageElement) => Promise<Blob>;

/** Rasterize the already-decoded <img>; the only browser-specific tail. */
async function captureElementPixels(img: HTMLImageElement): Promise<Blob> {
  const bitmap = await createImageBitmap(img);
  try {
    return await bitmapToPng(
      bitmap,
      img.naturalWidth || bitmap.width,
      img.naturalHeight || bitmap.height,
    );
  } finally {
    bitmap.close();
  }
}

let pagePixelCapture: PagePixelCapture = captureElementPixels;

/**
 * Replace the pixel-capture implementation. Tests need this seam because jsdom
 * has neither `createImageBitmap` nor a 2d canvas; production never calls it.
 */
export function setPagePixelCapture(fn: PagePixelCapture | null): void {
  pagePixelCapture = fn ?? captureElementPixels;
}

async function toPng(blob: Blob): Promise<Blob> {
  let bitmap: ImageBitmap | undefined;
  try {
    bitmap = await createImageBitmap(blob);
    return await bitmapToPng(bitmap, bitmap.width, bitmap.height);
  } catch {
    throw new Error("Không xử lý được ảnh trong trang (blob)");
  } finally {
    bitmap?.close();
  }
}

async function bitmapToPng(bitmap: ImageBitmap, width: number, height: number): Promise<Blob> {
  if (!width || !height) throw new Error("image has no pixels");
  if (typeof OffscreenCanvas !== "undefined") {
    const canvas = new OffscreenCanvas(width, height);
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("no 2d context");
    ctx.drawImage(bitmap, 0, 0);
    return await canvas.convertToBlob({ type: "image/png" });
  }
  // Older engines have no OffscreenCanvas; the DOM canvas produces the same PNG.
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("no 2d context");
  ctx.drawImage(bitmap, 0, 0);
  return await new Promise<Blob>((resolve, reject) => {
    canvas.toBlob(
      (out) => (out ? resolve(out) : reject(new Error("toBlob failed"))),
      "image/png",
    );
  });
}

/**
 * Base64 in bounded chunks.
 *
 * `String.fromCharCode(...bytes)` on a multi-megabyte page overflows the spread
 * argument list; a per-chunk conversion keeps peak memory to one chunk of the
 * input plus the encoded string the message needs anyway.
 */
async function toBase64(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += CHUNK) {
    binary += String.fromCharCode(...bytes.subarray(i, i + CHUNK));
  }
  return btoa(binary);
}

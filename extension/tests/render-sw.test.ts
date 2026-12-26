import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  blobToB64,
  patchInpaintedCrop,
  patchRenderViaSw,
  pngBlob,
  renderViaSw,
} from "../src/render";
import type { Block } from "../src/types";

// The content-side half of the render relay. The worker's canvas/wasm path is
// exercised by the integration suite; these cases pin the message contract and
// the byte-level round trip that carries a multi-MB page through it.

const sendMessage = vi.fn();

beforeEach(() => {
  sendMessage.mockReset();
  (globalThis as unknown as { chrome: unknown }).chrome = {
    runtime: { sendMessage },
  };
});

afterEach(() => {
  delete (globalThis as { chrome?: unknown }).chrome;
});

function block(id: number): Block {
  return {
    id,
    box: { x: 0, y: 0, w: 100, h: 100 },
    render_box: { x: 0, y: 0, w: 100, h: 100 },
    kind: "text_bubble",
    source: "",
    translation: "xin chào",
    style: {
      color: "#000000",
      stroke_color: "#ffffff",
      stroke_width: 0,
      font_px: 20,
      font: "dialogue",
    },
  };
}

describe("blobToB64", () => {
  it("round-trips bytes through pngBlob", async () => {
    const bytes = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x00, 0xff, 0x7f]);
    const b64 = await blobToB64(new Blob([bytes], { type: "image/png" }));

    expect(b64).toBe(Buffer.from(bytes).toString("base64"));
    expect(new Uint8Array(await pngBlob(b64).arrayBuffer())).toEqual(bytes);
  });

  it("encodes blobs larger than one chunk without padding drift", async () => {
    // Two full chunks plus a byte: a per-chunk btoa would insert padding at
    // every boundary and corrupt every byte after the first 0x8000.
    const bytes = new Uint8Array(0x8000 * 2 + 1);
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = i % 251;

    const b64 = await blobToB64(new Blob([bytes]));

    expect(b64).toBe(Buffer.from(bytes).toString("base64"));
    expect(new Uint8Array(await pngBlob(b64).arrayBuffer())).toEqual(bytes);
  });
});

describe("renderViaSw", () => {
  it("sends the render contract and returns the composite plus overflows", async () => {
    const composed = Buffer.from([1, 2, 3, 4]).toString("base64");
    const blocks = [block(7)];
    sendMessage.mockResolvedValue({ b64: composed, overflows: [[7, 12]] });

    const result = await renderViaSw("inpainted-page-b64", blocks);

    expect(sendMessage).toHaveBeenCalledWith({
      type: "render",
      inpaintedB64: "inpainted-page-b64",
      blocks,
    });
    expect(result.overflows).toEqual([[7, 12]]);
    expect(result.blob.type).toBe("image/png");
    expect(new Uint8Array(await result.blob.arrayBuffer())).toEqual(new Uint8Array([1, 2, 3, 4]));
  });

  it("surfaces the worker's reason instead of a generic port error", async () => {
    // The background catches renderPage's CompileError and replies with its
    // message; the page must throw that text so the chip can display it.
    sendMessage.mockResolvedValue({ error: "layout wasm failed to load" });

    await expect(renderViaSw("inpainted-page-b64", [block(1)])).rejects.toThrow(
      "layout wasm failed to load",
    );
  });

  it("preserves overflow pairs as [blockId, minPx]", async () => {
    sendMessage.mockResolvedValue({
      b64: Buffer.from([0]).toString("base64"),
      overflows: [
        [3, 10],
        [9, 18],
      ],
    });

    const { overflows } = await renderViaSw("inpainted-page-b64", [block(3), block(9)]);

    expect(overflows).toEqual([
      [3, 10],
      [9, 18],
    ]);
  });
});

describe("patchInpaintedCrop", () => {
  it("pastes the crop at cropBox over the base and closes both bitmaps", async () => {
    const baseBlob = new Blob(["base"]);
    const cropBlob = new Blob(["crop"]);
    const outBlob = new Blob(["patched"], { type: "image/png" });
    const closed: string[] = [];
    const base = { name: "base", width: 400, height: 600, close: vi.fn(() => closed.push("base")) };
    const crop = { name: "crop", width: 50, height: 60, close: vi.fn(() => closed.push("crop")) };
    const createImageBitmap = vi.fn(async (blob: Blob) => (blob === baseBlob ? base : crop));
    const draws: unknown[][] = [];
    const convertToBlob = vi.fn(async (opts: { type: string }) => {
      expect(opts).toEqual({ type: "image/png" });
      return outBlob;
    });
    class FakeCanvas {
      constructor(
        readonly width: number,
        readonly height: number,
      ) {}
      getContext() {
        return { drawImage: (...args: unknown[]) => draws.push(args) };
      }
      convertToBlob(opts: { type: string }) {
        return convertToBlob(opts);
      }
    }
    vi.stubGlobal("createImageBitmap", createImageBitmap);
    vi.stubGlobal("OffscreenCanvas", FakeCanvas);
    try {
      const result = await patchInpaintedCrop(baseBlob, { x: 12, y: 34, w: 56, h: 78 }, cropBlob);

      expect(result).toBe(outBlob);
      expect(createImageBitmap).toHaveBeenNthCalledWith(1, baseBlob);
      expect(createImageBitmap).toHaveBeenNthCalledWith(2, cropBlob);
      expect(draws).toEqual([
        [base, 0, 0],
        [crop, 12, 34, 56, 78],
      ]);
      expect(closed).toEqual(["crop", "base"]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("closes the base bitmap when decoding the crop fails", async () => {
    const baseBlob = new Blob(["base"]);
    const cropBlob = new Blob(["crop"]);
    const baseClose = vi.fn();
    const base = { width: 10, height: 10, close: baseClose };
    const createImageBitmap = vi.fn(async (blob: Blob) => {
      if (blob === baseBlob) return base;
      throw new Error("invalid crop");
    });
    vi.stubGlobal("createImageBitmap", createImageBitmap);
    vi.stubGlobal(
      "OffscreenCanvas",
      class {
        getContext() {
          return { drawImage: vi.fn() };
        }
        convertToBlob() {
          return Promise.resolve(new Blob());
        }
      },
    );
    try {
      await expect(
        patchInpaintedCrop(baseBlob, { x: 0, y: 0, w: 5, h: 5 }, cropBlob),
      ).rejects.toThrow("invalid crop");
      expect(baseClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("patchRenderViaSw", () => {
  it("sends the patch-render contract and decodes both PNGs", async () => {
    const rendered = Buffer.from([5, 6, 7]);
    const inpainted = Buffer.from([8, 9]);
    const blocks = [block(11)];
    const cropBox = { x: 10, y: 20, w: 30, h: 40 };
    sendMessage.mockResolvedValue({
      b64: rendered.toString("base64"),
      inpaintedB64: inpainted.toString("base64"),
      overflows: [[11, 9]],
    });

    const result = await patchRenderViaSw("page-b64", cropBox, "crop-b64", blocks);

    expect(sendMessage).toHaveBeenCalledWith({
      type: "patch-render",
      inpaintedB64: "page-b64",
      cropBox,
      cropInpaintedB64: "crop-b64",
      blocks,
    });
    expect(new Uint8Array(await result.blob.arrayBuffer())).toEqual(new Uint8Array(rendered));
    expect(new Uint8Array(await result.inpaintedBlob.arrayBuffer())).toEqual(
      new Uint8Array(inpainted),
    );
    expect(result.overflows).toEqual([[11, 9]]);
  });

  it("surfaces the worker's error message", async () => {
    sendMessage.mockResolvedValue({ error: "composite failed" });

    await expect(
      patchRenderViaSw("page-b64", { x: 0, y: 0, w: 10, h: 10 }, "crop-b64", [block(1)]),
    ).rejects.toThrow("composite failed");
  });
});

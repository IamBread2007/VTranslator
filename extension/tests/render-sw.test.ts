import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { blobToB64, pngBlob, renderViaSw } from "../src/render";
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

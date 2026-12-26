import { HUD_FONT_BOLD, HUD_FONT_FAMILY, HUD_FONT_REGULAR, registerFace } from "./fonts";
import { ensureLayoutWasm, fitText, type Measure } from "./layout";
import type { Block, Box } from "./types";

export const FONT_FILES: Record<Block["style"]["font"], string> = {
  dialogue: "PatrickHand-Regular.woff2",
  shout: "Bangers-Regular.woff2",
  narration: HUD_FONT_REGULAR,
};

// Centered narration uses the real bold face; prose uses the regular face.
const BOLD_FILE = HUD_FONT_BOLD;

export const FAMILY: Record<Block["style"]["font"], string> = {
  dialogue: "MT Patrick Hand",
  shout: "MT Bangers",
  narration: HUD_FONT_FAMILY,
};

/**
 * Service workers have no DOM, so faces are registered as FontFace objects
 * from fetched bytes rather than parsed from CSS.
 */
export async function ensureFonts(): Promise<void> {
  // SAFETY: the FontFaceSet lives on document in pages (content script) and on
  // the global in service workers; lib.dom types it only on Document.
  const g = globalThis as unknown as {
    document?: { fonts: FontFaceSet };
    fonts?: FontFaceSet;
  };
  const fonts = g.document?.fonts ?? g.fonts;
  if (!fonts) throw new Error("FontFaceSet unavailable in this realm");
  const entries = Object.entries(FAMILY) as [Block["style"]["font"], string][];
  await Promise.all([
    ...entries.map(([role, family]) =>
      registerFace(fonts, family, 400, chrome.runtime.getURL(`fonts/${FONT_FILES[role]}`)),
    ),
    registerFace(fonts, FAMILY.narration, 700, chrome.runtime.getURL(`fonts/${BOLD_FILE}`)),
  ]);
}

/** Canvas measures with the exact face the renderer will draw. */
function makeMeasure(family: string, weight: number): Measure {
  const ctx = new OffscreenCanvas(1, 1).getContext("2d")!;
  return (text: string, px: number) => {
    ctx.font = `${weight} ${px}px "${family}"`;
    return ctx.measureText(text).width;
  };
}

/**
 * Server font_px describes the source bubble, not the target: a 72px clamp
 * would force Vietnamese (often longer) into unreadably small text on tall
 * pages. Geometry and the hint are both lower bounds; 180px is the hard cap.
 */
export function fontBounds(block: Block): { minPx: number; maxPx: number } {
  const { h } = block.render_box;
  const geometricMax = Math.max(16, Math.floor(h * 0.8));
  const hintedMax = Math.max(16, Math.floor(block.style.font_px * 1.6));
  const maxPx = Math.min(180, Math.max(geometricMax, hintedMax));
  const minPx = Math.max(10, Math.min(18, Math.floor(h * 0.08)));
  return { minPx, maxPx };
}

export interface ComposeOptions {
  /** Called once per block that cannot fit at minPx. */
  onOverflow?: (blockId: number, minPx: number) => void;
}

/** The response's base64 PNG as a Blob; the shared decode for render and edit. */
export function pngBlob(base64Png: string): Blob {
  const bytes = Uint8Array.from(atob(base64Png), (c) => c.charCodeAt(0));
  return new Blob([bytes], { type: "image/png" });
}

/** Binary-string chunks stay below the engine's String.fromCharCode argument limit. */
const B64_CHUNK = 0x8000;

/**
 * Base64 of a Blob's bytes, for posting across a runtime message.
 *
 * `btoa` encodes a binary string, not a byte array. Building that string with
 * one `String.fromCharCode(...bytes)` call throws a RangeError on multi-MB page
 * bitmaps, so the string is accumulated in chunks and encoded once at the end.
 * The chunk size deliberately ignores the 3-byte base64 quanta: every byte is
 * appended before any encoding happens, so no padding appears mid-stream.
 */
export async function blobToB64(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += B64_CHUNK) {
    binary += String.fromCharCode(...bytes.subarray(i, i + B64_CHUNK));
  }
  return btoa(binary);
}

/** Reply of the worker's `render` op; also the shape content decodes. */
export interface RenderReply {
  b64: string;
  overflows: [number, number][];
}

/**
 * Composite the page in the extension's service worker.
 *
 * WebAssembly compilation in a content-script isolated world is governed by the
 * page's CSP. Reader sites such as MangaDex ship `script-src 'strict-dynamic'`
 * with no `wasm-unsafe-eval`, so `ensureLayoutWasm()` fails there with a
 * CompileError even though the same bytes compile on pages without a CSP. The
 * extension realm is exempt from the page policy; sending the inpainted PNG and
 * the blocks to the worker keeps wasm entirely out of the reader document.
 *
 * Errors come back as `{ error }` rather than a rejected sendMessage so the
 * worker can report the real reason (`layout wasm failed to load`) and the page
 * can surface it on the error chip instead of a generic message-passing error.
 */
export async function renderViaSw(
  inpaintedB64: string,
  blocks: readonly Block[],
): Promise<{ blob: Blob; overflows: [number, number][] }> {
  const reply = (await chrome.runtime.sendMessage({
    type: "render",
    inpaintedB64,
    blocks,
  })) as RenderReply | { error: string };
  if ("error" in reply) throw new Error(reply.error);
  return { blob: pngBlob(reply.b64), overflows: reply.overflows };
}

/**
 * Paste a freshly translated crop back into the stored full-page inpainted
 * bitmap, producing a new full-page PNG without asking the server for it.
 */
export async function patchInpaintedCrop(
  baseInpainted: Blob,
  cropBox: Box,
  cropInpainted: Blob,
): Promise<Blob> {
  const base = await createImageBitmap(baseInpainted);
  let crop: ImageBitmap | null = null;
  try {
    crop = await createImageBitmap(cropInpainted);
    const canvas = new OffscreenCanvas(base.width, base.height);
    const ctx = canvas.getContext("2d")!;
    ctx.drawImage(base, 0, 0);
    ctx.drawImage(crop, cropBox.x, cropBox.y, cropBox.w, cropBox.h);
    return await canvas.convertToBlob({ type: "image/png" });
  } finally {
    crop?.close();
    base.close();
  }
}

export interface PatchRenderReply {
  b64: string;
  inpaintedB64: string;
  overflows: [number, number][];
}

/**
 * Composite a cropped re-translation in the worker and receive the new full
 * page image plus the updated inpainted base for subsequent local edits.
 */
export async function patchRenderViaSw(
  inpaintedB64: string,
  cropBox: Box,
  cropInpaintedB64: string,
  blocks: readonly Block[],
): Promise<{ blob: Blob; inpaintedBlob: Blob; overflows: [number, number][] }> {
  const reply = (await chrome.runtime.sendMessage({
    type: "patch-render",
    inpaintedB64,
    cropBox,
    cropInpaintedB64,
    blocks,
  })) as PatchRenderReply | { error: string };
  if ("error" in reply) throw new Error(reply.error);
  return {
    blob: pngBlob(reply.b64),
    inpaintedBlob: pngBlob(reply.inpaintedB64),
    overflows: reply.overflows,
  };
}

function rotationScale(w: number, h: number, limitW: number, limitH: number, angle: number, ellipse: boolean): number {
  const c = Math.abs(Math.cos(angle)), s = Math.abs(Math.sin(angle));
  const x = (w * c + h * s) / limitW;
  const y = (w * s + h * c) / limitH;
  return 1 / (ellipse ? Math.hypot(x, y) : Math.max(x, y));
}

/**
 * Draw the blocks over an already-decoded inpainted page.
 *
 * Split out of the response path so an in-page edit can re-render from the
 * stored bitmap and blocks with no server round trip, through the same canvas,
 * font fitting and overflow reporting as the first render.
 */
export async function renderPage(
  inpainted: Blob,
  blocks: readonly Block[],
  opts: ComposeOptions = {},
): Promise<Blob> {
  await ensureLayoutWasm();
  await ensureFonts();
  const bmp = await createImageBitmap(inpainted);

  const canvas = new OffscreenCanvas(bmp.width, bmp.height);
  const ctx = canvas.getContext("2d")!;
  ctx.drawImage(bmp, 0, 0);
  bmp.close();

  for (const block of blocks) {
    const { font, color, stroke_color, stroke_width } = block.style;
    const family = FAMILY[font];
    const { minPx, maxPx } = fontBounds(block);
    const r = block.render_box;
    const degrees = block.style.angle_deg ?? 0;
    const angle = Number.isFinite(degrees) && Math.abs(degrees) <= 45 ? degrees * Math.PI / 180 : 0;
    const hasContour = Boolean(block.slice_widths?.length);
    // Only upright, rectangular free narration is a left-aligned paragraph.
    const paragraph = block.kind === "text_free" && font === "narration" && !angle && !hasContour;
    const weight = font === "narration" && !paragraph ? 700 : 400;
    // Horizontal contour slices cannot be rotated; use their narrowest safe span.
    const limitW = angle && hasContour
      ? r.w * Math.min(...block.slice_widths!.map(w => Math.max(0, Math.min(1, w))))
      : r.w;
    const ellipse = block.kind === "text_bubble" && !hasContour;
    const scale = angle ? Math.min(1, rotationScale(r.w, r.h, limitW, r.h, angle, ellipse)) : 1;
    const fitBox = angle
      ? { w: r.w * scale, h: r.h * scale }
      : { ...r, slice_widths: block.slice_widths };
    const fit = fitText(block.translation, fitBox, makeMeasure(family, weight), {
      minPx,
      maxPx,
      lineHeight: 1.2,
      // A speech balloon's box is its bounding box, so the corners are outline:
      // text wrapped to the full width there spills over the balloon edge.
      // Free text sits on artwork and really does own its whole rectangle.
      shape: !angle && block.kind === "text_bubble" ? "ellipse" : "rect",
    });
    let overflow = fit.overflow;

    ctx.font = `${weight} ${fit.fontPx}px "${family}"`;
    const lineH = fit.fontPx * fit.lineHeight;
    let y = r.y + (r.h - fit.lines.length * lineH) / 2 + fit.fontPx;
    let x = r.x + r.w / 2;
    ctx.textAlign = paragraph ? "left" : "center";
    ctx.textBaseline = "alphabetic";
    ctx.lineJoin = "round";
    if (angle || paragraph) {
      const metrics = fit.lines.map(line => ctx.measureText(line));
      const top = Math.min(...metrics.map((m, i) => i * lineH - m.actualBoundingBoxAscent));
      const bottom = Math.max(...metrics.map((m, i) => i * lineH + m.actualBoundingBoxDescent));
      const left = Math.max(...metrics.map(m => m.actualBoundingBoxLeft));
      const right = Math.max(...metrics.map(m => m.actualBoundingBoxRight));
      const width = paragraph ? left + right : 2 * Math.max(left, right);
      const stroke = stroke_color !== color ? Math.max(0, stroke_width) : 0;
      const inkScale = Math.max(0, Math.min(1, rotationScale(
        width + 2 * (stroke + 1), bottom - top + 2 * (stroke + 1), limitW, r.h, angle, ellipse,
      )));
      overflow ||= fit.fontPx * inkScale < 8;
      ctx.save();
      ctx.translate(paragraph ? r.x : x, r.y + r.h / 2);
      ctx.rotate(angle);
      ctx.scale(inkScale, inkScale);
      x = paragraph ? left + stroke + 1 : 0;
      y = -(top + bottom) / 2;
    }
    if (overflow) opts.onOverflow?.(block.id, minPx);
    for (const line of fit.lines) {
      if (stroke_width > 0 && stroke_color !== color) {
        ctx.lineWidth = stroke_width * 2;
        ctx.strokeStyle = stroke_color;
        ctx.strokeText(line, x, y);
      }
      ctx.fillStyle = color;
      ctx.fillText(line, x, y);
      y += lineH;
    }
    if (angle || paragraph) ctx.restore();
  }
  return canvas.convertToBlob({ type: "image/png" });
}

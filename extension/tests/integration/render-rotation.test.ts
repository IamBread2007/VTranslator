// @vitest-environment node
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { Page } from "playwright";
import type { Block } from "../../src/types";
import { launch, solidPng, type Harness } from "./harness";

let h: Harness;
let page: Page;
const background = solidPng(640, 480, [255, 255, 255]).toString("base64");

beforeAll(async () => {
  h = await launch();
  page = await h.context.newPage();
  await page.goto(`chrome-extension://${h.extensionId}/options.html`);
});

afterAll(async () => {
  await h?.close();
});

function block(id: number, angle: number, y: number): Block {
  return {
    id,
    box: { x: 60, y, w: 500, h: 180 },
    render_box: { x: 60, y, w: 500, h: 180 },
    kind: "text_free",
    source: "text",
    translation: "MMMMMMMM",
    style: {
      color: "#000000", stroke_color: "#ffffff", stroke_width: 2,
      font_px: 30, font: "narration", angle_deg: angle,
    },
  };
}

/** An upright block of `kind`; the box keeps the shared x=60, w=500 shape. */
function upright(id: number, y: number, kind: Block["kind"], translation: string): Block {
  return { ...block(id, 0, y), kind, translation };
}

async function render(blocks: Block[]) {
  return page.evaluate(async ({ background, blocks }) => {
    const result = await chrome.runtime.sendMessage({ type: "render", inpaintedB64: background, blocks });
    if (result.error) throw new Error(result.error);
    const bytes = Uint8Array.from(atob(result.b64), c => c.charCodeAt(0));
    const image = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
    const canvas = document.createElement("canvas");
    canvas.width = image.width;
    canvas.height = image.height;
    const ctx = canvas.getContext("2d")!;
    ctx.drawImage(image, 0, 0);
    image.close();
    const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    const stats = [0, 250].map((top) => {
      const points: [number, number][] = [];
      let fingerprint = 2166136261;
      for (let y = top; y < Math.min(top + 230, canvas.height); y++) {
        for (let x = 0; x < canvas.width; x++) {
          const red = pixels[(y * canvas.width + x) * 4];
          fingerprint = Math.imul(fingerprint ^ red, 16777619) >>> 0;
          if (red < 100) points.push([x, y]);
        }
      }
      const n = points.length;
      const mx = points.reduce((sum, p) => sum + p[0], 0) / n;
      const my = points.reduce((sum, p) => sum + p[1], 0) / n;
      let xx = 0, xy = 0, yy = 0;
      for (const [x, y] of points) {
        xx += (x - mx) ** 2;
        xy += (x - mx) * (y - my);
        yy += (y - my) ** 2;
      }
      return {
        count: n, fingerprint,
        angle: 0.5 * Math.atan2(2 * xy, xx - yy) * 180 / Math.PI,
        left: Math.min(...points.map(p => p[0])), right: Math.max(...points.map(p => p[0])),
        top: Math.min(...points.map(p => p[1])), bottom: Math.max(...points.map(p => p[1])),
        outside: points.filter(([x, y]) => {
          const b = blocks[top === 0 ? 0 : 1]?.render_box;
          return b && (x < b.x || x >= b.x + b.w || y < b.y || y >= b.y + b.h);
        }).length,
      };
    });
    document.querySelector("canvas")?.remove();
    canvas.style.width = "640px";
    document.body.appendChild(canvas);
    return { stats, overflows: result.overflows };
  }, { background, blocks });
}

describe("rotated text pixels in the service worker", () => {
  it.each([-25, 25])("draws %s degrees without rotating the next block", async (angle) => {
    const next = block(2, 0, 280);
    const upright = await render([block(1, 0, 30), next]);
    const rotated = await render([block(1, angle, 30), next]);
    expect(rotated.stats[0].count).toBeGreaterThan(100);
    expect(rotated.stats[0].angle).toBeCloseTo(angle, 0);
    expect(rotated.stats[0].outside).toBe(0);
    expect(rotated.stats[1].fingerprint).toBe(upright.stats[1].fingerprint);
    expect(rotated.overflows).toEqual([]);
  });

  it("keeps rotated Vietnamese ink within a narrow page-edge box", async () => {
    const tilted = block(1, 40, 0);
    tilted.render_box = { x: 0, y: 0, w: 240, h: 110 };
    tilted.translation = "NGHIÊNG";
    const result = await render([tilted]);
    expect(result.stats[0].count).toBeGreaterThan(100);
    expect(result.stats[0].outside).toBe(0);
    expect(result.stats[0].angle).toBeGreaterThan(25);
  });
});

describe("prose alignment pixels in the service worker", () => {
  // Same box width and narration role: only kind and wrapping may differ, so a
  // deviation from the free block's left edge is the alignment itself.
  it("starts free narration at its left edge and keeps a narration bubble centred", async () => {
    const result = await render([
      upright(1, 30, "text_free", "Mi"),
      upright(2, 280, "text_bubble", "Mi"),
    ]);
    const [free, speech] = result.stats;
    expect(free.count).toBeGreaterThan(50);
    expect(speech.count).toBeGreaterThan(50);
    expect(Math.abs(free.left - 60)).toBeLessThanOrEqual(10);
    expect(Math.abs((speech.left + speech.right) / 2 - 310)).toBeLessThanOrEqual(16);
    expect(free.outside).toBe(0);
    expect(speech.outside).toBe(0);
    expect(result.overflows).toEqual([]);
  });

  it("lays a real Vietnamese paragraph out from its left edge", async () => {
    const prose = upright(
      1,
      30,
      "text_free",
      "Khi tỉnh dậy, trời đã tối. Những vì sao lấp lánh trên bầu trời, và tôi biết mình đã ngủ quên ở đây.",
    );
    const result = await render([prose]);
    const [paragraph] = result.stats;
    expect(paragraph.count).toBeGreaterThan(300);
    expect(Math.abs(paragraph.left - 60)).toBeLessThanOrEqual(10);
    expect(paragraph.outside).toBe(0);
    expect(result.overflows).toEqual([]);
  });

  it("keeps non-narration free text centred", async () => {
    const title = upright(1, 30, "text_free", "HH");
    title.style.font = "dialogue";
    const effect = upright(2, 280, "text_free", "HH");
    effect.style.font = "shout";
    const result = await render([title, effect]);
    for (const ink of result.stats) {
      expect(ink.count).toBeGreaterThan(50);
      expect(Math.abs((ink.left + ink.right) / 2 - 310)).toBeLessThanOrEqual(16);
    }
  });
});

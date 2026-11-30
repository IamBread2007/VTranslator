// @vitest-environment node
import { describe, it, expect, afterAll, beforeAll } from "vitest";
import type { Page } from "playwright";
import { HUD_FONT_FAMILY } from "../../src/fonts";
import { launch, showOptionsSection, type Harness } from "./harness";
import { startStubServer, type StubServer } from "./stub-server";

let h: Harness;

const pillSel = "div[data-mt-hud]";
const editSel = `${pillSel} .mt-hud__edit`;
// WCAG 2.x AA for the pill's 13px/600 button text (below the large-text size).
const MIN_CONTRAST = 4.5;

interface ButtonContrast {
  button: string;
  contrast: number | null;
}

beforeAll(async () => {
  h = await launch();
}, 180_000);

afterAll(async () => {
  await h?.close();
});

/**
 * Point the extension at `stub` through the real Options form. The page cap is
 * always written, so a capped case cannot leak its limit into a later case.
 */
async function configure(stub: StubServer, maxPages = 60): Promise<void> {
  const options = await h.context.newPage();
  await options.goto(`chrome-extension://${h.extensionId}/options.html`);
  await options.locator("#serverUrl").fill(stub.origin);
  await options.locator("#form button[type=submit]").click();
  await options.waitForFunction(
    () => document.getElementById("status")?.textContent === "Đã lưu URL server",
    undefined,
    { timeout: 30_000 },
  );
  await showOptionsSection(options, "preferences");
  await options.locator("#maxPages").fill(String(maxPages));
  await options.locator('#preferencesForm button[type=submit]').click();
  // The URL save message is not this one, so the exact text proves the page
  // limit reached storage before the page closes.
  await options.waitForFunction(
    () => document.getElementById("status")?.textContent === "Đã lưu tuỳ chọn",
    undefined,
    { timeout: 30_000 },
  );
  await options.close();
}

/** Open the two-page fixture after configure(): the content script reads its limits at load. */
async function gotoBasic(page: Page): Promise<void> {
  await page.goto(`${h.origin}/basic.html`);
  await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });
}

/**
 * Weights of the HUD face that have loaded in the page. FontFaceSet is per
 * document, so the faces the content script adds in its isolated world are the
 * ones the main world iterates here.
 */
function loadedWeights(page: Page): Promise<string[]> {
  return page.evaluate((family) => {
    const weights: string[] = [];
    for (const face of document.fonts) {
      if (face.family.replace(/["']/g, "") === family && face.status === "loaded") weights.push(face.weight);
    }
    return weights.sort();
  }, HUD_FONT_FAMILY);
}

/** The first family in the pill's computed font stack, unquoted. */
async function pillFamily(page: Page): Promise<string> {
  const stack = await page.locator(pillSel).evaluate((el) => getComputedStyle(el).fontFamily);
  return stack.split(",")[0].replace(/["']/g, "").trim();
}

/** Wait until the pill shows `kind`/`tone` with every listed control laid out. */
async function waitForPill(page: Page, kind: string, tone: string, buttons: string[]): Promise<void> {
  await page.waitForFunction(
    (want) => {
      const pill = document.querySelector("mt-ui")?.shadowRoot?.querySelector<HTMLElement>(want.sel);
      if (!pill || pill.getAttribute("data-kind") !== want.kind || pill.getAttribute("data-tone") !== want.tone) {
        return false;
      }
      return want.buttons.every((c) => (pill.querySelector<HTMLElement>(`.${c}`)?.offsetWidth ?? 0) > 0);
    },
    { sel: pillSel, kind, tone, buttons },
    { timeout: 30_000 },
  );
}

/**
 * Contrast of every visible pill button: its text colour against its own
 * background composited over the pill's. The colour maths is Investigation B's
 * measurement code (WCAG 2.x relative luminance, alpha compositing up to the
 * first opaque ancestor).
 */
function buttonContrasts(page: Page): Promise<ButtonContrast[]> {
  return page.evaluate((sel) => {
    interface Rgba {
      r: number;
      g: number;
      b: number;
      a: number;
    }
    const parse = (c: string): Rgba | null => {
      const m = /rgba?\(([^)]+)\)/.exec(c || "");
      if (!m) return null;
      const p = m[1].split(/[ ,/]+/).filter(Boolean).map(Number);
      return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
    };
    const lum = ({ r, g, b }: Rgba): number => {
      const f = (v: number): number => {
        v /= 255;
        return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
      };
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };
    const blend = (top: Rgba, bot: Rgba): Rgba => ({
      r: top.r * top.a + bot.r * (1 - top.a),
      g: top.g * top.a + bot.g * (1 - top.a),
      b: top.b * top.a + bot.b * (1 - top.a),
      a: 1,
    });
    const effBg = (el: Element): Rgba => {
      const stack: Rgba[] = [];
      for (let e: Element | null = el; e; e = e.parentElement) {
        const c = parse(getComputedStyle(e).backgroundColor);
        if (c && c.a > 0) {
          stack.push(c);
          if (c.a >= 1) break;
        }
      }
      let base: Rgba = { r: 255, g: 255, b: 255, a: 1 };
      if (!stack.length || stack[stack.length - 1].a < 1) {
        const root = parse(getComputedStyle(document.documentElement).backgroundColor);
        if (root && root.a > 0) base = blend(root, base);
      }
      for (let i = stack.length - 1; i >= 0; i--) base = blend(stack[i], base);
      return base;
    };
    const contrast = (el: Element): number | null => {
      const fg = parse(getComputedStyle(el).color);
      if (!fg) return null;
      const bg = effBg(el);
      const a = lum(fg.a < 1 ? blend(fg, bg) : fg);
      const b = lum(bg);
      // Raw: compared against MIN_CONTRAST unrounded, so 4.496 cannot pass as 4.5.
      return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    };
    const pill = document.querySelector("mt-ui")!.shadowRoot!.querySelector(sel)!;
    return [...pill.querySelectorAll<HTMLButtonElement>("button")]
      .filter((b) => b.offsetWidth > 0 && b.offsetHeight > 0)
      .map((b) => ({ button: b.className, contrast: contrast(b) }));
  }, pillSel);
}

/**
 * Tear down a held run. A held request the stub never answers keeps close()
 * pending forever, so the held cases first wait for the request to arrive (the
 * ring and pill appear before it does). The page then goes first: once it is
 * closed nothing can dispatch the next page, so the request released here is
 * the last one the stub has to finish.
 */
async function closeHeld(page: Page, stub: StubServer): Promise<void> {
  await page.close();
  stub.release();
  await stub.close();
}

function lowContrast(measured: ButtonContrast[]): ButtonContrast[] {
  return measured.filter((m) => m.contrast === null || m.contrast < MIN_CONTRAST);
}

/** The measurements for an assertion message, ratios rounded for reading only. */
function report(measured: ButtonContrast[]): string {
  return JSON.stringify(
    measured.map((m) => ({ ...m, contrast: m.contrast === null ? null : Math.round(m.contrast * 100) / 100 })),
  );
}

describe("HUD polish", () => {
  it("fits the pending ring to the image frame", async () => {
    // Held, so the first page stays pending and its ring stays on screen.
    const stub = await startStubServer({ hold: true });
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await gotoBasic(page);
      await page.keyboard.press("Alt+t");
      await page.waitForFunction(
        () =>
          !!document.querySelector('img[data-mt-state="pending"]') &&
          !!document.querySelector("mt-ui")?.shadowRoot?.querySelector(".mt-ring"),
        undefined,
        { timeout: 30_000 },
      );
      await expect.poll(() => stub.held, { timeout: 30_000 }).toBeGreaterThan(0);
      const offset = await page.evaluate(() => {
        const img = document.querySelector('img[data-mt-state="pending"]')!.getBoundingClientRect();
        const ring = document.querySelector("mt-ui")!.shadowRoot!.querySelector(".mt-ring")!.getBoundingClientRect();
        return {
          dx: ring.left - img.left,
          dy: ring.top - img.top,
          dw: ring.width - img.width,
          dh: ring.height - img.height,
        };
      });
      const worst = Math.max(...Object.values(offset).map(Math.abs));
      expect(worst, `ring vs image frame: ${JSON.stringify(offset)}`).toBeLessThanOrEqual(1);
    } finally {
      await closeHeld(page, stub);
    }
  });

  it("keeps every running-pill button readable", async () => {
    const stub = await startStubServer({ hold: true });
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await gotoBasic(page);
      await page.keyboard.press("Alt+t");
      const controls = ["mt-hud__stop", "mt-hud__peek", "mt-hud__edit", "mt-hud__close"];
      await waitForPill(page, "running", "neutral", controls);
      await expect.poll(() => stub.held, { timeout: 30_000 }).toBeGreaterThan(0);
      const measured = await buttonContrasts(page);
      expect(measured.map((m) => m.button)).toEqual(controls);
      expect(lowContrast(measured), report(measured)).toEqual([]);
    } finally {
      await closeHeld(page, stub);
    }
  });

  it("keeps every done-pill button readable, with Sửa pressed too", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await gotoBasic(page);
      await page.keyboard.press("Alt+t");
      const controls = ["mt-hud__peek", "mt-hud__edit", "mt-hud__close"];
      await waitForPill(page, "done", "ok", controls);
      const done = await buttonContrasts(page);
      expect(done.map((m) => m.button)).toEqual(controls);
      expect(lowContrast(done), `done: ${report(done)}`).toEqual([]);

      // Edit mode keeps the ok pill and paints Sửa in its pressed colour.
      await page.locator(editSel).click();
      expect(await page.locator(editSel).getAttribute("aria-pressed")).toBe("true");
      const editing = await buttonContrasts(page);
      expect(editing.map((m) => m.button)).toEqual(controls);
      expect(lowContrast(editing), `edit mode: ${report(editing)}`).toEqual([]);
    } finally {
      await page.close();
      await stub.close();
    }
  });

  it("registers the HUD face in the page once the pill shows", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await gotoBasic(page);
      await page.keyboard.press("Alt+t");
      await page.locator(pillSel).waitFor({ state: "visible", timeout: 30_000 });
      await expect.poll(() => loadedWeights(page), { timeout: 15_000 }).toEqual(["400", "700"]);
      // The pill leads its stack with the face fonts.ts registers.
      expect(await pillFamily(page)).toBe(HUD_FONT_FAMILY);
    } finally {
      await page.close();
      await stub.close();
    }
  });

  it("keeps every error-pill button readable on the error tone", async () => {
    // A port that was listening a moment ago and is now closed, so every request
    // fails fast. Never the live server's 8765.
    const dead = await startStubServer();
    await dead.close();
    const page = await h.context.newPage();
    try {
      await configure(dead);
      await gotoBasic(page);
      await page.keyboard.press("Alt+t");
      const controls = ["mt-hud__peek", "mt-hud__edit", "mt-hud__close"];
      await waitForPill(page, "error", "error", controls);
      const measured = await buttonContrasts(page);
      expect(measured.map((m) => m.button)).toEqual(controls);
      expect(lowContrast(measured), report(measured)).toEqual([]);
    } finally {
      await page.close();
    }
  });

  it("loads the HUD face and styles the pill under a page CSP that blocks fonts and styles", async () => {
    // Held, so the pill stays on its neutral running tone.
    const stub = await startStubServer({ hold: true });
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await page.goto(`${h.origin}/csp.html`);
      await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });
      // The policy is in force: the page's own inline <style> is refused.
      const pageStyleApplied = await page.evaluate(() => {
        const s = document.createElement("style");
        s.textContent = "h1{color:rgb(1, 2, 3)}";
        document.head.appendChild(s);
        return getComputedStyle(document.querySelector("h1")!).color === "rgb(1, 2, 3)";
      });
      expect(pageStyleApplied, "style-src 'none' must block the page's inline style").toBe(false);
      await page.keyboard.press("Alt+t");
      await waitForPill(page, "running", "neutral", ["mt-hud__stop"]);
      await expect.poll(() => stub.held, { timeout: 30_000 }).toBeGreaterThan(0);
      await expect.poll(() => loadedWeights(page), { timeout: 15_000 }).toEqual(["400", "700"]);
      // #1b2a4a: the adopted HUD sheet applied despite style-src 'none'.
      expect(await page.locator(pillSel).evaluate((el) => getComputedStyle(el).backgroundColor)).toBe(
        "rgb(27, 42, 74)",
      );
    } finally {
      await closeHeld(page, stub);
    }
  });

  it("keeps every capped-pill button readable on the warn tone", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    try {
      // Two pages and a cap of one: the second admission stops the batch.
      // Pressed with no wait: a trigger must use the saved cap even when it
      // lands before the content script has read its settings.
      await configure(stub, 1);
      await gotoBasic(page);
      await page.keyboard.press("Alt+t");
      const controls = ["mt-hud__peek", "mt-hud__edit", "mt-hud__close"];
      await waitForPill(page, "stop", "warn", controls);
      const measured = await buttonContrasts(page);
      expect(measured.map((m) => m.button)).toEqual(controls);
      expect(lowContrast(measured), report(measured)).toEqual([]);
    } finally {
      await page.close();
      await stub.close();
    }
  });

  it("applies the saved page cap to an Alt+T pressed while the content script starts", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    try {
      await configure(stub, 1);
      // Alt+T in the same task that mounted the UI host: a main-world observer
      // runs at that task's microtask checkpoint, before any storage reply can
      // arrive, so the trigger always beats the settings load.
      await page.addInitScript(() => {
        new MutationObserver((records, observer) => {
          const mounted = records.some((r) => [...r.addedNodes].some((n) => n.nodeName === "MT-UI"));
          if (!mounted) return;
          observer.disconnect();
          document.dispatchEvent(new KeyboardEvent("keydown", { key: "t", altKey: true, bubbles: true }));
        }).observe(document, { childList: true, subtree: true });
      });
      await gotoBasic(page);
      // Settled either way: capped with the saved limit, done with the default.
      await page.waitForFunction(
        (sel) => {
          const kind = document.querySelector("mt-ui")?.shadowRoot?.querySelector(sel)?.getAttribute("data-kind");
          return kind === "stop" || kind === "done";
        },
        pillSel,
        { timeout: 30_000 },
      );
      expect(await page.locator(pillSel).getAttribute("data-kind")).toBe("stop");
      expect(await page.locator(pillSel).getAttribute("data-tone")).toBe("warn");
      expect(stub.requests).toHaveLength(1);
    } finally {
      await page.close();
      await stub.close();
    }
  });
});

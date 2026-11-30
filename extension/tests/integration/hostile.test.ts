// @vitest-environment node
import { describe, it, expect, afterAll, beforeAll } from "vitest";
import type { Page } from "playwright";
import { launch, type Harness } from "./harness";
import { startStubServer, type StubServer } from "./stub-server";

// Reader-site CSS against the injected UI. Every case here broke the light-DOM
// UI in Investigation B; fixtures/hostile.html injects the page's CSS by ?v=.
//
// Locators pierce open shadow roots, so these selectors reach the UI wherever
// it is mounted, and every measurement comes from the real cascade and layout.

let h: Harness;

const pillSel = "div[data-mt-hud]";
const stopSel = `${pillSel} .mt-hud__stop`;
const imgSel = 'img[alt="trang 1"]';
// WCAG 2.x AA for normal-size text.
const MIN_CONTRAST = 4.5;

beforeAll(async () => {
  h = await launch();
}, 180_000);

afterAll(async () => {
  await h?.close();
});

/** Point the extension at `stub` through the real Options form. */
async function configure(stub: StubServer): Promise<void> {
  const options = await h.context.newPage();
  await options.goto(`chrome-extension://${h.extensionId}/options.html`);
  await options.locator("#serverUrl").fill(stub.origin);
  await options.locator("#form button[type=submit]").click();
  await options.waitForFunction(
    () => (document.getElementById("status")?.textContent ?? "").includes("Đã lưu"),
    undefined,
    { timeout: 30_000 },
  );
  await options.close();
}

/** Open the fixture with variant `v`, once the content script has mounted the pill. */
async function openVariant(v: string): Promise<Page> {
  const page = await h.context.newPage();
  await page.goto(`${h.origin}/hostile.html?v=${v}`);
  await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });
  return page;
}

/** Alt+T on the one-page fixture against a held stub, until the request is in flight. */
async function runHeld(page: Page, stub: StubServer): Promise<void> {
  await page.keyboard.press("Alt+t");
  await page.locator(stopSel).waitFor({ state: "visible", timeout: 30_000 });
  await expect.poll(() => stub.held, { timeout: 30_000 }).toBeGreaterThan(0);
}

/** Alt+T against an answering stub, until the page is translated. */
async function runDone(page: Page): Promise<void> {
  await page.keyboard.press("Alt+t");
  await page.locator(`${imgSel}[data-mt-state="done"]`).waitFor({ state: "attached", timeout: 60_000 });
}

/**
 * Tear down a held run: the page first, so nothing dispatches another page,
 * then the held request, so the stub can close.
 */
async function closeHeld(page: Page, stub: StubServer): Promise<void> {
  await page.close();
  stub.release();
  await stub.close();
}

/** WCAG contrast of a text field's text against its own background. */
function fieldContrast(page: Page, sel: string): Promise<{ contrast: number | null; fg: string; bg: string }> {
  return page.locator(sel).evaluate((el) => {
    const cs = getComputedStyle(el);
    const rgba = (c: string): number[] => {
      const m = /rgba?\(([^)]+)\)/.exec(c);
      const p = (m ? m[1] : "0,0,0,0").split(/[ ,/]+/).filter(Boolean).map(Number);
      return p.length > 3 ? p : [...p, 1];
    };
    const lum = ([r, g, b]: number[]): number => {
      const f = (v: number): number => {
        v /= 255;
        return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
      };
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };
    const fg = rgba(cs.color);
    const bg = rgba(cs.backgroundColor);
    // A see-through field would need the backdrop composited; fail loudly
    // rather than measure against the wrong colour.
    if (bg[3] < 1) return { contrast: null, fg: cs.color, bg: cs.backgroundColor };
    const [a, b] = [lum(fg), lum(bg)];
    // Raw: compared against MIN_CONTRAST unrounded, so 4.496 cannot pass as 4.5.
    const contrast = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    return { contrast, fg: cs.color, bg: cs.backgroundColor };
  });
}

describe("injected UI under hostile reader CSS", () => {
  for (const el of ["body", "html"]) {
    it(`${el} transform: Stop stays on screen and the ring stays on the image`, async () => {
      const stub = await startStubServer({ hold: true });
      await configure(stub);
      const page = await openVariant(`${el}-transform`);
      try {
        await runHeld(page, stub);
        const vp = page.viewportSize()!;
        const stop = (await page.locator(stopSel).boundingBox())!;
        expect.soft(
          stop.x >= 0 && stop.y >= 0 && stop.x + stop.width <= vp.width && stop.y + stop.height <= vp.height,
          `Stop at ${JSON.stringify(stop)} in a ${vp.width}x${vp.height} viewport`,
        ).toBe(true);

        await page.evaluate(() => window.scrollTo(0, 300));
        await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(300);
        // The ring re-anchors on the scroll event, so the offset is polled.
        const ringOffset = async (): Promise<number> => {
          const [ring, img] = await Promise.all([
            page.locator(".mt-ring").boundingBox(),
            page.locator(imgSel).boundingBox(),
          ]);
          return Math.abs(Math.round(ring!.y - img!.y));
        };
        await expect.poll(ringOffset, { timeout: 5_000 }).toBeLessThanOrEqual(1);
      } finally {
        await closeHeld(page, stub);
      }
    });
  }

  it("a full-page overlay appended after the pill does not swallow Stop", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    const page = await openVariant("overlay");
    try {
      await runHeld(page, stub);
      // Same z-index as the UI, added later: tree order alone would paint it on top.
      await page.evaluate(() => {
        const overlay = document.createElement("div");
        overlay.id = "late-overlay";
        overlay.style.cssText = "position:fixed;inset:0;z-index:2147483647;background:rgba(255,0,170,.18)";
        document.documentElement.appendChild(overlay);
      });
      const stop = (await page.locator(stopSel).boundingBox())!;
      const [x, y] = [stop.x + stop.width / 2, stop.y + stop.height / 2];
      const hit = await page.evaluate(
        ([px, py]) => {
          const el = document.elementFromPoint(px, py);
          return { inUi: !!el?.closest("mt-ui"), tag: el ? `${el.tagName.toLowerCase()}#${el.id}` : null };
        },
        [x, y],
      );
      expect.soft(hit.inUi, `hit test at Stop's centre: ${JSON.stringify(hit)}`).toBe(true);

      await page.mouse.click(x, y);
      await expect.poll(() => stub.aborted.length, { timeout: 10_000 }).toBeGreaterThan(0);
      await expect.poll(() => page.locator(pillSel).getAttribute("data-kind"), { timeout: 10_000 }).toBe("stop");
    } finally {
      await closeHeld(page, stub);
    }
  });

  it("a page script that removes the UI host gets the same running pill back", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    const page = await openVariant("clean");
    try {
      await runHeld(page, stub);
      // A main-world script, the way a reader's DOM cleanup would run.
      const removed = await page.evaluate(() => {
        const host = document.querySelector("mt-ui")!;
        host.remove();
        return !host.isConnected;
      });
      expect(removed).toBe(true);

      // Any mouseout runs the content script's UI-root lookup, which puts the
      // host back.
      const img = (await page.locator(imgSel).boundingBox())!;
      await page.mouse.move(img.x + 100, img.y + 100);
      await page.mouse.move(img.x + img.width + 100, img.y + 100);
      await page.locator(pillSel).waitFor({ state: "visible", timeout: 10_000 });
      const host = await page.evaluate(() => ({
        hosts: document.querySelectorAll("mt-ui").length,
        open: document.querySelector("mt-ui")?.matches(":popover-open") ?? false,
      }));
      expect(host, JSON.stringify(host)).toEqual({ hosts: 1, open: true });

      await page.locator(stopSel).click();
      await expect.poll(() => stub.aborted.length, { timeout: 10_000 }).toBeGreaterThan(0);
    } finally {
      await closeHeld(page, stub);
    }
  });

  it("a page-wide display:flex !important cannot keep a closed pill on screen", async () => {
    const stub = await startStubServer();
    await configure(stub);
    const page = await openVariant("div-flex");
    try {
      await runDone(page);
      await page.locator(`${pillSel} .mt-hud__close`).click();
      await expect.poll(() => page.locator(pillSel).isVisible(), { timeout: 5_000 }).toBe(false);
    } finally {
      await page.close();
      await stub.close();
    }
  });

  it("an app-shell body>div{height:100%} does not stretch the pill", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    const page = await openVariant("body-div-h100");
    try {
      await runHeld(page, stub);
      const pill = (await page.locator(pillSel).boundingBox())!;
      expect(pill.height, `pill ${JSON.stringify(pill)}`).toBeLessThanOrEqual(60);
    } finally {
      await closeHeld(page, stub);
    }
  });

  it("an ad-slot div:empty{display:none} does not hide the progress ring", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    const page = await openVariant("div-empty");
    try {
      await runHeld(page, stub);
      const display = await page.locator(".mt-ring").evaluate((el) => getComputedStyle(el).display);
      expect(display).not.toBe("none");
    } finally {
      await closeHeld(page, stub);
    }
  });

  it("a dark color-scheme leaves the editor readable", async () => {
    const stub = await startStubServer();
    await configure(stub);
    const page = await openVariant("dark");
    try {
      await runDone(page);
      await page.keyboard.press("Alt+e");
      await expect
        .poll(() => page.locator(`${pillSel} .mt-hud__edit`).getAttribute("aria-pressed"))
        .toBe("true");
      // The stub's block is page box 40,40 300x120 on an 800x1200 page shown 1:1.
      await page.locator(imgSel).click({ position: { x: 100, y: 100 } });
      await page.locator("[data-mt-edit] textarea").waitFor({ state: "visible", timeout: 15_000 });
      const measured = await fieldContrast(page, "[data-mt-edit] textarea");
      // Rounded for the message only; the comparison uses the raw ratio.
      const shown = JSON.stringify({
        ...measured,
        contrast: measured.contrast === null ? null : Math.round(measured.contrast * 100) / 100,
      });
      expect(measured.contrast, shown).not.toBeNull();
      expect(measured.contrast!, shown).toBeGreaterThanOrEqual(MIN_CONTRAST);

      // A real click, not a key: the editor has to opt back in to pointer
      // events inside the host, and no capture-phase listener may swallow it.
      await page.getByRole("button", { name: "Huỷ", exact: true }).click();
      await expect.poll(() => page.locator("[data-mt-edit]").count(), { timeout: 5_000 }).toBe(0);
    } finally {
      await page.close();
      await stub.close();
    }
  });

  for (const v of ["clean", "tailwind", "bootstrap"]) {
    it(`${v}: the pill keeps its 16px corner and Stop still aborts`, async () => {
      const stub = await startStubServer({ hold: true });
      await configure(stub);
      const page = await openVariant(v);
      try {
        await runHeld(page, stub);
        const pill = (await page.locator(pillSel).boundingBox())!;
        const client = await page.evaluate(() => ({
          w: document.documentElement.clientWidth,
          h: document.documentElement.clientHeight,
        }));
        const gaps = { right: client.w - (pill.x + pill.width), bottom: client.h - (pill.y + pill.height) };
        expect(Math.abs(gaps.right - 16), JSON.stringify(gaps)).toBeLessThanOrEqual(1);
        expect(Math.abs(gaps.bottom - 16), JSON.stringify(gaps)).toBeLessThanOrEqual(1);

        await page.locator(stopSel).click();
        await expect.poll(() => stub.aborted.length, { timeout: 10_000 }).toBeGreaterThan(0);
      } finally {
        await closeHeld(page, stub);
      }
    });
  }
});

// @vitest-environment node
import { describe, it, expect, afterAll, beforeAll } from "vitest";
import type { Page, Worker } from "playwright";
import { launch, type Harness } from "./harness";
import { startStubServer, type StubServer } from "./stub-server";
import { TTL_MS } from "../../src/hudstate";

let h: Harness;

const pillSel = "div[data-mt-hud]";
const toggleSel = `${pillSel} .mt-hud__edit`;
const closeSel = `${pillSel} .mt-hud__close`;
const stopSel = `${pillSel} .mt-hud__stop`;
const editorSel = "[data-mt-edit] textarea";
// content.ts EDIT_MODE_VIEW: the pill's sentence while edit mode is on.
const EDIT_MODE_TEXT = "Chế độ sửa — bấm vào vùng thoại để sửa chữ";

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

/** Alt+T, then wait until both fixture pages are translated. */
async function translateAll(page: Page): Promise<void> {
  await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });
  await page.keyboard.press("Alt+t");
  await page.waitForFunction(
    () => {
      const imgs = [...document.querySelectorAll("img[data-mt-state]")];
      return imgs.length === 2 && imgs.every((i) => i.getAttribute("data-mt-state") === "done");
    },
    undefined,
    { timeout: 90_000 },
  );
}

/**
 * Click the stub's single block (page box 40,40 300x120 on an 800x1200 page,
 * displayed 1:1) and return the text the editor opened with.
 */
async function openEditor(page: Page, alt: string): Promise<string> {
  await page.locator(`img[alt="${alt}"]`).click({ position: { x: 100, y: 100 } });
  await page.waitForSelector(editorSel, { timeout: 15_000 });
  return page.locator(editorSel).inputValue();
}

/** An extension page: its realm reads the same chrome.storage.local as the content script. */
async function openExtensionPage(): Promise<Page> {
  const ext = await h.context.newPage();
  await ext.goto(`chrome-extension://${h.extensionId}/options.html`);
  return ext;
}

/** The saved edit record for a fixture page, or null when none was saved. */
function storedEdits(ext: Page, pagePath: string): Promise<unknown> {
  const key = `mtEdit:${h.origin}${pagePath}`;
  return ext.evaluate(async (k) => (await chrome.storage.local.get(k))[k] ?? null, key);
}

const srcOf = (page: Page, alt: string): Promise<string | null> =>
  page.locator(`img[alt="${alt}"]`).getAttribute("src");

/** What the reader sees of the pill: the toggle and the close are edit mode's on-screen exits; Alt+E is the keyboard one. */
async function pillState(page: Page): Promise<{ pill: boolean; toggle: boolean; close: boolean; text: string | null }> {
  const [pill, toggle, close, text] = await Promise.all([
    page.locator(pillSel).isVisible(),
    page.locator(toggleSel).isVisible(),
    page.locator(closeSel).isVisible(),
    page.locator(`${pillSel} .mt-hud__label`).textContent(),
  ]);
  return { pill, toggle, close, text };
}

/** Put back the worker's real bitmap decode, if a test replaced it. */
async function restoreBitmap(worker: Worker): Promise<void> {
  await worker.evaluate(() => {
    const g = globalThis as unknown as { createImageBitmap: unknown; __mtBitmap?: unknown };
    if (g.__mtBitmap) g.createImageBitmap = g.__mtBitmap;
  });
}

describe("in-page edits", () => {
  it("survive a reload and a new tab", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    let second: Page | undefined;
    try {
      await configure(stub);
      await page.goto(`${h.origin}/basic.html`);
      await translateAll(page);

      await page.keyboard.press("Alt+e");
      expect(await openEditor(page, "trang 1")).toBe("Chữ");
      const before = await srcOf(page, "trang 1");
      await page.locator(editorSel).fill("Chữ đã sửa");
      await page.locator(editorSel).press("Enter");
      // A new src is the re-composited page: the edit rendered.
      await expect.poll(() => srcOf(page, "trang 1"), { timeout: 15_000 }).not.toBe(before);

      // Saved under the page URL, as box + OCR source + the reader's text. Polled:
      // the save runs after the render and is not awaited by it.
      const ext = await openExtensionPage();
      try {
        await expect
          .poll(() => storedEdits(ext, "/page/1.png"), { timeout: 10_000 })
          .toEqual({
            v: 1,
            at: expect.any(Number),
            edits: [{ box: { x: 40, y: 40, w: 300, h: 120 }, source: "テキスト", text: "Chữ đã sửa" }],
          });
      } finally {
        await ext.close();
      }

      // A reload starts a fresh content script with an empty in-memory store, so
      // the corrected line can only come back from storage.
      const sent = stub.requests.length;
      await page.reload();
      await translateAll(page);
      // prev_context stays machine text: a restored edit must not change the
      // server's translation cache key for the pages after it.
      expect(stub.requests.slice(sent).map((r) => r.prevContext)).toEqual([[], ["Chữ"]]);
      await page.keyboard.press("Alt+e");
      expect(await openEditor(page, "trang 1")).toBe("Chữ đã sửa");
      // Clicks are ignored while an editor is open, so close it first.
      await page.locator(editorSel).press("Escape");
      expect(await openEditor(page, "trang 2")).toBe("Chữ");
      await page.locator(editorSel).press("Escape");

      // A new tab has its own content script and store; only storage is shared.
      second = await h.context.newPage();
      await second.goto(`${h.origin}/basic.html`);
      await translateAll(second);
      await second.keyboard.press("Alt+e");
      expect(await openEditor(second, "trang 1")).toBe("Chữ đã sửa");
    } finally {
      await second?.close();
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("warns when an edit cannot be rendered, keeps edit mode's controls, and does not save it", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    let worker: Worker | undefined;
    try {
      await configure(stub);
      await page.goto(`${h.origin}/basic.html`);
      await translateAll(page);

      // The edit composite runs in the worker. A bitmap decode that rejects there
      // is a real render failure: the worker answers { error } and the commit's
      // re-render rejects, after the editor has already closed. Looked up only
      // now, so it is the worker that just rendered these pages.
      worker = h.context
        .serviceWorkers()
        .find((w) => w.url().startsWith(`chrome-extension://${h.extensionId}/`));
      if (!worker) throw new Error("extension service worker not running");
      await worker.evaluate(() => {
        const g = globalThis as unknown as { createImageBitmap: unknown; __mtBitmap?: unknown };
        g.__mtBitmap = g.createImageBitmap;
        g.createImageBitmap = () => Promise.reject(new Error("decode refused"));
      });

      await page.keyboard.press("Alt+e");
      expect(await openEditor(page, "trang 2")).toBe("Chữ");
      const before = await srcOf(page, "trang 2");
      await page.locator(editorSel).fill("Không hiện");
      await page.locator(editorSel).press("Enter");

      // Text and visibility read together, polled until the worker's failure
      // reaches the page.
      await expect
        .poll(
          () =>
            page.evaluate((sel) => {
              const pill = document.querySelector("mt-ui")?.shadowRoot?.querySelector<HTMLElement>(sel);
              return { shown: pill?.style.display === "flex", text: pill?.querySelector(".mt-hud__label")?.textContent };
            }, pillSel),
          { timeout: 10_000 },
        )
        .toEqual({ shown: true, text: "Không áp dụng được chỉnh sửa. Thử lại." });
      // Edit mode is still on, and the pill's toggle and close are its on-screen
      // exits (Alt+E is the keyboard one): a message on a TTL took them away,
      // while clicks on dialogue kept opening editors. Waited past the done TTL
      // while this tab is in front.
      await page.waitForTimeout(TTL_MS.done + 1_000);
      expect(await pillState(page)).toEqual({
        pill: true,
        toggle: true,
        close: true,
        text: "Không áp dụng được chỉnh sửa. Thử lại.",
      });
      // Nothing changed on screen, and nothing the reader never saw was saved.
      expect(await srcOf(page, "trang 2")).toBe(before);
      const ext = await openExtensionPage();
      try {
        expect(await storedEdits(ext, "/page/2.png")).toBeNull();
      } finally {
        await ext.close();
      }
      // The page still edits from the machine text, not the failed one.
      expect(await openEditor(page, "trang 2")).toBe("Chữ");

      // Once an edit renders again, the error has stopped being true: the next
      // successful commit puts the normal edit-mode view back.
      await restoreBitmap(worker);
      await page.locator(editorSel).fill("Chữ mới");
      await page.locator(editorSel).press("Enter");
      await expect.poll(() => srcOf(page, "trang 2"), { timeout: 15_000 }).not.toBe(before);
      expect(await pillState(page)).toEqual({
        pill: true,
        toggle: true,
        close: true,
        text: EDIT_MODE_TEXT,
      });
    } finally {
      if (worker) await restoreBitmap(worker).catch(() => undefined);
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("keeps a live batch's running pill and Stop after an edit renders", async () => {
    // Page 1 is answered, page 2 stays held: the batch is still live when the
    // reader edits page 1. The rendered edit must not swap the batch's running
    // view (and its Stop) for the edit-mode sentence.
    const stub = await startStubServer({ hold: true });
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await page.goto(`${h.origin}/basic.html`);
      await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });
      await page.keyboard.press("Alt+t");
      await expect.poll(() => stub.held, { timeout: 30_000 }).toBe(1);
      stub.release();
      await page.locator('img[alt="trang 1"][data-mt-state="done"]').waitFor({ state: "attached", timeout: 30_000 });
      // The pump dispatches page 2 only after page 1 settled; it is held.
      await expect.poll(() => stub.held, { timeout: 30_000 }).toBe(2);
      expect(await page.locator('img[alt="trang 2"]').getAttribute("data-mt-state")).toBe("pending");

      await page.keyboard.press("Alt+e");
      await expect.poll(() => page.locator(toggleSel).getAttribute("aria-pressed")).toBe("true");
      // An earlier case may have saved a correction for page 1, so the text the
      // editor opens with is not asserted; the new text differs from both.
      await openEditor(page, "trang 1");
      const before = await srcOf(page, "trang 1");
      await page.locator(editorSel).fill("Sửa giữa đợt dịch");
      await page.locator(editorSel).press("Enter");
      await expect.poll(() => srcOf(page, "trang 1"), { timeout: 15_000 }).not.toBe(before);

      // The swap and the pill update run in the same task, so the pill is
      // already final once the new src is visible.
      expect(await page.locator(pillSel).getAttribute("data-kind")).toBe("running");
      expect(await page.locator(stopSel).isVisible()).toBe(true);
      expect(await page.locator(toggleSel).getAttribute("aria-pressed")).toBe("true");
    } finally {
      await page.close();
      stub.release();
      await stub.close();
    }
  }, 180_000);

  it("leaves edit mode off when Alt+E lands while an edit is still rendering", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    let worker: Worker | undefined;
    try {
      await configure(stub);
      await page.goto(`${h.origin}/basic.html`);
      await translateAll(page);

      worker = h.context
        .serviceWorkers()
        .find((w) => w.url().startsWith(`chrome-extension://${h.extensionId}/`));
      if (!worker) throw new Error("extension service worker not running");
      // The edit's bitmap decode waits for a gate the test opens, so Alt+E is
      // guaranteed to land while the render is in flight: no timing window.
      await worker.evaluate(() => {
        const g = globalThis as unknown as {
          createImageBitmap: (...a: unknown[]) => Promise<unknown>;
          __mtBitmap?: unknown;
          __mtOpenGate?: () => void;
        };
        const real = g.createImageBitmap;
        g.__mtBitmap = real;
        const gate = new Promise<void>((resolve) => {
          g.__mtOpenGate = resolve;
        });
        g.createImageBitmap = async (...a: unknown[]) => {
          await gate;
          return real.apply(globalThis, a);
        };
      });

      await page.keyboard.press("Alt+e");
      await openEditor(page, "trang 1");
      const before = await srcOf(page, "trang 1");
      await page.locator(editorSel).fill("Sửa khi đang tắt");
      await page.locator(editorSel).press("Enter");
      await page.keyboard.press("Alt+e");
      await expect.poll(() => page.locator(toggleSel).getAttribute("aria-pressed")).toBe("false");
      // Still rendering: the gate is closed.
      expect(await srcOf(page, "trang 1")).toBe(before);

      await worker.evaluate(() => (globalThis as unknown as { __mtOpenGate: () => void }).__mtOpenGate());
      await expect.poll(() => srcOf(page, "trang 1"), { timeout: 15_000 }).not.toBe(before);
      // The late render must not turn edit mode's sentence back on.
      expect(await page.locator(toggleSel).getAttribute("aria-pressed")).toBe("false");
      expect(await page.locator(`${pillSel} .mt-hud__label`).textContent()).not.toBe(EDIT_MODE_TEXT);
    } finally {
      if (worker) {
        await worker
          .evaluate(() => (globalThis as unknown as { __mtOpenGate?: () => void }).__mtOpenGate?.())
          .catch(() => undefined);
        await restoreBitmap(worker).catch(() => undefined);
      }
      await page.close();
      await stub.close();
    }
  }, 180_000);
});

// @vitest-environment node
import { describe, it, expect, afterAll, beforeAll } from "vitest";
import { launch, type Harness } from "./harness";
import { startStubServer, type StubServer } from "./stub-server";
import { TTL_MS } from "../../src/hudstate";

let h: Harness;

const pillSel = "div[data-mt-hud]";
const closeSel = `${pillSel} .mt-hud__close`;
const peekSel = `${pillSel} .mt-hud__peek`;
const editSel = `${pillSel} .mt-hud__edit`;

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

const pageSrcs = (page: import("playwright").Page): Promise<string[]> =>
  page.evaluate(() => [...document.querySelectorAll("img")].map((i) => i.src));

describe("persistent HUD controls", () => {
  it("survives the old done TTL, and X leaves translations and jobs alone", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await page.goto(`${h.origin}/basic.html`);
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
      const srcs = await pageSrcs(page);
      const requests = stub.requests.length;
      expect(requests).toBeGreaterThan(0);

      // The old done TTL (4s) used to hide the whole pill here, taking Gốc/Sửa
      // with it. Waiting well past it is the point of the test.
      await page.waitForTimeout(TTL_MS.done + 4_000);
      expect(await page.locator(pillSel).isVisible()).toBe(true);
      expect(await page.locator(peekSel).count()).toBe(1);
      expect(await page.locator(editSel).count()).toBe(1);
      expect(await page.locator(closeSel).getAttribute("aria-label")).toBe("Đóng thanh công cụ");

      // Entering edit mode must keep the pill (the toggle is the exit), and the
      // pill must survive a real editor being open.
      await page.locator(editSel).click();
      expect(await page.locator(editSel).getAttribute("aria-pressed")).toBe("true");
      expect(await page.locator(pillSel).isVisible()).toBe(true);

      // Open the block editor for the stub's single block (page box 40,40 300x120
      // on an 800x1200 page, displayed 1:1), so the close has a live editor to
      // release rather than only a mode flag.
      const page1 = page.locator('img[alt="trang 1"]');
      await page1.click({ position: { x: 100, y: 100 } });
      await page.waitForSelector("[data-mt-edit] textarea", { timeout: 15_000 });

      await page.locator(closeSel).click();
      expect(await page.locator(pillSel).isVisible()).toBe(false);
      // Edit mode is left and the open editor is gone, so no invisible editor
      // swallows later clicks.
      expect(await page.locator(editSel).getAttribute("aria-pressed")).toBe("false");
      expect(await page.locator("[data-mt-edit]").count()).toBe(0);

      // The same block click must not reopen an editor through a hidden mode.
      await page1.click({ position: { x: 100, y: 100 } });
      await page.waitForTimeout(500);
      expect(await page.locator("[data-mt-edit]").count()).toBe(0);

      // Closing is not a stop: translations stay decodable, nothing was
      // cancelled or re-sent. `decode()` is the real check — a revoked blob
      // keeps its URL string and only fails when decoded again.
      const decoded = await page.evaluate(async () =>
        Promise.all([...document.querySelectorAll("img")].map((i) => i.decode().then(() => true, () => false))),
      );
      expect(decoded).toEqual([true, true]);
      expect(await pageSrcs(page)).toEqual(srcs);
      expect(stub.requests.length).toBe(requests);
      expect(stub.aborted.length).toBe(0);
      expect(
        await page.evaluate(() =>
          [...document.querySelectorAll("img[data-mt-state]")].every(
            (i) => i.getAttribute("data-mt-state") === "done",
          ),
        ),
      ).toBe(true);

      // The same settled view must not repop the pill on a re-render...
      await page.evaluate(() => window.scrollBy(0, 40));
      await page.waitForTimeout(1_000);
      expect(await page.locator(pillSel).isVisible()).toBe(false);

      // ...but an explicit action (Alt+E) reopens it.
      await page.keyboard.press("Alt+e");
      expect(await page.locator(pillSel).isVisible()).toBe(true);
      expect(await page.locator(editSel).getAttribute("aria-pressed")).toBe("true");
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);
});

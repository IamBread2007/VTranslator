// @vitest-environment node
import { describe, it, expect, afterAll, beforeAll } from "vitest";
import { launch, type Harness } from "./harness";
import { startStubServer, type StubServer } from "./stub-server";

let h: Harness;

const pillSel = "div[data-mt-hud]";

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

describe("a page wrapped in <picture>", () => {
  it("shows the translated blob instead of the sibling <source>", async () => {
    // A <source srcset> outranks the <img>'s own src, so writing our blob into
    // src alone changes the attribute but not the bitmap on screen. currentSrc
    // is the URL the browser actually picked, so that is what this asserts.
    const stub = await startStubServer();
    const page = await h.context.newPage();
    try {
      await configure(stub);
      await page.goto(`${h.origin}/picture.html`);
      await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });

      await page.keyboard.press("Alt+t");
      await page.waitForFunction(
        () => document.querySelector("#page")?.getAttribute("data-mt-state") === "done",
        undefined,
        { timeout: 60_000 },
      );

      // Polled: the browser swaps currentSrc only once the new source has loaded.
      await expect
        .poll(() => page.evaluate(() => (document.querySelector("#page") as HTMLImageElement).currentSrc), {
          timeout: 10_000,
        })
        .toMatch(/^blob:/);
      expect(await page.evaluate(() => document.querySelector("picture source")?.hasAttribute("srcset"))).toBe(false);
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);
});

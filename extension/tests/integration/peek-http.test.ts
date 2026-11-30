// @vitest-environment node
import { describe, it, expect, afterAll, beforeAll } from "vitest";
import { launch, type Harness } from "./harness";
import { startStubServer, type StubServer } from "./stub-server";

type Page = import("playwright").Page;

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

/** Open a fixture and translate every page on it. */
async function translated(page: Page, stub: StubServer, file: string): Promise<void> {
  await configure(stub);
  await page.goto(`${h.origin}/${file}`);
  await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });
  await page.keyboard.press("Alt+t");
  await page.waitForFunction(
    () => {
      const imgs = [...document.querySelectorAll("img")];
      return imgs.length > 0 && imgs.every((i) => i.getAttribute("data-mt-state") === "done");
    },
    undefined,
    { timeout: 90_000 },
  );
}

/** What each page claims and shows; read in the page, where the observer runs. */
const pages = (page: Page) =>
  page.evaluate(() =>
    [...document.querySelectorAll("img")].map((i) => ({
      state: i.getAttribute("data-mt-state"),
      blob: i.getAttribute("data-mt-blob"),
      original: i.getAttribute("data-mt-original-src"),
      originalSet: i.getAttribute("data-mt-original-srcset"),
      src: i.getAttribute("src"),
      srcset: i.getAttribute("srcset"),
      currentSrc: i.currentSrc,
    })),
  );

// Gốc and Alt+O both go through togglePeek; the per-image hold makes the same
// showOriginal / showTranslated writes on a single element.
const triggers: { name: string; hold(page: Page): Promise<void>; release(page: Page): Promise<void> }[] = [
  {
    name: "the Gốc pill button",
    hold: async (page) => {
      await page.getByRole("button", { name: "Gốc", exact: true }).hover();
      await page.mouse.down();
    },
    release: (page) => page.mouse.up(),
  },
  {
    name: "Alt+O",
    hold: async (page) => {
      await page.keyboard.down("Alt");
      await page.keyboard.down("o");
    },
    release: async (page) => {
      await page.keyboard.up("o");
      await page.keyboard.up("Alt");
    },
  },
];

describe("hold-to-peek on http(s)-served pages", () => {
  for (const file of ["basic.html", "srcset.html"]) {
    for (const trigger of triggers) {
      it(`${file}: holding ${trigger.name} shows the original and release brings the translation back`, async () => {
        const stub = await startStubServer();
        const page = await h.context.newPage();
        try {
          await translated(page, stub, file);
          const before = await pages(page);
          for (const p of before) {
            expect(p.blob).toMatch(/^blob:/);
            expect(p.original).toMatch(/^http:\/\//);
          }

          // The original is a plain http URL, the case the old blob-only guard
          // mistook for the site swapping the page.
          await trigger.hold(page);
          await expect
            .poll(async () => (await pages(page)).map(({ state, src, srcset }) => ({ state, src, srcset })), {
              timeout: 10_000,
            })
            .toEqual(before.map((p) => ({ state: "done", src: p.original, srcset: p.originalSet })));

          // currentSrc is what the browser paints: a srcset left behind by the
          // peek would outrank our blob in src.
          await trigger.release(page);
          await expect
            .poll(
              async () =>
                (await pages(page)).map(({ state, src, srcset, currentSrc }) => ({ state, src, srcset, currentSrc })),
              { timeout: 10_000 },
            )
            .toEqual(before.map((p) => ({ state: "done", src: p.blob, srcset: null, currentSrc: p.blob })));
        } finally {
          await page.close();
          await stub.close();
        }
      }, 180_000);
    }
  }

  it("still clears a translation when the site swaps in a new http source", async () => {
    const stub = await startStubServer();
    const page = await h.context.newPage();
    try {
      await translated(page, stub, "basic.html");
      // A main-world write, like a reader advancing one reused node.
      await page.evaluate((src) => {
        document.querySelector("img")!.setAttribute("src", src);
      }, `${h.origin}/page/3.png`);
      await expect
        .poll(() => page.evaluate(() => document.querySelector("img")!.getAttribute("data-mt-state")), {
          timeout: 10_000,
        })
        .toBeNull();
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);
});

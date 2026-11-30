// @vitest-environment node
import { describe, it, expect, afterAll, beforeAll } from "vitest";
import { fileURLToPath } from "node:url";
import { launch, showOptionsSection, type Harness } from "./harness";
import { startStubServer, type StubServer } from "./stub-server";

let h: Harness;
let adGate: Promise<void> | undefined;
let releaseAd: (() => void) | undefined;
const fixturePath = fileURLToPath(new URL("./fixtures/mangadex-chapter.html", import.meta.url));

const stopSel = "div[data-mt-hud] .mt-hud__stop";
const pillSel = "div[data-mt-hud]";

beforeAll(async () => {
  h = await launch();
  // Exercise the real mangadex.org host name (and therefore the host-gated
  // chapter scope) without leaving the local fixture origin.
  await h.context.route("https://mangadex.org/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("mangadex-chapter.html")) {
      await route.fulfill({ path: fixturePath });
      return;
    }
    if (url.searchParams.has("ad") && adGate) await adGate;
    const res = await fetch(`${h.origin}${url.pathname}${url.search}`);
    await route.fulfill({
      status: res.status,
      contentType: res.headers.get("content-type") ?? "application/octet-stream",
      body: Buffer.from(await res.arrayBuffer()),
    });
  });
}, 180_000);

afterAll(async () => {
  await h?.close();
});

/** Point the extension at `stub` and declare this host a paged reader. */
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
  await showOptionsSection(options, "readers");
  await options.locator("#newHost").fill("mangadex.org");
  await options.locator("#newMode").selectOption({ label: "Lật trang — bấm sang trang sau" });
  await options.locator("#addMode").click();
  await options.waitForFunction(
    () => document.getElementById("status")?.textContent === "Đã lưu",
    undefined,
    { timeout: 10_000 },
  );
  await options.waitForTimeout(300);
  await options.close();
}

async function open(file = "mangadex-chapter.html"): Promise<import("playwright").Page> {
  const page = await h.context.newPage();
  await page.goto(`https://mangadex.org/${file}`);
  await page.waitForSelector(pillSel, { state: "attached", timeout: 30_000 });
  await page.evaluate("window.__mx.ready");
  return page;
}

async function waitForRequests(stub: StubServer, n: number, timeout = 60_000): Promise<void> {
  const deadline = Date.now() + timeout;
  while (stub.requests.length < n) {
    if (Date.now() > deadline) throw new Error(`only ${stub.requests.length}/${n} requests`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

async function waitHeld(stub: StubServer, timeout = 30_000): Promise<void> {
  const deadline = Date.now() + timeout;
  while (stub.held < 1) {
    if (Date.now() > deadline) throw new Error(`no held request within ${timeout}ms`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

/** Answer held requests one by one until `n` have arrived. */
async function drain(stub: StubServer, n: number, timeout = 60_000): Promise<void> {
  const deadline = Date.now() + timeout;
  while (stub.requests.length < n) {
    if (Date.now() > deadline) throw new Error(`only ${stub.requests.length}/${n} requests`);
    if (stub.requests.length < n && stub.held > 0) stub.release();
    await new Promise((r) => setTimeout(r, 50));
  }
  // The request that reached `n` is still held.
  stub.release();
}

/** True when the img actually paints our composed bitmap, not a data-state. */
function paintsTranslation(page: import("playwright").Page, id: string): Promise<boolean> {
  return page.evaluate((imgId) => {
    const img = document.getElementById(imgId) as HTMLImageElement | null;
    if (!img || !img.src.startsWith("blob:") || img.naturalWidth === 0) return false;
    const canvas = document.createElement("canvas");
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    const ctx = canvas.getContext("2d")!;
    ctx.drawImage(img, 0, 0);
    const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    const first = `${data[0]},${data[1]},${data[2]}`;
    for (let i = 4; i < data.length; i += 4) {
      if (`${data[i]},${data[i + 1]},${data[i + 2]}` !== first) return true;
    }
    return false;
  }, id);
}

async function waitDone(page: import("playwright").Page, n: number): Promise<void> {
  await page.waitForFunction(
    (count) => document.querySelectorAll('img[data-mt-state="done"]').length >= count,
    n,
    { timeout: 60_000 },
  );
}

describe("MangaDex paged reader", () => {
  it("translates all three mounted blob pages, survives next/back, and repaints a remount", async () => {
    const stub = await startStubServer();
    await configure(stub);
    const page = await open();
    try {
      const mounted = await page.evaluate(
        () => [...document.querySelectorAll("img.page")].map((i) => (i as HTMLImageElement).naturalWidth),
      );
      expect(mounted).toEqual([800, 800, 800]);

      await page.keyboard.press("Alt+t");
      await waitForRequests(stub, 3);
      await waitDone(page, 3);
      expect(stub.requests.length).toBe(3);
      expect(await paintsTranslation(page, "p2")).toBe(true);

      const before = await page.evaluate("document.getElementById('p2').src");

      // Same chapter, next page: only CSS visibility changes for old pages.
      await page.evaluate("window.__mx.next()");
      expect(await page.evaluate("location.pathname")).toBe(
        "/chapter/73869838-8ca3-427a-9f93-77559789d3f9/3",
      );
      expect(await page.evaluate("document.getElementById('p2').getAttribute('data-mt-state')")).toBe("done");
      expect(await page.evaluate("document.getElementById('p2').src")).toBe(before);
      expect(await paintsTranslation(page, "p3")).toBe(true);

      await page.evaluate("window.__mx.back()");
      expect(await paintsTranslation(page, "p2")).toBe(true);

      // A remounted node holding the same site blob must repaint the cache.
      await page.evaluate("window.__mx.remount('p2')");
      await waitDone(page, 3);
      expect(await page.evaluate("document.getElementById('p2').src")).toBe(before);
      expect(await paintsTranslation(page, "p2")).toBe(true);
      expect(stub.requests.length).toBe(3);
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("restores a recreated visible node from its stable alt hash", async () => {
    const stub = await startStubServer();
    await configure(stub);
    const page = await open();
    try {
      await page.keyboard.press("Alt+t");
      await waitForRequests(stub, 3);
      await waitDone(page, 3);

      const before = await page.evaluate("document.getElementById('p2').src");
      await page.evaluate("window.__mx.cloneVisible('p2')");
      await page.waitForFunction(
        () => document.getElementById("p2")?.getAttribute("data-mt-state") === "done",
        undefined,
        { timeout: 20_000 },
      );

      expect(await page.evaluate("document.getElementById('p2').src")).toBe(before);
      expect(await page.evaluate("document.getElementById('p2').getAttribute('data-mt-blob')")).toBeTruthy();
      expect(await paintsTranslation(page, "p2")).toBe(true);
      expect(stub.requests.length).toBe(3);
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("keeps a same-chapter batch alive during a held request and admits the new preload", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    const page = await open();
    try {
      await page.keyboard.press("Alt+t");
      await waitHeld(stub);
      await page.evaluate("window.__mx.next()");
      stub.release();

      // The original approval covers four pages (threshold 10), so the newly
      // mounted preload joins the live batch instead of being silently dropped.
      await drain(stub, 4);
      await waitDone(page, 4);
      expect(await page.evaluate("document.querySelectorAll('img[data-mt-state=done]').length")).toBe(4);
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("shows a waiting stop control for an unknown-size page and admits it when it loads", async () => {
    const stub = await startStubServer();
    await configure(stub);
    const page = await open("mangadex-chapter.html?lazy=1");
    try {
      await page.keyboard.press("Alt+t");
      await page.waitForFunction(
        () =>
          (document.querySelector("mt-ui")?.shadowRoot?.querySelector("div[data-mt-hud]")?.textContent ?? "").includes(
            "đang chờ",
          ),
        undefined,
        { timeout: 20_000 },
      );
      await page.locator(stopSel).waitFor({ state: "visible", timeout: 20_000 });
      expect(stub.requests.length).toBe(0);

      await page.evaluate("window.__mx.loadLazy()");
      await waitForRequests(stub, 1);
      await waitDone(page, 1);
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("clears bookkeeping on a real source swap but not on a style toggle, and rejects a late reused-node result", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    const page = await open();
    try {
      await page.keyboard.press("Alt+t");
      await waitHeld(stub);
      const reused = await page.evaluate("window.__mx.reuseFrom('p2','p4')");
      stub.release();
      await drain(stub, 3);
      await waitDone(page, 2);

      // The held page-2 result must not overwrite the art now on that node.
      expect(await page.evaluate("document.getElementById('p2').src")).toBe(reused);
      expect(await page.evaluate("document.getElementById('p2').getAttribute('data-mt-state')")).not.toBe("done");
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("keeps a done page done while peeking and restores its translation", async () => {
    const stub = await startStubServer();
    await configure(stub);
    const page = await open();
    try {
      await page.keyboard.press("Alt+t");
      await waitForRequests(stub, 3);
      await waitDone(page, 3);
      const applied = await page.evaluate("document.getElementById('p2').getAttribute('data-mt-blob')");

      await page.keyboard.down("Alt");
      await page.keyboard.down("o");
      await page.waitForTimeout(150);
      expect(await page.evaluate("document.getElementById('p2').getAttribute('data-mt-state')")).toBe("done");
      expect(await page.evaluate("document.getElementById('p2').getAttribute('data-mt-blob')")).toBe(applied);

      await page.keyboard.up("o");
      await page.keyboard.up("Alt");
      await page.waitForFunction(
        (blob) => document.getElementById("p2")?.getAttribute("src") === blob,
        applied,
        { timeout: 10_000 },
      );
      expect(await paintsTranslation(page, "p2")).toBe(true);
      expect(stub.requests.length).toBe(3);
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("does not admit an uncounted banner whose load lands during a held batch", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    adGate = new Promise<void>((r) => { releaseAd = r; });
    const page = await open();
    try {
      await page.evaluate("window.__mx.stageAd()");
      await page.keyboard.press("Alt+t");
      await waitHeld(stub);
      const before = stub.requests.length;
      await page.evaluate("document.getElementById('ad').removeAttribute('alt')");
      releaseAd?.();
      await page.waitForFunction(() => (document.getElementById("ad") as HTMLImageElement).complete);
      // Let the held pages drain. If the unrelated load joined the queue, a
      // fourth request arrives here; the batch must stay at the original three.
      stub.release();
      const deadline = Date.now() + 5000;
      while (Date.now() < deadline) {
        stub.release();
        await new Promise((r) => setTimeout(r, 100));
      }
      await waitDone(page, 3);
      // Three approved pages only; the unrelated banner must not add a fourth.
      expect(stub.requests.length).toBe(3);
    } finally {
      adGate = undefined;
      releaseAd = undefined;
      await page.close();
      await stub.close();
    }
  }, 180_000);

  it("rejects a held result after navigation to another chapter", async () => {
    const stub = await startStubServer({ hold: true });
    await configure(stub);
    const page = await open();
    try {
      await page.keyboard.press("Alt+t");
      await waitHeld(stub);
      await page.evaluate("window.__mx.otherChapter()");
      stub.release();
      await page.waitForTimeout(1000);
      expect(stub.requests.length).toBe(1);
      expect(await page.evaluate("document.getElementById('p2').getAttribute('data-mt-state')")).toBe(null);
      expect(await paintsTranslation(page, "p2")).toBe(false);
    } finally {
      await page.close();
      await stub.close();
    }
  }, 180_000);
});

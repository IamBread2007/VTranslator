// @vitest-environment node
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { LlmOptions } from "../../src/types";
import { launch, type Harness } from "./harness";
import { multipartField, startStubServer, type StubServer } from "./stub-server";

let h: Harness;

beforeAll(async () => {
  h = await launch();
}, 120_000);

afterAll(async () => {
  await h?.close();
});

async function openOptions(): Promise<import("playwright").Page> {
  const page = await h.context.newPage();
  await page.goto(`chrome-extension://${h.extensionId}/options.html`);
  // The provider form is populated after the asynchronous settings load; the
  // server URL is the simplest marker that hydration finished.
  await page.waitForFunction(
    () =>
      (document.getElementById("serverUrl") as HTMLInputElement | null)?.value
        .length,
  );
  return page;
}

describe("options provider form", () => {
  it("submits on the first Save click even when blur would move the button", async () => {
    const page = await openOptions();

    await page.locator("#providerBaseUrl").fill("ftp://invalid");
    await page.locator("#providerModel").fill(" ");

    // A real pointer click: Chromium focuses the button on mousedown, so the
    // model's blur fires before mouseup. Writing inline errors there used to
    // grow the form by ~29px and the click landed on the fieldset instead.
    await page.locator("#providerSave").click();

    await page.locator("#providerErrorSummary").waitFor({ state: "visible" });
    expect(await page.locator("#providerBaseUrlError").isVisible()).toBe(true);
    expect(await page.locator("#providerModelError").isVisible()).toBe(true);
    expect(
      await page.evaluate(() => document.activeElement?.id ?? ""),
    ).toBe("providerErrorSummary");

    const stored = await page.evaluate(() => chrome.storage.local.get("provider"));
    expect(stored.provider).toBeUndefined();
    await page.close();
  });

  it("still validates when focus leaves a field for another control", async () => {
    const page = await openOptions();

    await page.locator("#providerBaseUrl").fill("ftp://invalid");
    await page.locator("#providerApiKey").focus();

    await page.locator("#providerBaseUrlError").waitFor({ state: "visible" });
    await page.close();
  });
});

describe("stub multipart options parsing", () => {
  const options = {
    source_lang: "auto",
    target_lang: "vi",
    prev_context: ["trước"],
    llm: {
      base_url: "http://127.0.0.1:9/v1",
      api_key: "sk-test-nested",
      model: "nested-vision",
      vision: true,
    },
  };

  it("keeps a nested provider object intact", () => {
    const raw =
      '--test-boundary\r\ncontent-disposition: form-data; name="image"; filename="p.png"\r\n' +
      'content-type: image/png\r\n\r\nnot-json }\r\n' +
      '--test-boundary\r\ncontent-disposition: form-data; name="options"\r\n\r\n' +
      `${JSON.stringify(options)}\r\n--test-boundary--\r\n`;

    const field = multipartField(raw, "multipart/form-data; boundary=test-boundary", "options");
    expect(field).toBe(JSON.stringify(options));
    expect(JSON.parse(field as string)).toEqual(options);
  });
});

describe("provider changes without restarting", () => {
  // narrowProvider (settings.ts) always stores a kind; these profiles are
  // OpenAI-compatible, so the stored record carries kind "openai".
  const A = {
    kind: "openai" as const,
    baseUrl: "http://127.0.0.1:9101/v1",
    apiKey: "sk-test-provider-a",
    model: "model-a",
    vision: true,
  };
  const B = {
    kind: "openai" as const,
    baseUrl: "http://127.0.0.1:9102/v1",
    apiKey: "sk-test-provider-b",
    model: "model-b",
    vision: false,
  };
  const wire = (p: typeof A): LlmOptions => ({
    kind: "openai",
    base_url: p.baseUrl,
    api_key: p.apiKey,
    model: p.model,
    vision: p.vision,
  });

  async function saveServer(page: import("playwright").Page, stub: StubServer): Promise<void> {
    await page.locator("#serverUrl").fill(stub.origin);
    await page.locator("#form button[type=submit]").click();
    await page.waitForFunction(
      () => (document.getElementById("status")?.textContent ?? "").includes("Đã lưu"),
      undefined,
      { timeout: 30_000 },
    );
  }

  async function saveProvider(page: import("playwright").Page, p: typeof A): Promise<void> {
    await page.locator("#providerBaseUrl").fill(p.baseUrl);
    await page.locator("#providerApiKey").fill(p.apiKey);
    await page.locator("#providerModel").fill(p.model);
    await page.locator("#providerVision").setChecked(p.vision);
    await page.locator("#providerSave").click();
    await expect
      .poll(() => page.evaluate(() => chrome.storage.local.get("provider")))
      .toEqual({ provider: p });
  }

  async function translate(page: import("playwright").Page, image: number): Promise<void> {
    // Select by alt: a successful translation swaps src to a data: URL.
    const img = page.locator(`img[alt="trang ${image}"]`);
    await img.scrollIntoViewIfNeeded();
    await img.hover();
    await page.getByRole("button", { name: "Dịch", exact: true }).click();
    await expect
      .poll(() => img.getAttribute("data-mt-state"), { timeout: 60_000 })
      .toBe("done");
  }

  it("uses provider B on the next image without reloading the reader", async () => {
    const stub = await startStubServer();
    const options = await openOptions();
    const reader = await h.context.newPage();
    try {
      await saveServer(options, stub);
      await saveProvider(options, A);

      await reader.goto(`${h.origin}/basic.html`);
      await reader.waitForSelector("div[data-mt-hud]", { state: "attached", timeout: 15_000 });
      await translate(reader, 1);
      expect(stub.requests).toHaveLength(1);
      expect(stub.requests[0].llm).toEqual(wire(A));

      const first = reader.locator('img[alt="trang 1"]');
      expect(await first.getAttribute("data-mt-state")).toBe("done");
      const firstSrc = await first.getAttribute("src");
      expect(firstSrc).toMatch(/^blob:/);
      expect(await first.getAttribute("data-mt-blob")).toBe(firstSrc);

      await saveProvider(options, B);
      expect(await first.getAttribute("data-mt-state")).toBe("done");
      expect(await first.getAttribute("src")).toBe(firstSrc);
      expect(await first.getAttribute("data-mt-blob")).toBe(firstSrc);

      await translate(reader, 2);
      expect(stub.requests).toHaveLength(2);
      expect(stub.requests[1].llm).toEqual(wire(B));

      expect(await first.getAttribute("data-mt-state")).toBe("done");
      expect(await first.getAttribute("src")).toBe(firstSrc);
      expect(await first.getAttribute("data-mt-blob")).toBe(firstSrc);
    } finally {
      await options.close();
      await reader.close();
      await stub.close();
    }
  });
});

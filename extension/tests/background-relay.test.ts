import { beforeEach, describe, expect, it, vi } from "vitest";

// The worker registers its chrome listeners at import time, so each case needs
// a fresh module registry with a freshly stubbed chrome global.
type Listener = (...args: unknown[]) => void;

interface RelayHarness {
  onMessage: Listener;
  /** Every fetch the worker attempted, in order. */
  fetches: { url: string; init?: RequestInit }[];
}

function b64(text: string): string {
  return Buffer.from(text, "utf8").toString("base64");
}

interface LoadOptions {
  /** Sync and local reads both return this, so either area can supply a value. */
  stored?: Record<string, unknown>;
  /** 1-based storage-read call (sync/local share the counter) to block on. */
  gateStorageFromCall?: number;
  gate?: Promise<void>;
  onGatedRead?: () => void;
}

async function loadWorker(opts: LoadOptions = {}): Promise<RelayHarness> {
  const onMessageHolder: { fn?: Listener } = {};
  const fetches: { url: string; init?: RequestInit }[] = [];
  let storageCalls = 0;
  const storageGet = vi.fn(async () => {
    storageCalls += 1;
    if (opts.gateStorageFromCall !== undefined && storageCalls >= opts.gateStorageFromCall) {
      if (storageCalls === opts.gateStorageFromCall) opts.onGatedRead?.();
      await opts.gate;
    }
    return opts.stored ?? {};
  });

  globalThis.fetch = (async (url: string | URL | Request, init?: RequestInit) => {
    const target = String(url);
    fetches.push({ url: target, init });
    // A page-scoped blob URL must never be reached from the worker: doing so
    // throws exactly this in Chrome, and the old code did it on every page.
    if (target.startsWith("blob:")) throw new TypeError("Failed to fetch");
    if (!target.startsWith("http://127.0.0.1:8765/")) {
      // Ordinary image host: valid bitmap bytes for the worker's normal path.
      return new Response(new Blob([new Uint8Array([137, 80, 78, 71])], { type: "image/png" }));
    }
    return new Response(
      JSON.stringify({
        width: 10,
        height: 20,
        inpainted_png: "",
        resolved_source_lang: "pt",
        blocks: [],
        warnings: [],
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
  }) as unknown as typeof fetch;

  (globalThis as { chrome: unknown }).chrome = {
    runtime: {
      getURL: (p: string) => `chrome-extension://abcdefghijklmnop/${p}`,
      lastError: undefined,
      onInstalled: { addListener: vi.fn() },
      onMessage: {
        addListener: (fn: Listener) => {
          onMessageHolder.fn = fn;
        },
      },
    },
    contextMenus: {
      removeAll: vi.fn((cb?: () => void) => cb?.()),
      create: vi.fn(),
      onClicked: { addListener: vi.fn() },
    },
    commands: { onCommand: { addListener: vi.fn() } },
    action: { setBadgeText: vi.fn(), setBadgeBackgroundColor: vi.fn() },
    tabs: { query: vi.fn(() => Promise.resolve([])), sendMessage: vi.fn() },
    declarativeNetRequest: { updateSessionRules: vi.fn(() => Promise.resolve()) },
    storage: {
      sync: { get: storageGet },
      local: { get: storageGet },
    },
  } as unknown as typeof chrome;

  vi.resetModules();
  await import("../src/background");

  const fn = onMessageHolder.fn;
  if (!fn) throw new Error("onMessage listener was never registered");
  return { onMessage: fn, fetches };
}

function translate(
  h: RelayHarness,
  msg: Record<string, unknown>,
): Promise<{ error?: string; step?: string }> {
  return new Promise((resolve) => {
    h.onMessage(msg, { tab: { id: 1 } }, (r: unknown) => resolve(r as never));
  });
}

describe("blob: relay in the worker", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("uses relayed imageData instead of fetching the page-scoped blob URL", async () => {
    const h = await loadWorker();
    const payload = "relayed-page-bytes";

    const resp = await translate(h, {
      type: "translate",
      url: "blob:https://mangadex.org/1e2f3a4b",
      pageUrl: "https://mangadex.org/chapter/abc",
      prevContext: [],
      batchId: "B1",
      imageData: { b64: b64(payload), mime: "image/png" },
    });

    expect(resp).toMatchObject({ width: 10, height: 20, resolved_source_lang: "pt" });
    // Exactly one request, to the local server. A blob URL fetch from the
    // service worker is the original MangaDex failure.
    expect(h.fetches.map((f) => f.url)).toEqual(["http://127.0.0.1:8765/translate"]);
    const form = h.fetches[0].init?.body as FormData;
    const image = form.get("image") as File;
    expect(image.type).toBe("image/png");
    expect(Buffer.from(await image.arrayBuffer()).toString("utf8")).toBe(payload);
  });

  it("keeps the normal URL fetch when no relayed bytes are present", async () => {
    const h = await loadWorker();

    const resp = await translate(h, {
      type: "translate",
      url: "https://x.test/a.png",
      pageUrl: "https://x.test/",
      prevContext: [],
      batchId: "B2",
    });

    expect(resp).toMatchObject({ width: 10, height: 20 });
    // Our stub answers every non-blob URL, so the image fetch is the first call.
    expect(h.fetches[0].url).toBe("https://x.test/a.png");
    expect(h.fetches[1].url).toBe("http://127.0.0.1:8765/translate");
  });

  it("reports a malformed relay payload instead of hanging", async () => {
    const h = await loadWorker();

    const resp = await translate(h, {
      type: "translate",
      url: "blob:https://mangadex.org/bad",
      pageUrl: "https://mangadex.org/chapter/abc",
      prevContext: [],
      batchId: "B3",
      imageData: { b64: "not base64!!", mime: "image/png" },
    });

    expect(resp.error).toBeTruthy();
    // Nothing was sent to the server: there were no usable bytes.
    expect(h.fetches.some((f) => f.url.includes("/translate"))).toBe(false);
  });

  it("does not dispatch a relayed request stopped during its settings read", async () => {
    let openGate!: () => void;
    const gate = new Promise<void>((resolve) => {
      openGate = resolve;
    });
    let markReached!: () => void;
    const reached = new Promise<void>((resolve) => {
      markReached = resolve;
    });
    const h = await loadWorker({
      gateStorageFromCall: 3,
      gate,
      onGatedRead: markReached,
    });

    const pending = translate(h, {
      type: "translate",
      url: "blob:https://mangadex.org/revoked",
      pageUrl: "https://mangadex.org/chapter/abc",
      prevContext: [],
      batchId: "B4",
      imageData: { b64: b64("relayed-page-bytes"), mime: "image/png" },
    });

    // Call 3 is callServer's own settings read: the handler's read has already
    // completed, so the entry abort check has passed. Only a post-await re-check
    // can still honour a Stop delivered in this window.
    await reached;
    h.onMessage({ type: "mt-stop", batchId: "B4", tabId: 1 }, {}, () => undefined);
    openGate();

    await expect(pending).resolves.toMatchObject({ step: "stopped" });
    expect(h.fetches).toEqual([]);
  });
});

describe("provider relay payload", () => {
  function translateOptions(h: RelayHarness): Record<string, unknown> {
    const call = h.fetches.find((f) => f.url.endsWith("/translate"));
    if (!call) throw new Error("the worker never reached /translate");
    return JSON.parse(String((call.init?.body as FormData).get("options")));
  }

  const relayed = {
    type: "translate",
    url: "https://mangadex.org/page/1",
    pageUrl: "https://mangadex.org/chapter/abc",
    prevContext: [],
    batchId: "B1",
    imageData: { b64: b64("relayed-page-bytes"), mime: "image/png" },
  };

  it("test_translate_includes_saved_provider_and_omits_unconfigured_provider", async () => {
    const configured = await loadWorker({
      stored: {
        provider: {
          baseUrl: "http://127.0.0.1:8080/v1",
          apiKey: "local-secret",
          model: "local-model",
          vision: false,
        },
      },
    });
    await translate(configured, relayed);
    expect(translateOptions(configured).llm).toEqual({
      kind: "openai",
      base_url: "http://127.0.0.1:8080/v1",
      api_key: "local-secret",
      model: "local-model",
      vision: false,
    });

    for (const provider of [
      { baseUrl: "", apiKey: "local-secret", model: "local-model", vision: false },
      { baseUrl: "http://127.0.0.1:8080/v1", apiKey: "local-secret", model: "", vision: false },
      // The rule is trimmed non-empty, so padding alone must not count.
      { baseUrl: "   ", apiKey: "local-secret", model: "local-model", vision: false },
      { baseUrl: "http://127.0.0.1:8080/v1", apiKey: "local-secret", model: " \t ", vision: false },
    ]) {
      const unconfigured = await loadWorker({ stored: { provider } });
      await translate(unconfigured, relayed);
      expect(translateOptions(unconfigured)).not.toHaveProperty("llm");
    }

    const padded = await loadWorker({
      stored: {
        provider: {
          baseUrl: "  http://127.0.0.1:8080/v1  ",
          apiKey: "local-secret",
          model: "  local-model  ",
          vision: false,
        },
      },
    });
    await translate(padded, relayed);
    expect(translateOptions(padded).llm).toEqual({
      kind: "openai",
      base_url: "http://127.0.0.1:8080/v1",
      api_key: "local-secret",
      model: "local-model",
      vision: false,
    });

    const malformed = await loadWorker({
      stored: {
        provider: {
          baseUrl: "http://127.0.0.1:8080/v1",
          apiKey: 123,
          model: "local-model",
          vision: "yes",
        },
      },
    });
    await translate(malformed, relayed);
    expect(translateOptions(malformed).llm).toEqual({
      kind: "openai",
      base_url: "http://127.0.0.1:8080/v1",
      api_key: "",
      model: "local-model",
      vision: true,
    });
  });
});

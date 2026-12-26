import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The worker registers its chrome listeners at import time, so each case needs
// a fresh module registry with a freshly stubbed chrome global — otherwise the
// second import would reuse listeners bound to the previous mock.
type Listener = (...args: unknown[]) => void;

// Compositing needs OffscreenCanvas/createImageBitmap and layout wasm, neither
// present in the node test environment; the worker's orchestration around the
// helpers is what these cases pin down.
const renderMocks = vi.hoisted(() => ({
  patchInpaintedCrop: vi.fn(),
  renderPage: vi.fn(),
  blobToB64: vi.fn(),
}));

vi.mock("../src/render", () => ({
  patchInpaintedCrop: renderMocks.patchInpaintedCrop,
  renderPage: renderMocks.renderPage,
  blobToB64: renderMocks.blobToB64,
}));

interface Harness {
  installed: Listener[];
  menuCreate: ReturnType<typeof vi.fn>;
  removeAll: ReturnType<typeof vi.fn>;
  setLastError: (e: chrome.runtime.LastError | undefined) => void;
  onMessage: Listener;
}

async function loadWorker(stored: Record<string, unknown> = {}): Promise<Harness> {
  const installed: Listener[] = [];
  const onMessageHolder: { fn?: Listener } = {};
  const setLastError = (e: chrome.runtime.LastError | undefined) => {
    (chrome.runtime as { lastError?: chrome.runtime.LastError }).lastError = e;
  };
  const menuCreate = vi.fn(() => {
    // A real create() that fails sets lastError on the same tick, before the
    // caller's callback runs.
    setLastError(undefined);
  });
  const removeAll = vi.fn((cb?: () => void) => {
    setLastError(undefined);
    cb?.();
  });

  (globalThis as { chrome: unknown }).chrome = {
    runtime: {
      getURL: (p: string) => `chrome-extension://abcdefghijklmnop/${p}`,
      lastError: undefined,
      onInstalled: { addListener: (fn: Listener) => installed.push(fn) },
      onMessage: {
        addListener: (fn: Listener) => {
          onMessageHolder.fn = fn;
        },
      },
    },
    contextMenus: {
      removeAll,
      create: menuCreate,
      onClicked: { addListener: vi.fn() },
    },
    commands: { onCommand: { addListener: vi.fn() } },
    action: { setBadgeText: vi.fn(), setBadgeBackgroundColor: vi.fn() },
    tabs: { query: vi.fn(() => Promise.resolve([])), sendMessage: vi.fn() },
    declarativeNetRequest: { updateSessionRules: vi.fn(() => Promise.resolve()) },
    storage: {
      sync: { get: vi.fn(async () => stored) },
      local: { get: vi.fn(async () => stored) },
    },
  } as unknown as typeof chrome;

  vi.resetModules();
  await import("../src/background");
  const fn = onMessageHolder.fn;
  if (!fn) throw new Error("onMessage listener was never registered");
  return { installed, menuCreate, removeAll, setLastError, onMessage: fn };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

function send(
  h: Harness,
  msg: Record<string, unknown>,
  sender: { tab?: { id?: number } } = { tab: { id: 1 } },
): Promise<Record<string, unknown>> {
  return new Promise((resolve) => {
    const keepOpen = h.onMessage(msg, sender, (reply: unknown) =>
      resolve(reply as Record<string, unknown>),
    );
    expect(keepOpen).toBe(true);
  });
}

function stubFetch(
  response: unknown = {},
  opts: { status?: number; delay?: boolean } = {},
): { url: string; init?: RequestInit }[] {
  const fetches: { url: string; init?: RequestInit }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
      fetches.push({ url: String(url), init });
      if (opts.delay) {
        return await new Promise<Response>((_resolve, reject) => {
          const signal = init?.signal;
          const abort = () => reject(new DOMException("aborted", "AbortError"));
          if (signal?.aborted) abort();
          else signal?.addEventListener("abort", abort, { once: true });
        });
      }
      return new Response(JSON.stringify(response), {
        status: opts.status ?? 200,
        headers: { "content-type": "application/json" },
      });
    }),
  );
  return fetches;
}

function relayBytes(text: string) {
  return {
    b64: Buffer.from(text, "utf8").toString("base64"),
    mime: "image/png",
  };
}

function formOptions(fetchCall: { init?: RequestInit }): Record<string, unknown> {
  const form = fetchCall.init?.body as FormData;
  return JSON.parse(String(form.get("options")));
}

describe("translation options forwarding", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("forwards glossary, address rules, fallbacks and strategy", async () => {
    const h = await loadWorker({
      provider: {
        kind: "openai",
        baseUrl: "http://127.0.0.1:8080/v1",
        apiKey: "local-secret",
        model: "local-model",
        vision: false,
      },
      fallbackProviders: [
        {
          kind: "openai",
          baseUrl: "  http://127.0.0.1:9000/v1  ",
          apiKey: "fb-key",
          model: "  fb-model  ",
          vision: true,
        },
        // Unusable profiles are dropped rather than forwarded half-empty.
        { kind: "openai", baseUrl: "   ", apiKey: "x", model: "m", vision: true },
        { kind: "openai", baseUrl: "http://127.0.0.1:9000/v1", apiKey: "x", model: " \t ", vision: true },
        { kind: "google", baseUrl: "", apiKey: "g-key", model: "", vision: false },
      ],
      providerStrategy: "round_robin",
    });
    const response = { width: 10, height: 20, inpainted_png: "", resolved_source_lang: "ja", blocks: [], warnings: [] };
    const fetches = stubFetch(response);
    const glossary = [{ term: "魔法", translation: "ma pháp", note: "phép thuật" }];
    const addressRules = [
      {
        speaker: "A",
        listener: "B",
        scene: "ch1",
        self_form: "tôi",
        address_form: "cậu",
        verified: true,
      },
    ];

    const reply = await send(h, {
      type: "translate",
      url: "https://x.test/p.png",
      pageUrl: "https://x.test/chapter",
      prevContext: ["trước"],
      glossary,
      addressRules,
      batchId: "B1",
      imageData: relayBytes("page-bytes"),
    });

    expect(reply).toEqual(response);
    expect(fetches.map((f) => f.url)).toEqual(["http://127.0.0.1:8765/translate"]);
    expect(formOptions(fetches[0])).toEqual({
      source_lang: "auto",
      target_lang: "vi",
      prev_context: ["trước"],
      glossary,
      address_rules: addressRules,
      llm: {
        kind: "openai",
        base_url: "http://127.0.0.1:8080/v1",
        api_key: "local-secret",
        model: "local-model",
        vision: false,
      },
      llm_fallbacks: [
        {
          kind: "openai",
          base_url: "http://127.0.0.1:9000/v1",
          api_key: "fb-key",
          model: "fb-model",
          vision: true,
        },
        { kind: "google", base_url: "", api_key: "g-key", model: "", vision: false },
      ],
      llm_strategy: "round_robin",
    });
  });

  it("omits llm and llm_fallbacks when nothing usable is configured", async () => {
    const h = await loadWorker({
      fallbackProviders: [{ kind: "openai", baseUrl: "", apiKey: "k", model: "", vision: true }],
    });
    const fetches = stubFetch();
    await send(h, {
      type: "translate",
      url: "https://x.test/p.png",
      pageUrl: "https://x.test/chapter",
      prevContext: [],
      batchId: "B2",
      imageData: relayBytes("page-bytes"),
    });
    const options = formOptions(fetches[0]);
    expect(options).not.toHaveProperty("llm");
    expect(options).not.toHaveProperty("llm_fallbacks");
    expect(options).not.toHaveProperty("glossary");
    expect(options).not.toHaveProperty("address_rules");
    expect(options.llm_strategy).toBe("failover");
  });
});

describe("translate-crop", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("posts the crop box to /translate-crop and returns the crop response", async () => {
    const h = await loadWorker({
      providerStrategy: "round_robin",
      provider: {
        kind: "google",
        baseUrl: "",
        apiKey: "",
        model: "",
        vision: true,
      },
    });
    const cropBox = { x: 10, y: 20, w: 30, h: 40 };
    const cropResponse = {
      crop_box: cropBox,
      crop_inpainted_png: "CROP_PNG",
      blocks: [],
      resolved_source_lang: "ja",
      warnings: ["cảnh báo"],
      glossary: [{ term: "t", translation: "d", note: "n" }],
      address_rules: [],
    };
    const fetches = stubFetch(cropResponse);
    const glossary = [{ term: "t", translation: "d", note: "n" }];
    const addressRules = [
      {
        speaker: "S",
        listener: "L",
        scene: "ch2",
        self_form: "em",
        address_form: "anh",
        verified: false,
      },
    ];

    const reply = await send(h, {
      type: "translate-crop",
      url: "blob:https://mangadex.org/1e2f3a4b",
      pageUrl: "https://mangadex.org/chapter/abc",
      cropBox,
      prevContext: ["trang trước"],
      glossary,
      addressRules,
      batchId: "C1",
      imageData: relayBytes("page-bytes"),
    });

    expect(reply).toEqual(cropResponse);
    expect(fetches.map((f) => f.url)).toEqual(["http://127.0.0.1:8765/translate-crop"]);
    const options = formOptions(fetches[0]);
    expect(options).toEqual({
      source_lang: "auto",
      target_lang: "vi",
      prev_context: ["trang trước"],
      glossary,
      address_rules: addressRules,
      llm: { kind: "google", base_url: "", api_key: "", model: "", vision: true },
      llm_strategy: "round_robin",
      crop_box: cropBox,
    });
    const image = (fetches[0].init?.body as FormData).get("image") as Blob;
    expect(image.type).toBe("image/png");
  });

  it("reports crop server errors with the server step", async () => {
    const h = await loadWorker();
    stubFetch({ detail: "vùng crop nằm ngoài ảnh" }, { status: 400 });

    const reply = await send(h, {
      type: "translate-crop",
      url: "https://x.test/p.png",
      pageUrl: "https://x.test/c",
      cropBox: { x: 0, y: 0, w: 10, h: 10 },
      prevContext: [],
      batchId: "C2",
      imageData: relayBytes("page-bytes"),
    });

    expect(reply).toEqual({ error: "vùng crop nằm ngoài ảnh", step: "server" });
  });

  it("reports a malformed relayed image as a fetch failure without calling the server", async () => {
    const h = await loadWorker();
    const fetches = stubFetch();

    const reply = await send(h, {
      type: "translate-crop",
      url: "blob:https://mangadex.org/bad",
      pageUrl: "https://mangadex.org/chapter/abc",
      cropBox: { x: 0, y: 0, w: 10, h: 10 },
      prevContext: [],
      batchId: "C3",
      imageData: { b64: "not base64!!", mime: "image/png" },
    });

    expect(reply.step).toBe("fetch");
    expect(reply.error).toBeTruthy();
    expect(fetches).toEqual([]);
  });

  it("honours mt-stop for an in-flight crop request", async () => {
    const h = await loadWorker();
    const fetches = stubFetch({}, { delay: true });
    const pending = send(h, {
      type: "translate-crop",
      url: "https://x.test/p.png",
      pageUrl: "https://x.test/c",
      cropBox: { x: 0, y: 0, w: 10, h: 10 },
      prevContext: [],
      batchId: "C4",
      imageData: relayBytes("page-bytes"),
    });
    await vi.waitFor(() => expect(fetches).toHaveLength(1));

    h.onMessage({ type: "mt-stop", batchId: "C4", tabId: 1 }, {}, () => undefined);

    await expect(pending).resolves.toEqual({
      error: "Đã dừng theo yêu cầu",
      step: "stopped",
    });
  });
});

describe("patch-render", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    renderMocks.patchInpaintedCrop.mockReset();
    renderMocks.renderPage.mockReset();
    renderMocks.blobToB64.mockReset();
  });

  it("patches the inpainted page, re-renders, and returns both PNGs plus overflows", async () => {
    const patched = new Blob(["patched"], { type: "image/png" });
    const rendered = new Blob(["rendered"], { type: "image/png" });
    renderMocks.patchInpaintedCrop.mockResolvedValue(patched);
    renderMocks.renderPage.mockImplementation(
      async (
        _image: Blob,
        blocks: { id: number }[],
        opts: { onOverflow?: (id: number, minPx: number) => void },
      ) => {
        opts.onOverflow?.(blocks[0].id, 12);
        return rendered;
      },
    );
    renderMocks.blobToB64
      .mockResolvedValueOnce("rendered-b64")
      .mockResolvedValueOnce("patched-b64");
    const h = await loadWorker();
    const blocks = [{ id: 7 }];

    const reply = await send(h, {
      type: "patch-render",
      inpaintedB64: Buffer.from("base-page").toString("base64"),
      cropBox: { x: 1, y: 2, w: 3, h: 4 },
      cropInpaintedB64: Buffer.from("crop-inpainted").toString("base64"),
      blocks,
    });

    expect(reply).toEqual({
      b64: "rendered-b64",
      inpaintedB64: "patched-b64",
      overflows: [[7, 12]],
    });
    expect(renderMocks.patchInpaintedCrop).toHaveBeenCalledTimes(1);
    const [baseArg, boxArg, cropArg] = renderMocks.patchInpaintedCrop.mock.calls[0] as [
      Blob,
      { x: number; y: number; w: number; h: number },
      Blob,
    ];
    expect(boxArg).toEqual({ x: 1, y: 2, w: 3, h: 4 });
    expect(baseArg.type).toBe("image/png");
    expect(cropArg.type).toBe("image/png");
    expect(Buffer.from(await baseArg.arrayBuffer()).toString("utf8")).toBe("base-page");
    expect(Buffer.from(await cropArg.arrayBuffer()).toString("utf8")).toBe("crop-inpainted");
    expect(renderMocks.renderPage).toHaveBeenCalledWith(
      patched,
      blocks,
      expect.objectContaining({ onOverflow: expect.any(Function) }),
    );
  });

  it("returns the decode error when an inpainted PNG is malformed", async () => {
    const h = await loadWorker();
    const reply = await send(h, {
      type: "patch-render",
      inpaintedB64: "not base64!!",
      cropBox: { x: 0, y: 0, w: 10, h: 10 },
      cropInpaintedB64: "crop",
      blocks: [],
    });
    expect(reply).toEqual({ error: "Ảnh nền bị lỗi (base64)" });
    expect(renderMocks.patchInpaintedCrop).not.toHaveBeenCalled();
  });
});

describe("context menu registration", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("registers the menu when the worker installs", async () => {
    const h = await loadWorker();
    expect(h.installed).toHaveLength(1);
    h.installed[0]();
    expect(h.removeAll).toHaveBeenCalledTimes(1);
    expect(h.menuCreate).toHaveBeenCalledTimes(1);
    expect(h.menuCreate.mock.calls[0][0]).toMatchObject({
      id: "mt-translate-image",
      contexts: ["image"],
    });
  });

  it("passes a callback so lastError is read, not left unchecked", async () => {
    const h = await loadWorker();
    h.installed[0]();
    // Chrome reports "Unchecked runtime.lastError" precisely when no callback
    // reads it; a missing callback is the whole bug being guarded here.
    expect(h.menuCreate.mock.calls[0][1]).toBeTypeOf("function");
  });

  it("survives a duplicate id instead of throwing", async () => {
    const h = await loadWorker();
    h.menuCreate.mockImplementation((_opts: unknown, cb?: () => void) => {
      h.setLastError({ message: "Cannot create item with duplicate id mt-translate-image" } as chrome.runtime.LastError);
      cb?.();
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);

    expect(() => h.installed[0]()).not.toThrow();
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining("duplicate id mt-translate-image"),
    );
  });

  it("stays quiet when the registration succeeds", async () => {
    const h = await loadWorker();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    h.installed[0]();
    expect(warn).not.toHaveBeenCalled();
  });

  it("re-registering on every install event stays harmless", async () => {
    const h = await loadWorker();
    // onInstalled fires for install, update and chrome_update, so this repeats.
    h.installed[0]();
    h.installed[0]();
    h.installed[0]();
    expect(h.removeAll).toHaveBeenCalledTimes(3);
    expect(h.menuCreate).toHaveBeenCalledTimes(3);
  });
});

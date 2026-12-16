// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The real page, not a fixture: the form IDs, labels and aria wiring the
// provider handler depends on only exist in one place.
const OPTIONS_HTML = readFileSync(
  join(import.meta.dirname, "..", "src", "options.html"),
  "utf8",
);

type Store = Record<string, unknown>;
type Mock = ReturnType<typeof vi.fn>;

interface Gate {
  promise: Promise<void>;
  open: () => void;
}

function gate(): Gate {
  let open!: () => void;
  const promise = new Promise<void>((resolve) => {
    open = resolve;
  });
  return { promise, open };
}

interface Stub {
  sync: Store;
  local: Store;
  localGet: Mock;
  localSet: Mock;
  openLocalGet: () => void;
  openLocalSet: () => void;
}

interface StubOptions {
  holdLocalGet?: boolean;
  holdLocalSet?: boolean;
  failLocalGet?: boolean;
  failLocalSet?: boolean;
}

function makeChrome(opts: StubOptions = {}): Stub {
  const sync: Store = {};
  const local: Store = {};
  const getGate = gate();
  const setGate = gate();

  const read = (data: Store) =>
    vi.fn(async (keys: string[]) => {
      if (opts.holdLocalGet) await getGate.promise;
      if (opts.failLocalGet) throw new Error("storage unavailable");
      const out: Store = {};
      for (const k of keys) if (k in data) out[k] = data[k];
      return out;
    });

  const localGet = read(local);
  const localSet = vi.fn(async (d: Store) => {
    if (opts.holdLocalSet) await setGate.promise;
    if (opts.failLocalSet) throw new Error("quota");
    Object.assign(local, d);
  });

  (globalThis as { chrome: unknown }).chrome = {
    storage: {
      sync: {
        get: read(sync),
        set: vi.fn(async (d: Store) => Object.assign(sync, d)),
      },
      local: { get: localGet, set: localSet },
    },
  };

  return {
    sync,
    local,
    localGet,
    localSet,
    openLocalGet: getGate.open,
    openLocalSet: setGate.open,
  };
}

/**
 * Replace the jsdom document with the shipped page before the module binds.
 *
 * Parsing into a detached document and adopting its root avoids re-serializing
 * the page through innerHTML, and each test starts from the untouched file.
 */
function loadPage(): void {
  const parsed = new DOMParser().parseFromString(OPTIONS_HTML, "text/html");
  document.documentElement.replaceWith(
    document.importNode(parsed.documentElement, true),
  );
}

async function boot(): Promise<void> {
  vi.resetModules();
  await import("../src/options");
}

const flush = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

function el<T extends HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}

function type(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function submit(form: HTMLFormElement): void {
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
}

let stub: Stub;

beforeEach(() => {
  stub = makeChrome();
});

afterEach(() => {
  vi.resetModules();
  window.history.replaceState(null, "", window.location.pathname);
});

describe("reader modes form", () => {
  it("normalises a pasted full URL before storing the reader", async () => {
    loadPage();
    await boot();
    await flush();

    type(
      el<HTMLInputElement>("newHost"),
      "https://www.mangadna.com/manga/solo-leveling",
    );
    const mode = el<HTMLSelectElement>("newMode");
    mode.value = "vertical-scroll";
    el<HTMLButtonElement>("addMode").click();
    await vi.waitFor(() =>
      expect(stub.sync.readerModes).toEqual({
        "mangadna.com": "vertical-scroll",
      }),
    );
    expect(el<HTMLUListElement>("modes").querySelector(".host")?.textContent).toBe(
      "mangadna.com",
    );
  });
});

describe("provider form", () => {
  it("saves and reloads a valid provider", async () => {
    loadPage();
    await boot();
    await flush();

    const baseUrl = el<HTMLInputElement>("providerBaseUrl");
    const apiKey = el<HTMLInputElement>("providerApiKey");
    const model = el<HTMLInputElement>("providerModel");
    const vision = el<HTMLInputElement>("providerVision");

    // Vision defaults on, per the pre-provider behavior.
    expect(vision.checked).toBe(true);

    type(baseUrl, "http://127.0.0.1:8080/v1");
    type(apiKey, "sk-local");
    type(model, "qwen2.5-vl-7b");
    vision.checked = false;
    vision.dispatchEvent(new Event("input", { bubbles: true }));

    submit(el<HTMLFormElement>("providerForm"));
    await flush();
    await flush();

    expect(stub.local.provider).toEqual({
      kind: "openai",
      baseUrl: "http://127.0.0.1:8080/v1",
      apiKey: "sk-local",
      model: "qwen2.5-vl-7b",
      vision: false,
    });

    // The provider record and its key stay machine-local.
    for (const [data] of vi.mocked(chrome.storage.sync.set).mock.calls) {
      expect(data).not.toHaveProperty("provider");
      expect(data).not.toHaveProperty("apiKey");
    }
    expect(JSON.stringify(stub.sync)).not.toContain("sk-local");

    // Reload: a second page instance must show what storage kept.
    loadPage();
    await boot();
    await flush();

    expect(el<HTMLInputElement>("providerBaseUrl").value).toBe(
      "http://127.0.0.1:8080/v1",
    );
    expect(el<HTMLInputElement>("providerApiKey").value).toBe("sk-local");
    expect(el<HTMLInputElement>("providerModel").value).toBe("qwen2.5-vl-7b");
    expect(el<HTMLInputElement>("providerVision").checked).toBe(false);
  });

  it("shows field-linked errors and focuses the summary", async () => {
    loadPage();
    await boot();
    await flush();

    const baseUrl = el<HTMLInputElement>("providerBaseUrl");
    const model = el<HTMLInputElement>("providerModel");

    type(baseUrl, "ftp://bad");
    type(model, "   ");
    submit(el<HTMLFormElement>("providerForm"));
    await flush();

    const urlError = el<HTMLParagraphElement>("providerBaseUrlError");
    const modelError = el<HTMLParagraphElement>("providerModelError");
    expect(urlError.hidden).toBe(false);
    expect(urlError.textContent).not.toBe("");
    expect(modelError.hidden).toBe(false);
    expect(modelError.textContent).not.toBe("");

    expect(baseUrl.getAttribute("aria-describedby")).toContain(
      "providerBaseUrlError",
    );
    expect(model.getAttribute("aria-describedby")).toContain(
      "providerModelError",
    );
    expect(baseUrl.getAttribute("aria-invalid")).toBe("true");
    expect(model.getAttribute("aria-invalid")).toBe("true");

    expect(document.activeElement).toBe(el("providerErrorSummary"));
    expect(stub.localSet).not.toHaveBeenCalled();
  });

  it("forms preserve each other's latest saved values", async () => {
    stub.sync.readerModes = { "mangadex.org": "paged" };
    loadPage();
    await boot();
    await flush();

    type(el<HTMLInputElement>("providerBaseUrl"), "http://127.0.0.1:1111/v1");
    type(el<HTMLInputElement>("providerApiKey"), "k");
    type(el<HTMLInputElement>("providerModel"), "model-a");
    submit(el<HTMLFormElement>("providerForm"));
    await flush();
    await flush();
    expect(stub.local.provider).toMatchObject({
      baseUrl: "http://127.0.0.1:1111/v1",
    });

    // Reader modes and the general form must not roll the provider back.
    const modeSelect = el<HTMLUListElement>("modes").querySelector("select")!;
    modeSelect.value = "horizontal-slide";
    modeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
    await flush();

    type(el<HTMLInputElement>("consentThreshold"), "25");
    submit(el<HTMLFormElement>("preferencesForm"));
    await flush();
    await flush();

    expect(stub.sync.consentThreshold).toBe(25);
    expect(stub.sync.readerModes).toEqual({ "mangadex.org": "horizontal-slide" });
    expect(stub.local.provider).toMatchObject({
      baseUrl: "http://127.0.0.1:1111/v1",
    });

    // Saving the provider again must keep the other form's newer values.
    type(el<HTMLInputElement>("providerBaseUrl"), "http://127.0.0.1:2222/v1");
    submit(el<HTMLFormElement>("providerForm"));
    await flush();
    await flush();

    expect(stub.local.provider).toMatchObject({
      baseUrl: "http://127.0.0.1:2222/v1",
    });
    expect(stub.sync.consentThreshold).toBe(25);
    expect(stub.sync.readerModes).toEqual({ "mangadex.org": "horizontal-slide" });
  });

  it("a save held in storage keeps the write queued behind it", async () => {
    stub = makeChrome({ holdLocalSet: true });
    stub.sync.readerModes = { "mangadex.org": "paged" };
    loadPage();
    await boot();
    await flush();

    type(el<HTMLInputElement>("providerBaseUrl"), "http://127.0.0.1:3333/v1");
    type(el<HTMLInputElement>("providerModel"), "m");
    submit(el<HTMLFormElement>("providerForm"));
    await vi.waitFor(() => expect(stub.localSet).toHaveBeenCalledTimes(1));

    // The mode write is queued behind the provider write still in flight.
    const modeSelect = el<HTMLUListElement>("modes").querySelector("select")!;
    modeSelect.value = "horizontal-slide";
    modeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();

    stub.openLocalSet();
    await flush();
    await flush();
    await flush();

    // The later mode write merged over the provider write, not the old base.
    expect(stub.local.provider).toMatchObject({
      baseUrl: "http://127.0.0.1:3333/v1",
    });
    expect(stub.sync.readerModes).toEqual({ "mangadex.org": "horizontal-slide" });
  });

  it("does not overwrite a field edited before the deferred load resolves", async () => {
    stub = makeChrome({ holdLocalGet: true });
    stub.local.provider = {
      baseUrl: "http://127.0.0.1:9999/v1",
      apiKey: "",
      model: "stored-model",
      vision: true,
    };
    loadPage();
    await boot();

    const model = el<HTMLInputElement>("providerModel");
    type(model, "typed-first");

    stub.openLocalGet();
    await flush();
    await flush();

    expect(model.value).toBe("typed-first");
    // Untouched fields still come from storage.
    expect(el<HTMLInputElement>("providerBaseUrl").value).toBe(
      "http://127.0.0.1:9999/v1",
    );
  });

  it("disables the button while saving, then reports success", async () => {
    stub = makeChrome({ holdLocalSet: true });
    stub.local.provider = {
      baseUrl: "http://127.0.0.1:8080/v1",
      apiKey: "",
      model: "m",
      vision: true,
    };
    loadPage();
    await boot();
    await flush();

    const save = el<HTMLButtonElement>("providerSave");
    submit(el<HTMLFormElement>("providerForm"));

    await vi.waitFor(() => expect(stub.localSet).toHaveBeenCalled());
    expect(save.disabled).toBe(true);
    expect(save.textContent).toMatch(/Đang lưu/);

    stub.openLocalSet();
    await flush();
    await flush();

    expect(save.disabled).toBe(false);
    expect(save.textContent).toBe("Lưu nhà cung cấp");
    expect(el("status").textContent).toMatch(/Đã lưu/);
    expect(el("status").className).toBe("ok");
  });

  it("restores the button and reports failure when saving fails", async () => {
    stub = makeChrome({ failLocalSet: true });
    loadPage();
    await boot();
    await flush();

    const save = el<HTMLButtonElement>("providerSave");
    type(el<HTMLInputElement>("providerBaseUrl"), "http://127.0.0.1:8080/v1");
    type(el<HTMLInputElement>("providerModel"), "m");
    submit(el<HTMLFormElement>("providerForm"));
    await flush();
    await flush();

    expect(save.disabled).toBe(false);
    expect(el("status").textContent).toMatch(/Lưu thất bại/);
    expect(el("status").className).toBe("err");
  });

  it("validates on blur without saving", async () => {
    loadPage();
    await boot();
    await flush();

    const baseUrl = el<HTMLInputElement>("providerBaseUrl");
    const model = el<HTMLInputElement>("providerModel");
    const blur = (input: HTMLInputElement) =>
      input.dispatchEvent(new Event("blur"));

    type(baseUrl, "ftp://bad");
    blur(baseUrl);
    await flush();

    const urlError = el<HTMLParagraphElement>("providerBaseUrlError");
    expect(urlError.hidden).toBe(false);
    expect(urlError.textContent).not.toBe("");
    expect(baseUrl.getAttribute("aria-invalid")).toBe("true");

    type(model, "   ");
    blur(model);
    await flush();

    const modelError = el<HTMLParagraphElement>("providerModelError");
    expect(modelError.hidden).toBe(false);
    expect(modelError.textContent).not.toBe("");
    expect(model.getAttribute("aria-invalid")).toBe("true");
    expect(stub.localSet).not.toHaveBeenCalled();

    // A corrected field clears its own error on blur.
    type(model, "m");
    blur(model);
    await flush();
    expect(modelError.hidden).toBe(true);
    expect(model.hasAttribute("aria-invalid")).toBe(false);
  });

  it("does not move the button when focus transfers to submit", async () => {
    loadPage();
    await boot();
    await flush();

    const baseUrl = el<HTMLInputElement>("providerBaseUrl");
    const model = el<HTMLInputElement>("providerModel");
    const save = el<HTMLButtonElement>("providerSave");
    const urlError = el<HTMLParagraphElement>("providerBaseUrlError");
    const modelError = el<HTMLParagraphElement>("providerModelError");
    const summary = el<HTMLDivElement>("providerErrorSummary");

    type(baseUrl, "ftp://invalid");
    type(model, " ");

    // Chromium focuses the pressed button during mousedown, so this blur fires
    // before mouseup. Anything that changes the form here moves the button and
    // the click misses; the submit handler must be the one that validates.
    const transfer = () => new FocusEvent("blur", { relatedTarget: save });
    baseUrl.dispatchEvent(transfer());
    model.dispatchEvent(transfer());
    await flush();

    expect(urlError.hidden).toBe(true);
    expect(modelError.hidden).toBe(true);
    expect(summary.hidden).toBe(true);
    expect(save.disabled).toBe(false);

    submit(el<HTMLFormElement>("providerForm"));
    expect(urlError.hidden).toBe(false);
    expect(modelError.hidden).toBe(false);
    expect(summary.hidden).toBe(false);
    expect(stub.localSet).not.toHaveBeenCalled();
  });

  it("does not overwrite a checkbox toggled before the deferred load resolves", async () => {
    stub = makeChrome({ holdLocalGet: true });
    stub.local.provider = {
      baseUrl: "http://127.0.0.1:9999/v1",
      apiKey: "",
      model: "stored-model",
      vision: true,
    };
    loadPage();
    await boot();

    const vision = el<HTMLInputElement>("providerVision");
    expect(vision.checked).toBe(true);
    vision.checked = false;
    vision.dispatchEvent(new Event("change", { bubbles: true }));

    stub.openLocalGet();
    await flush();
    await flush();

    expect(vision.checked).toBe(false);
  });

  it("disables immediately and ignores a duplicate submit before load resolves", async () => {
    stub = makeChrome({ holdLocalGet: true });
    stub.local.provider = {
      baseUrl: "",
      apiKey: "",
      model: "",
      vision: true,
    };
    loadPage();
    await boot();

    type(el<HTMLInputElement>("providerBaseUrl"), "http://127.0.0.1:8080/v1");
    type(el<HTMLInputElement>("providerModel"), "m");

    const form = el<HTMLFormElement>("providerForm");
    const save = el<HTMLButtonElement>("providerSave");
    submit(form);

    // Synchronous, before the deferred get or any microtask can run.
    expect(save.disabled).toBe(true);
    expect(save.textContent).toMatch(/Đang lưu/);

    submit(form);

    stub.openLocalGet();
    await flush();
    await flush();

    expect(stub.localSet).toHaveBeenCalledTimes(1);
    expect(save.disabled).toBe(false);
  });

  it("restores the button with failure feedback when the load rejects", async () => {
    stub = makeChrome({ failLocalGet: true });
    loadPage();
    await boot();
    await flush();

    const save = el<HTMLButtonElement>("providerSave");
    type(el<HTMLInputElement>("providerBaseUrl"), "http://127.0.0.1:8080/v1");
    type(el<HTMLInputElement>("providerModel"), "m");
    submit(el<HTMLFormElement>("providerForm"));
    await flush();
    await flush();

    expect(save.disabled).toBe(false);
    expect(save.textContent).toBe("Lưu nhà cung cấp");
    expect(el("status").textContent).toMatch(/Lưu thất bại/);
    expect(el("status").className).toBe("err");
    expect(stub.localSet).not.toHaveBeenCalled();
  });
});

function sectionButton(section: string): HTMLButtonElement {
  const button = document.querySelector<HTMLButtonElement>(
    `.moon-nav[data-section="${section}"]`,
  );
  expect(button).not.toBeNull();
  return button!;
}

describe("options navigation", () => {
  it("switches sections without saving or losing a provider draft", async () => {
    loadPage();
    await boot();
    await flush();

    const baseUrl = el<HTMLInputElement>("providerBaseUrl");
    const apiKey = el<HTMLInputElement>("providerApiKey");
    type(baseUrl, "http://127.0.0.1:4444/v1");
    type(apiKey, "draft-key");

    el<HTMLButtonElement>("toggleApiKey").click();
    expect(apiKey.type).toBe("text");

    sectionButton("preferences").click();

    expect(el("connections").hidden).toBe(true);
    expect(el("preferences").hidden).toBe(false);
    expect(sectionButton("preferences").getAttribute("aria-pressed")).toBe(
      "true",
    );
    expect(baseUrl.value).toBe("http://127.0.0.1:4444/v1");
    expect(apiKey.value).toBe("draft-key");
    // Navigation never leaves a revealed credential on screen.
    expect(apiKey.type).toBe("password");
    expect(el("toggleApiKey").getAttribute("aria-pressed")).toBe("false");
    expect(stub.localSet).not.toHaveBeenCalled();

    sectionButton("connections").click();
    expect(el("connections").hidden).toBe(false);
    expect(baseUrl.value).toBe("http://127.0.0.1:4444/v1");
  });

  it("opens the section named by the URL hash", async () => {
    window.location.hash = "#readers";
    loadPage();
    await boot();
    await flush();

    expect(el("readers").hidden).toBe(false);
    expect(el("connections").hidden).toBe(true);
    expect(sectionButton("readers").getAttribute("aria-pressed")).toBe("true");
  });

  it("falls back to connections for an unknown hash", async () => {
    window.location.hash = "#not-a-section";
    loadPage();
    await boot();
    await flush();

    expect(el("connections").hidden).toBe(false);
    expect(el("preferences").hidden).toBe(true);
    expect(el("readers").hidden).toBe(true);
  });

  it("hides Google-only fields without dropping the draft", async () => {
    loadPage();
    await boot();
    await flush();

    const kind = el<HTMLSelectElement>("providerKind");
    const baseUrl = el<HTMLInputElement>("providerBaseUrl");
    const apiKey = el<HTMLInputElement>("providerApiKey");
    const model = el<HTMLInputElement>("providerModel");
    type(baseUrl, "http://127.0.0.1:5555/v1");
    type(apiKey, "google-draft-key");
    type(model, "draft-model");

    kind.value = "google";
    kind.dispatchEvent(new Event("change", { bubbles: true }));

    expect(el("providerBaseUrlRow").hidden).toBe(true);
    expect(el("providerModelRow").hidden).toBe(true);
    expect(el("providerApiKeyRow").hidden).toBe(true);
    expect(el("providerVisionRow").hidden).toBe(true);
    expect(el("providerGoogleNote").hidden).toBe(false);

    kind.value = "openai";
    kind.dispatchEvent(new Event("change", { bubbles: true }));

    expect(el("providerBaseUrlRow").hidden).toBe(false);
    expect(el("providerApiKeyRow").hidden).toBe(false);
    expect(baseUrl.value).toBe("http://127.0.0.1:5555/v1");
    expect(apiKey.value).toBe("google-draft-key");
    expect(model.value).toBe("draft-model");
  });

  it("keeps a saved URL and saved preferences independent", async () => {
    loadPage();
    await boot();
    await flush();

    type(el<HTMLInputElement>("serverUrl"), "http://127.0.0.1:7777");
    submit(el<HTMLFormElement>("form"));
    await flush();
    await flush();

    type(el<HTMLInputElement>("consentThreshold"), "25");
    submit(el<HTMLFormElement>("preferencesForm"));
    await flush();
    await flush();

    expect(stub.sync.serverUrl).toBe("http://127.0.0.1:7777");
    expect(stub.sync.consentThreshold).toBe(25);

    type(el<HTMLInputElement>("serverUrl"), "http://127.0.0.1:8888");
    submit(el<HTMLFormElement>("form"));
    await flush();
    await flush();

    expect(stub.sync.serverUrl).toBe("http://127.0.0.1:8888");
    expect(stub.sync.consentThreshold).toBe(25);
  });
});

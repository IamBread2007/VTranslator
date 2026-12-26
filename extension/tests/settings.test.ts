import { beforeEach, describe, expect, it, vi } from "vitest";
import { loadSettings, saveSettings, DEFAULTS } from "../src/settings";

type Store = Record<string, unknown>;

type Area = { data: Store; getKeys: string[][]; set: (d: Store) => void };

function makeArea(): Area {
  // set() closes over `area`, which is safe: the mock body only runs when a caller invokes it.
  const area: Area = {
    data: {},
    getKeys: [],
    set: vi.fn((d: Store) => Object.assign(area.data, d)),
  };
  return area;
}

function makeChrome() {
  const sync = makeArea();
  const local = makeArea();
  const get = (area: Area) =>
    vi.fn((keys: string[]) => {
      area.getKeys.push(keys);
      const out: Store = {};
      for (const k of keys) if (k in area.data) out[k] = area.data[k];
      return Promise.resolve(out);
    });
  (globalThis as { chrome: typeof chrome }).chrome = {
    storage: {
      sync: { set: sync.set, get: get(sync) },
      local: { set: local.set, get: get(local) },
    },
  } as unknown as typeof chrome;
  return { sync, local };
}

let areas: ReturnType<typeof makeChrome>;

describe("settings storage split", () => {
  beforeEach(() => {
    areas = makeChrome();
  });

  it("loadSettings merges sync + local", async () => {
    await saveSettings({ ...DEFAULTS, serverUrl: "http://127.0.0.1:8765" });
    const s = await loadSettings();
    expect(s.serverUrl).toBe("http://127.0.0.1:8765");
    expect(s.sourceLang).toBe("auto");
  });

  it("missing values fall back to defaults", async () => {
    const s = await loadSettings();
    expect(s).toEqual(DEFAULTS);
  });

  it("keeps an explicitly selected Brazilian Portuguese source language", async () => {
    // pt is reachable only by explicit selection (the server's script fast-path
    // cannot resolve it), so the storage layer must not narrow it back to auto.
    await chrome.storage.sync.set({ sourceLang: "pt" });
    expect((await loadSettings()).sourceLang).toBe("pt");
  });

  it("keeps an explicitly selected French source language", async () => {
    // Like pt, fr is manual-only: every Latin page auto-resolves to "en", so a
    // profile that picks fr must keep it rather than be narrowed to auto.
    await chrome.storage.sync.set({ sourceLang: "fr" });
    expect((await loadSettings()).sourceLang).toBe("fr");
  });

  // Auto-translate was removed: no code path may read or write the old
  // autoSites key, so a profile that still syncs it cannot resurrect it.
  it("never touches autoSites in either storage area", async () => {
    await saveSettings({ ...DEFAULTS, consentThreshold: 4 });
    await loadSettings();

    const readKeys = [...areas.sync.getKeys, ...areas.local.getKeys].flat();
    expect(readKeys).not.toContain("autoSites");
    const syncWritten = vi
      .mocked(chrome.storage.sync.set)
      .mock.calls.flatMap(([data]) => Object.keys(data as Store));
    expect(syncWritten).not.toContain("autoSites");
  });

  it("ignores a stale autoSites value left by an older version", async () => {
    await chrome.storage.sync.set({ autoSites: ["example.org"] });
    const s = await loadSettings();
    expect(s).not.toHaveProperty("autoSites");
    expect(s).toEqual(DEFAULTS);
  });
});

describe("readerModes storage", () => {
  beforeEach(() => {
    areas = makeChrome();
  });

  it("round-trips a per-site reader mode through sync", async () => {
    await saveSettings({ ...DEFAULTS, readerModes: { "mangadex.org": "paged" } });
    expect((await loadSettings()).readerModes).toEqual({ "mangadex.org": "paged" });
  });

  it("drops `auto` entries so unconfigured sites stay out of the record", async () => {
    // `auto` is the default for every host; persisting it would grow the synced
    // record without changing any behaviour.
    await chrome.storage.sync.set({ readerModes: { "example.org": "auto" } });
    expect((await loadSettings()).readerModes).toEqual({});
  });

  it("discards unrecognised modes rather than widening discovery by accident", async () => {
    await chrome.storage.sync.set({ readerModes: { "example.org": "sideways" } });
    expect((await loadSettings()).readerModes).toEqual({});
  });

  it("normalises a www host so the entry still matches the reader", async () => {
    await chrome.storage.sync.set({ readerModes: { "www.mangadex.org": "paged" } });
    expect((await loadSettings()).readerModes).toEqual({ "mangadex.org": "paged" });
  });

  it("normalises a pasted full URL so the entry still matches the reader", async () => {
    await chrome.storage.sync.set({
      readerModes: { "https://mangadna.com": "vertical-scroll" },
    });
    expect((await loadSettings()).readerModes).toEqual({
      "mangadna.com": "vertical-scroll",
    });
  });

  it("survives a readerModes value that is not an object", async () => {
    await chrome.storage.sync.set({ readerModes: "paged" });
    expect((await loadSettings()).readerModes).toEqual({});
  });
});

describe("batch limit storage", () => {
  beforeEach(() => {
    areas = makeChrome();
  });

  it("defaults both thresholds when unset", async () => {
    const s = await loadSettings();
    expect(s.consentThreshold).toBe(10);
    expect(s.maxPages).toBe(60);
  });

  it("keeps explicitly configured values", async () => {
    await chrome.storage.sync.set({ consentThreshold: 3, maxPages: 5 });
    const s = await loadSettings();
    expect(s.consentThreshold).toBe(3);
    expect(s.maxPages).toBe(5);
  });

  it("falls back when a stored threshold is not a positive number", async () => {
    await chrome.storage.sync.set({ consentThreshold: "many", maxPages: 0 });
    const s = await loadSettings();
    expect(s.consentThreshold).toBe(10);
    expect(s.maxPages).toBe(60);
  });

  it("falls back on a negative cap rather than making the batch unusable", async () => {
    await chrome.storage.sync.set({ maxPages: -5 });
    expect((await loadSettings()).maxPages).toBe(60);
  });

  it("truncates a fractional threshold instead of storing a float", async () => {
    await chrome.storage.sync.set({ consentThreshold: 3.9, maxPages: 60.7 });
    const s = await loadSettings();
    expect(s.consentThreshold).toBe(3);
    expect(s.maxPages).toBe(60);
  });

  it("round-trips through saveSettings", async () => {
    await saveSettings({ ...DEFAULTS, consentThreshold: 2, maxPages: 12 });
    const s = await loadSettings();
    expect(s.consentThreshold).toBe(2);
    expect(s.maxPages).toBe(12);
  });

  it("keeps the limits in sync storage, never alongside the provider", async () => {
    const provider = { ...DEFAULTS.provider, apiKey: "s3cret" };
    await saveSettings({ ...DEFAULTS, provider, consentThreshold: 4 });
    expect(chrome.storage.sync.set).toHaveBeenCalledWith(
      expect.objectContaining({ consentThreshold: 4 }),
    );
    expect(vi.mocked(chrome.storage.sync.set).mock.calls).not.toContainEqual([
      expect.objectContaining({ provider }),
    ]);
  });
});

describe("translation provider storage", () => {
  beforeEach(() => {
    areas = makeChrome();
  });

  it("test_provider_defaults_and_narrows_stored_values", async () => {
    expect((await loadSettings()).provider).toEqual(DEFAULTS.provider);

    await chrome.storage.local.set({
      provider: {
        baseUrl: "http://127.0.0.1:8080/v1",
        apiKey: "local-secret",
        model: "local-model",
        vision: false,
      },
    });
    expect((await loadSettings()).provider).toEqual({
      kind: "openai",
      baseUrl: "http://127.0.0.1:8080/v1",
      apiKey: "local-secret",
      model: "local-model",
      vision: false,
    });

    // Each malformed field falls back on its own: a bad URL must not discard a
    // usable model, and a non-boolean vision flag must not become truthy.
    await chrome.storage.local.set({
      provider: { baseUrl: 42, apiKey: null, model: "kept-model", vision: "no" },
    });
    expect((await loadSettings()).provider).toEqual({
      kind: "openai",
      baseUrl: "",
      apiKey: "",
      model: "kept-model",
      vision: true,
    });

    await chrome.storage.local.set({ provider: "not-an-object" });
    expect((await loadSettings()).provider).toEqual(DEFAULTS.provider);
  });

  it("test_provider_is_local_only", async () => {
    const provider = {
      kind: "openai" as const,
      baseUrl: "http://127.0.0.1:8080/v1",
      apiKey: "local-secret",
      model: "local-model",
      vision: false,
    };
    const fallbackProviders = [
      {
        kind: "google" as const,
        baseUrl: "",
        apiKey: "fallback-secret",
        model: "",
        vision: true,
      },
    ];

    await saveSettings({
      ...DEFAULTS,
      provider,
      fallbackProviders,
      providerStrategy: "round_robin",
    });

    expect(areas.sync.data).not.toHaveProperty("provider");
    expect(areas.sync.data).not.toHaveProperty("fallbackProviders");
    expect(areas.sync.data).not.toHaveProperty("providerStrategy");
    expect(areas.local.data.provider).toEqual({
      kind: "openai",
      baseUrl: "http://127.0.0.1:8080/v1",
      apiKey: "local-secret",
      model: "local-model",
      vision: false,
    });
    expect(areas.local.data.fallbackProviders).toEqual(fallbackProviders);
    expect(areas.local.data.providerStrategy).toBe("round_robin");
    expect(Object.keys(areas.local.data).sort()).toEqual([
      "fallbackProviders",
      "provider",
      "providerStrategy",
    ]);
  });
});

describe("fallback provider storage", () => {
  beforeEach(() => {
    areas = makeChrome();
  });

  const profile = {
    kind: "openai" as const,
    baseUrl: "http://127.0.0.1:9000/v1",
    apiKey: "sk-fallback",
    model: "fallback-model",
    vision: false,
  };

  it("defaults to no fallbacks and failover strategy", async () => {
    const s = await loadSettings();
    expect(s.fallbackProviders).toEqual([]);
    expect(s.providerStrategy).toBe("failover");
    const localReads = areas.local.getKeys.flat();
    expect(localReads).toContain("fallbackProviders");
    expect(localReads).toContain("providerStrategy");
  });

  it("round-trips fallback profiles and strategy through local storage", async () => {
    const fallbacks = [
      profile,
      { kind: "google" as const, baseUrl: "", apiKey: "g-key", model: "", vision: true },
    ];
    await saveSettings({
      ...DEFAULTS,
      fallbackProviders: fallbacks,
      providerStrategy: "round_robin",
    });
    const s = await loadSettings();
    expect(s.fallbackProviders).toEqual(fallbacks);
    expect(s.providerStrategy).toBe("round_robin");
  });

  it("narrows malformed fallback lists and entries defensively", async () => {
    await chrome.storage.local.set({ fallbackProviders: "not-a-list" });
    expect((await loadSettings()).fallbackProviders).toEqual([]);

    await chrome.storage.local.set({
      fallbackProviders: [
        null,
        "nope",
        42,
        [profile],
        { baseUrl: "http://x/v1", apiKey: "k", model: "m" },
        { kind: "weird", baseUrl: 7, model: "kept", vision: "yes" },
      ],
    });
    expect((await loadSettings()).fallbackProviders).toEqual([
      {
        kind: "openai",
        baseUrl: "http://x/v1",
        apiKey: "k",
        model: "m",
        vision: true,
      },
      {
        kind: "openai",
        baseUrl: "",
        apiKey: "",
        model: "kept",
        vision: true,
      },
    ]);
  });

  it("caps stored fallback providers at 8 entries", async () => {
    const many = Array.from({ length: 12 }, (_, i) => ({
      ...profile,
      model: `model-${i}`,
    }));
    await chrome.storage.local.set({ fallbackProviders: many });
    const s = await loadSettings();
    expect(s.fallbackProviders).toHaveLength(8);
    expect(s.fallbackProviders.map((p) => p.model)).toEqual(
      Array.from({ length: 8 }, (_, i) => `model-${i}`),
    );

    await saveSettings({ ...DEFAULTS, fallbackProviders: many });
    expect(areas.local.data.fallbackProviders).toHaveLength(8);
  });

  it("narrows an unknown strategy back to failover", async () => {
    await chrome.storage.local.set({ providerStrategy: "random" });
    expect((await loadSettings()).providerStrategy).toBe("failover");
    await chrome.storage.local.set({ providerStrategy: 123 });
    expect((await loadSettings()).providerStrategy).toBe("failover");
    await chrome.storage.local.set({ providerStrategy: "round_robin" });
    expect((await loadSettings()).providerStrategy).toBe("round_robin");
  });
});

describe("provider kind storage", () => {
  beforeEach(() => {
    areas = makeChrome();
  });

  it("narrows a stored provider record without kind to openai", async () => {
    // Records written before the provider select existed have no kind and are
    // all OpenAI-compatible, so the missing field must not break the profile.
    await chrome.storage.local.set({
      provider: {
        baseUrl: "http://127.0.0.1:8080/v1",
        apiKey: "k",
        model: "m",
        vision: false,
      },
    });

    const { provider } = await loadSettings();

    expect(provider.kind).toBe("openai");
    expect(provider.baseUrl).toBe("http://127.0.0.1:8080/v1");
    expect(provider.model).toBe("m");
    expect(provider.vision).toBe(false);
  });

  it("narrows an unrecognised kind to openai", async () => {
    await chrome.storage.local.set({
      provider: { kind: "deepl", baseUrl: "", apiKey: "", model: "", vision: true },
    });

    expect((await loadSettings()).provider.kind).toBe("openai");
  });

  it("keeps google as the stored kind", async () => {
    await chrome.storage.local.set({
      provider: { kind: "google", baseUrl: "", apiKey: "", model: "", vision: true },
    });

    expect((await loadSettings()).provider.kind).toBe("google");
  });
});

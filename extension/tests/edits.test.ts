// Default node environment: edits.ts touches no DOM. chrome.storage is a fake
// over one in-memory record.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { editPageKey, mergeEdits, restoreEdits, saveEdit, type BlockEdit } from "../src/edits";
import type { Block, Box } from "../src/types";

type Items = Record<string, unknown>;

/** Chrome's own quota measure: each key's length plus the UTF-8 JSON of its value. */
function itemBytes(key: string, value: unknown): number {
  return key.length + new TextEncoder().encode(JSON.stringify(value)).length;
}

let data: Items;

// Values are cloned in and out, as real storage serializes them: a save that
// only mutated a record it had read would otherwise pass without calling set().
function makeLocal() {
  return {
    get: vi.fn(async (keys: string | null) => {
      if (keys === null) return structuredClone(data);
      return Object.hasOwn(data, keys) ? { [keys]: structuredClone(data[keys]) } : {};
    }),
    set: vi.fn(async (items: Items) => {
      Object.assign(data, structuredClone(items));
    }),
    remove: vi.fn(async (keys: string | string[]) => {
      for (const k of typeof keys === "string" ? [keys] : keys) delete data[k];
    }),
    getBytesInUse: vi.fn(async () =>
      Object.entries(data).reduce((sum, [k, v]) => sum + itemBytes(k, v), 0),
    ),
  };
}

let local: ReturnType<typeof makeLocal>;
let syncSet: ReturnType<typeof vi.fn>;

beforeEach(() => {
  data = {};
  local = makeLocal();
  syncSet = vi.fn();
  (globalThis as unknown as { chrome: unknown }).chrome = {
    storage: { local, sync: { set: syncSet } },
  };
});

afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as { chrome?: unknown }).chrome;
});

function block(b: Pick<Block, "id" | "box" | "source" | "translation">): Block {
  return {
    ...b,
    render_box: b.box,
    kind: "text_bubble",
    style: { color: "#000000", stroke_color: "#ffffff", stroke_width: 0, font_px: 24, font: "dialogue" },
  };
}

const A = block({ id: 1, box: { x: 40, y: 40, w: 300, h: 120 }, source: "テキスト", translation: "Chữ" });
const B = block({ id: 2, box: { x: 400, y: 600, w: 200, h: 90 }, source: "こんにちは", translation: "Xin chào" });
const eA: BlockEdit = { box: A.box, source: "テキスト", text: "Chữ đã sửa" };
const eB: BlockEdit = { box: B.box, source: "こんにちは", text: "Chào" };

const P1 = "https://cdn.example/p1.jpg";
// Spelled out rather than imported: the stored key format must not change by accident.
const keyOf = (pageKey: string): string => `mtEdit:${pageKey}`;
const recordOf = (pageKey: string) => data[keyOf(pageKey)] as { v: number; at: number; edits: BlockEdit[] };

describe("editPageKey", () => {
  it("falls back to an http(s) page URL", () => {
    expect(editPageKey(undefined, P1)).toBe(P1);
  });

  it("prefers the store's stable key over a document-scoped blob URL", () => {
    expect(editPageKey("mangadex:d3aa48852429c684", "blob:https://mangadex.org/x")).toBe(
      "mangadex:d3aa48852429c684",
    );
  });

  it("keeps a blob-only page session-only", () => {
    // A blob: URL dies with the document, so a record under it could never be found again.
    expect(editPageKey(undefined, "blob:https://comic.pixiv.net/x")).toBeNull();
  });
});

describe("mergeEdits", () => {
  it("applies an edit to its block only, without mutating the input", () => {
    const out = mergeEdits([A, B], [eA]);
    expect(out[0].translation).toBe("Chữ đã sửa");
    expect(out[1]).toBe(B);
    expect(A.translation).toBe("Chữ");
  });

  it("matches on box and source, so renumbered or reordered blocks still match", () => {
    const out = mergeEdits([{ ...B, id: 1 }, { ...A, id: 2 }], [eA]);
    expect(out[1].translation).toBe("Chữ đã sửa");
    expect(out[0].translation).toBe("Xin chào");
  });

  it("ignores an edit whose OCR source drifted", () => {
    expect(mergeEdits([{ ...A, source: "テキスト!" }], [eA])[0].translation).toBe("Chữ");
  });

  it("ignores an edit whose box drifted", () => {
    const moved: Box = { ...A.box, x: 41 };
    expect(mergeEdits([{ ...A, box: moved }], [eA])[0].translation).toBe("Chữ");
  });

  it("applies matched edits and ignores unmatched ones when the block count changes", () => {
    expect(mergeEdits([B], [eA, eB])).toEqual([{ ...B, translation: "Chào" }]);
  });

  it("keeps an emptied box as a real edit", () => {
    expect(mergeEdits([A], [{ ...eA, text: "" }])[0].translation).toBe("");
  });

  it("lets the reader's text win over a changed machine translation", () => {
    expect(mergeEdits([{ ...A, translation: "Chữ mới" }], [eA])[0].translation).toBe("Chữ đã sửa");
  });
});

describe("saveEdit and restoreEdits", () => {
  it("round-trips one correction through storage.local", async () => {
    await saveEdit(P1, [A, B], eA, { now: 1000 });
    expect(data[keyOf(P1)]).toEqual({ v: 1, at: 1000, edits: [eA] });
    const restored = await restoreEdits(P1, [A, B]);
    expect(restored[0].translation).toBe("Chữ đã sửa");
  });

  it("upserts a second correction of the same block", async () => {
    await saveEdit(P1, [A, B], eA);
    await saveEdit(P1, [A, B], { ...eA, text: "Lần hai" });
    expect(recordOf(P1).edits).toHaveLength(1);
    expect(recordOf(P1).edits[0].text).toBe("Lần hai");
  });

  it("keeps corrections of two blocks on the same page", async () => {
    await saveEdit(P1, [A, B], eA);
    await saveEdit(P1, [A, B], eB);
    expect(recordOf(P1).edits.map((e) => e.text)).toEqual(["Chữ đã sửa", "Chào"]);
  });

  it("prunes saved edits that match no block of the page as rendered", async () => {
    data[keyOf(P1)] = { v: 1, at: 1, edits: [{ box: { x: 1, y: 1, w: 5, h: 5 }, source: "cũ", text: "x" }] };
    await saveEdit(P1, [A, B], eA);
    expect(recordOf(P1).edits).toEqual([eA]);
  });

  it("never touches storage for a page with no persistent key", async () => {
    await saveEdit(null, [A, B], eA);
    expect(local.set).not.toHaveBeenCalled();
    const blocks = [A];
    expect(await restoreEdits(null, blocks)).toBe(blocks);
    expect(local.get).not.toHaveBeenCalled();
  });

  it("returns the blocks unchanged when nothing was saved", async () => {
    expect(await restoreEdits("https://cdn.example/none.jpg", [A])).toEqual([A]);
  });

  it.each([
    ["a non-object value", "garbage"],
    ["an unknown schema version", { v: 2, at: 1, edits: [eA] }],
    ["malformed edit entries", { v: 1, at: 1, edits: [{ box: { x: "1" }, source: 1, text: null }] }],
  ])("treats %s as no saved edits", async (_label, value) => {
    data[keyOf(P1)] = value;
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(await restoreEdits(P1, [A, B])).toEqual([A, B]);
    // A bad record is not a storage failure: it is skipped quietly.
    expect(warn).not.toHaveBeenCalled();
  });

  it("applies the valid entries of a partly malformed record", async () => {
    data[keyOf(P1)] = { v: 1, at: 1, edits: [eA, { box: null }] };
    const out = await restoreEdits(P1, [A, B]);
    expect(out[0].translation).toBe("Chữ đã sửa");
    expect(out[1]).toEqual(B);
  });

  it("falls back to the machine blocks when storage cannot be read", async () => {
    local.get.mockRejectedValueOnce(new Error("Extension context invalidated."));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const blocks = [A, B];
    expect(await restoreEdits(P1, blocks)).toBe(blocks);
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("keeps edits in local storage only, never sync", async () => {
    await saveEdit(P1, [A, B], eA);
    expect(local.set).toHaveBeenCalled();
    expect(syncSet).not.toHaveBeenCalled();
  });
});

describe("edit record eviction", () => {
  const page = (n: number): string => `https://cdn.example/p${n}.jpg`;
  // Single-digit `at` values keep every record the same size.
  const rec = itemBytes(keyOf(page(1)), { v: 1, at: 1, edits: [eA] });
  const tok = itemBytes("token", "s3cret");
  const budget = 2 * rec + tok + 10;

  it("drops the oldest edit records past the budget and never another key", async () => {
    data = { token: "s3cret" };
    for (const n of [1, 2, 3]) await saveEdit(page(n), [A, B], eA, { now: n, budget });
    expect(Object.keys(data).sort()).toEqual([keyOf(page(2)), keyOf(page(3)), "token"]);
  });

  it("orders eviction by the last write, so a re-saved page survives", async () => {
    data = { token: "s3cret" };
    await saveEdit(page(1), [A, B], eA, { now: 1, budget });
    await saveEdit(page(2), [A, B], eA, { now: 2, budget });
    await saveEdit(page(1), [A, B], eA, { now: 3, budget });
    await saveEdit(page(3), [A, B], eA, { now: 4, budget });
    expect(Object.keys(data).sort()).toEqual([keyOf(page(1)), keyOf(page(3)), "token"]);
  });

  it("removes nothing and skips the full scan while under budget", async () => {
    await saveEdit(page(1), [A, B], eA);
    await saveEdit(page(2), [A, B], eA);
    expect(local.remove).not.toHaveBeenCalled();
    expect(local.get).not.toHaveBeenCalledWith(null);
  });

  it("keeps the edit record when other keys put storage over budget", async () => {
    // The area is over budget, but only because of the token: the edit records
    // alone fit, so there is nothing an eviction could fix.
    data = { token: "x".repeat(4096) };
    await saveEdit(page(1), [A, B], eA, { now: 1, budget: rec + 10 });
    // The area really was over budget: the full scan ran.
    expect(local.get).toHaveBeenCalledWith(null);
    expect(local.remove).not.toHaveBeenCalled();
    expect(recordOf(page(1))).toEqual({ v: 1, at: 1, edits: [eA] });
  });

  it("still resolves and keeps the record when the eviction check fails", async () => {
    // The record is already written; failing the save here would report a
    // stored correction as lost.
    local.getBytesInUse.mockRejectedValueOnce(new Error("Extension context invalidated."));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    await expect(saveEdit(page(1), [A, B], eA, { now: 1 })).resolves.toBeUndefined();
    expect(recordOf(page(1))).toEqual({ v: 1, at: 1, edits: [eA] });
    expect(warn).toHaveBeenCalledTimes(1);
  });
});

describe("oversized edits", () => {
  it("refuses an edit too long to save and keeps the page's existing record", async () => {
    // Eviction drops the oldest records until the total fits; a record over the
    // budget on its own would delete every saved correction, itself included.
    data[keyOf(P1)] = { v: 1, at: 1, edits: [eB] };
    await expect(saveEdit(P1, [A, B], { ...eA, text: "x".repeat(2001) })).rejects.toThrow(
      "edit too long to save",
    );
    expect(local.set).not.toHaveBeenCalled();
    expect(recordOf(P1)).toEqual({ v: 1, at: 1, edits: [eB] });
  });

  it("still saves an edit at the limit", async () => {
    await saveEdit(P1, [A, B], { ...eA, text: "x".repeat(2000) }, { now: 1 });
    expect(recordOf(P1).edits[0].text).toHaveLength(2000);
  });
});

describe("serialized saves", () => {
  it("keeps both edits when two saves for one page start together", async () => {
    // Each save is a read-modify-write of the page's record. Unserialized, both
    // read the same empty record and the later write drops the earlier edit.
    await Promise.all([saveEdit(P1, [A, B], eA), saveEdit(P1, [A, B], eB)]);
    expect(recordOf(P1).edits).toHaveLength(2);
    expect(recordOf(P1).edits.map((e) => e.text)).toEqual(expect.arrayContaining(["Chữ đã sửa", "Chào"]));
  });

  it("still runs a queued save after an earlier one fails", async () => {
    // A chain that kept the rejection would refuse every later save in the tab.
    local.set.mockRejectedValueOnce(new Error("QUOTA_BYTES quota exceeded"));
    const [first, second] = await Promise.allSettled([
      saveEdit(P1, [A, B], eA),
      saveEdit(P1, [A, B], eB),
    ]);
    expect(first.status).toBe("rejected");
    expect(second.status).toBe("fulfilled");
    expect(recordOf(P1).edits).toEqual([eB]);
  });
});

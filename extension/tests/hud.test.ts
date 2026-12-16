// @vitest-environment jsdom
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { ensurePageFonts } from "../src/fonts";
import { createHud, HUD_CSS, type Hud } from "../src/hud";
import { emptyView, TTL_MS } from "../src/hudstate";
import { uiRoot } from "../src/uiroot";

// The page font registration is observed here, not run: jsdom has no
// FontFaceSet, and tests/fonts.test.ts covers what the registration does.
vi.mock("../src/fonts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../src/fonts")>()),
  ensurePageFonts: vi.fn(),
}));

let hud: Hud | undefined;

beforeEach(() => {
  document.body.innerHTML = "";
  hud = createHud();
});

afterEach(() => {
  hud?.destroy();
  hud = undefined;
  vi.useRealTimers();
  for (const host of document.querySelectorAll("mt-ui")) host.remove();
});

function pill(): HTMLElement {
  const el = uiRoot().root.querySelector<HTMLElement>('[data-mt-hud="1"]');
  expect(el, "pill must be in the UI root").toBeTruthy();
  return el!;
}

// The pill also carries buttons (× / Gốc / Sửa / Dừng), so its textContent
// includes their glyphs. Assertions about wording read the label span.
function text(): string {
  return pill().querySelector(".mt-hud__label")?.textContent ?? "";
}

/**
 * jsdom has no modal dialogs, and prompt() needs showModal() and close().
 * `onOpen` runs inside showModal(). Returns the undo.
 */
function stubDialog(onOpen: (dlg: HTMLDialogElement) => void = () => undefined): () => void {
  const proto = HTMLDialogElement.prototype as Partial<HTMLDialogElement>;
  proto.showModal = function (this: HTMLDialogElement): void {
    onOpen(this);
  };
  proto.close = function (): void {};
  return () => {
    delete proto.showModal;
    delete proto.close;
  };
}

/** Answer an open consent dialog with its accept button. */
function accept(): void {
  const btn = uiRoot().root.querySelector<HTMLButtonElement>("dialog [data-mt-accept]");
  expect(btn, "the consent dialog must be in the UI root").not.toBeNull();
  btn!.click();
}

describe("createHud pill", () => {
  it("is an announced live region fixed to the bottom-right", () => {
    const el = pill();
    expect(el.getAttribute("role")).toBe("status");
    expect(el.getAttribute("aria-live")).toBe("polite");
    expect(el.getAttribute("aria-atomic")).toBe("true");
    expect(el.style.position).toBe("fixed");
    expect(el.style.right).toBe("16px");
    expect(el.style.bottom).toBe("16px");
    // Stacking lives in HUD_CSS, not the style attribute: user-origin ad-block
    // CSS matching [style*="z-index:"] would hide the pill.
    expect(el.style.zIndex).toBe("");
    expect(el.getAttribute("style")).not.toContain("z-index");
    expect(HUD_CSS).toContain("z-index:2147483647");
  });

  it("shows the full progress sentence while running, with a spinner", () => {
    hud!.update({ total: 5, done: 2, error: 0, empty: 0, running: true });
    const el = pill();
    expect(text()).toBe("Đang dịch 2/5 ảnh...");
    expect(el.style.display).not.toBe("none");
    expect(el.querySelector(".mt-spin")).not.toBeNull();
  });

  it("hides the pill on idle so no chrome is left on an unrelated page", () => {
    hud!.update({ total: 5, done: 2, error: 0, empty: 0, running: true });
    hud!.update({ total: 0, done: 0, error: 0, empty: 0, running: false });
    expect(pill().style.display).toBe("none");
  });

  it("reports errors with the full retry sentence and no spinner", () => {
    hud!.update({ total: 4, done: 2, error: 2, empty: 0, running: false });
    const el = pill();
    expect(text()).toBe("⚠ 2 ảnh lỗi — bấm để thử lại");
    expect(el.querySelector(".mt-spin")).toBeNull();
    expect(el.getAttribute("data-tone")).toBe("error");
  });

  it("confirms done without a spinner", () => {
    hud!.update({ total: 3, done: 3, error: 0, empty: 0, running: false });
    const el = pill();
    expect(text()).toBe("✓ Đã dịch 3 ảnh — Alt+O: xem ảnh gốc");
    expect(el.querySelector(".mt-spin")).toBeNull();
  });

  it("reuses one pill element instead of stacking duplicates", () => {
    hud!.update({ total: 1, done: 0, error: 0, empty: 0, running: true });
    hud!.update({ total: 1, done: 1, error: 0, empty: 0, running: false });
    expect(uiRoot().root.querySelectorAll('[data-mt-hud="1"]')).toHaveLength(1);
  });

  it("lives in the UI root, out of reach of the page's CSS", () => {
    expect(pill().getRootNode()).toBe(uiRoot().root);
    expect(document.body.contains(pill())).toBe(false);
  });
});

describe("flash", () => {
  it("shows a transient view then auto-hides after the TTL", () => {
    vi.useFakeTimers();
    hud!.flash(emptyView(), TTL_MS.empty);
    const el = pill();
    expect(text()).toBe("Không có ảnh nào cần dịch");
    expect(el.style.display).not.toBe("none");
    expect(el.querySelector(".mt-spin")).not.toBeNull();

    vi.advanceTimersByTime(TTL_MS.empty + 1);
    expect(el.style.display).toBe("none");
  });

  it("cancels an older flash when a new state arrives first", () => {
    vi.useFakeTimers();
    hud!.flash(emptyView(), TTL_MS.empty);
    hud!.update({ total: 6, done: 1, error: 0, empty: 0, running: true });

    vi.advanceTimersByTime(TTL_MS.empty + 1);
    expect(pill().style.display).not.toBe("none");
    expect(text()).toBe("Đang dịch 1/6 ảnh...");
  });

  it("leaves no auto-hide timer running once a state replaces the flash", () => {
    vi.useFakeTimers();
    hud!.flash(emptyView(), TTL_MS.empty);
    hud!.update({ total: 0, done: 0, error: 0, empty: 0, running: false });
    expect(vi.getTimerCount()).toBe(0);
    expect(pill().style.display).toBe("none");
  });

  it("an update cancels a pending auto-hide of the running chip", () => {
    vi.useFakeTimers();
    hud!.flash(emptyView(), TTL_MS.done);
    hud!.update({ total: 2, done: 2, error: 0, empty: 0, running: false });
    vi.advanceTimersByTime(TTL_MS.done + 1);
    expect(pill().style.display).not.toBe("none");
  });

  // Alt+T in edit mode on a finished chapter flashes "nothing to translate".
  // The Sửa and × controls live only in the pill, so expiring that message used
  // to take them away while edit mode stayed on and clicks kept opening editors.
  it("restores the view it covered when it expires, if edit mode is still on", () => {
    vi.useFakeTimers();
    hud!.setEdit(true, vi.fn());
    const editing = { kind: "done", tone: "ok", text: "Chế độ sửa" } as const;
    hud!.persist(editing);
    expect(text()).toBe("Chế độ sửa");

    hud!.flash(emptyView(), TTL_MS.empty);
    expect(text()).toBe("Không có ảnh nào cần dịch");

    vi.advanceTimersByTime(TTL_MS.empty + 1);
    expect(pill().style.display).not.toBe("none");
    expect(pill().querySelector(".mt-hud__edit")).not.toBeNull();
    expect(pill().querySelector(".mt-hud__close")).not.toBeNull();
    expect(text()).toBe("Chế độ sửa");
  });

  it("still hides when the flash expires with edit mode off", () => {
    vi.useFakeTimers();
    hud!.setEdit(false, vi.fn());
    hud!.persist({ kind: "done", tone: "ok", text: "Chế độ sửa" });
    hud!.flash(emptyView(), TTL_MS.empty);

    vi.advanceTimersByTime(TTL_MS.empty + 1);
    expect(pill().style.display).toBe("none");
  });

  it("restores the edit view, not the first message, after two flashes in a row", () => {
    // Alt+T pressed twice: the second flash must not adopt the first one as the
    // view to come back to, or the pill would keep "nothing to translate" forever.
    vi.useFakeTimers();
    hud!.setEdit(true, vi.fn());
    hud!.persist({ kind: "done", tone: "ok", text: "Chế độ sửa" });
    hud!.flash(emptyView(), TTL_MS.empty);
    vi.advanceTimersByTime(1000);
    hud!.flash(emptyView(), TTL_MS.empty);

    vi.advanceTimersByTime(TTL_MS.empty + 1);
    expect(text()).toBe("Chế độ sửa");
    expect(vi.getTimerCount()).toBe(0);
  });
});

// The pill carries the only visible Gốc/Sửa/Stop controls, so a timer that hides
// the whole pill takes them away. Only the no-work feedback and the per-image
// chip stay transient; settled, waiting and running states must outlive the old
// done TTL until the user closes the pill.
describe("persistent controls", () => {
  const DONE = { total: 3, done: 3, error: 0, empty: 0, running: false };
  const batch = (extra: Partial<import("../src/hudstate").BatchView> = {}) => ({
    discovered: 5,
    done: 2,
    error: 0,
    empty: 0,
    queued: 0,
    capReached: false,
    coverage: "progressive" as const,
    ...extra,
  });

  function closeBtn(): HTMLButtonElement {
    const btn = pill().querySelector<HTMLButtonElement>(".mt-hud__close");
    expect(btn, "the pill must offer a close control").not.toBeNull();
    return btn!;
  }

  it("still shows Gốc/Sửa after the old TTL once a page is done", () => {
    vi.useFakeTimers();
    hud!.setPeek(vi.fn());
    hud!.setEdit(false, vi.fn());
    hud!.update(DONE);

    vi.advanceTimersByTime(12_000);
    expect(pill().style.display).not.toBe("none");
    expect(pill().querySelector(".mt-hud__peek")).not.toBeNull();
    expect(pill().querySelector(".mt-hud__edit")).not.toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("still shows the controls while a batch waits for unmounted pages", () => {
    vi.useFakeTimers();
    hud!.setEdit(false, vi.fn());
    hud!.updateBatch(batch({ waiting: true }));

    vi.advanceTimersByTime(12_000);
    expect(pill().style.display).not.toBe("none");
    expect(pill().querySelector(".mt-hud__edit")).not.toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("keeps Stop and the editing controls while work is running", () => {
    vi.useFakeTimers();
    hud!.setStop(true, vi.fn());
    hud!.setEdit(false, vi.fn());
    hud!.update({ total: 5, done: 1, error: 0, empty: 0, running: true });

    vi.advanceTimersByTime(12_000);
    expect(pill().querySelector(".mt-hud__stop")).not.toBeNull();
    expect(pill().querySelector(".mt-hud__edit")).not.toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("X hides the pill and an identical status refresh keeps it hidden", () => {
    hud!.update(DONE);
    closeBtn().click();
    expect(pill().style.display).toBe("none");

    // A poll, a scroll or a rediscovery pass can re-send the same sentence; the
    // pill the user just closed must not pop back for it.
    hud!.update(DONE);
    expect(pill().style.display).toBe("none");
  });

  it("reopens on genuinely changed progress after a dismissal", () => {
    hud!.update(DONE);
    closeBtn().click();
    hud!.update({ total: 7, done: 3, error: 0, empty: 0, running: true });
    expect(pill().style.display).not.toBe("none");
    expect(pill().textContent).toContain("3/7");
  });

  it("reopens on an explicit action even when the text is unchanged", () => {
    hud!.update(DONE);
    closeBtn().click();
    hud!.persist({ kind: "done", tone: "ok", text: "Chế độ sửa" });
    expect(pill().style.display).not.toBe("none");
    expect(text()).toBe("Chế độ sửa");
  });

  it("X releases a held peek exactly once", () => {
    const peek = vi.fn();
    hud!.setPeek(peek);
    hud!.update(DONE);
    pill().querySelector<HTMLElement>(".mt-hud__peek")!.dispatchEvent(
      new PointerEvent("pointerdown", { bubbles: true }),
    );
    closeBtn().click();
    closeBtn().click();
    expect(peek.mock.calls.map(([hold]) => hold)).toEqual([true, false]);
  });

  it("X exits edit mode exactly once so no invisible editor stays active", () => {
    const toggle = vi.fn();
    hud!.setEdit(true, toggle);
    hud!.update(DONE);
    closeBtn().click();
    closeBtn().click();
    expect(toggle.mock.calls.map(([on]) => on)).toEqual([false]);
  });

  it("X neither retries nor drags the pill", () => {
    const retry = vi.fn();
    hud!.onRetry(retry);
    hud!.update({ total: 4, done: 2, error: 2, empty: 0, running: false });

    const el = pill();
    el.getBoundingClientRect = () =>
      ({ left: 100, top: 100, right: 260, bottom: 130, width: 160, height: 30 }) as DOMRect;
    const btn = closeBtn();
    btn.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, clientX: 240, clientY: 115, button: 0 }));
    document.dispatchEvent(new PointerEvent("pointermove", { bubbles: true, clientX: 400, clientY: 300 }));
    document.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
    btn.click();

    expect(retry).not.toHaveBeenCalled();
    expect(el.style.left).toBe("");
    expect(el.style.display).toBe("none");
  });

  // A live job's only visible control is Stop. Closing it there would strand the
  // job with no timer to bring the pill back: while a batch waits, every
  // re-projection is byte-identical, so the dismissal guard would keep it hidden.
  describe("a live Stop blocks the close", () => {
    it("disables X with a Vietnamese reason while Stop is active", () => {
      hud!.setStop(true, vi.fn());
      hud!.update({ total: 5, done: 1, error: 0, empty: 0, running: true });
      const btn = closeBtn();
      expect(btn.disabled).toBe(true);
      expect(btn.title).toBe("Đang dịch — bấm Dừng trước khi đóng thanh công cụ");
      expect(btn.getAttribute("aria-label")).toBe(btn.title);
    });

    it("refuses a close and fires neither Stop nor retry", () => {
      const stop = vi.fn();
      hud!.setStop(true, stop);
      hud!.update({ total: 4, done: 2, error: 2, empty: 0, running: false });

      closeBtn().click();
      closeBtn().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));

      expect(pill().style.display).not.toBe("none");
      expect(pill().querySelector(".mt-hud__stop")).not.toBeNull();
      expect(stop).not.toHaveBeenCalled();
    });

    it("keeps Stop reachable for a waiting batch across identical refreshes", () => {
      hud!.updateBatch(batch({ waiting: true }));
      hud!.setStop(true, vi.fn());
      closeBtn().click();
      hud!.updateBatch(batch({ waiting: true }));

      expect(pill().style.display).not.toBe("none");
      expect(pill().querySelector(".mt-hud__stop")).not.toBeNull();
    });

    it("re-enables X once Stop is gone, so a done page can close", () => {
      hud!.setStop(true, vi.fn());
      hud!.update(DONE);
      hud!.setStop(false);

      const btn = closeBtn();
      expect(btn.disabled).toBe(false);
      expect(btn.title).toBe("Đóng thanh công cụ");
      expect(btn.getAttribute("aria-label")).toBe("Đóng thanh công cụ");
      btn.click();
      expect(pill().style.display).toBe("none");
    });

    it("shows the pill when a Stop appears after a dismissal", () => {
      hud!.update(DONE);
      closeBtn().click();
      expect(pill().style.display).toBe("none");

      hud!.setStop(true, vi.fn());
      expect(pill().style.display).not.toBe("none");
      expect(pill().querySelector(".mt-hud__stop")).not.toBeNull();
    });
  });

  // The transient edit sentence is not the work the user is closing: the caller
  // re-projects the page as soon as edit mode ends, and that projection is what
  // a later identical refresh has to be measured against.
  it("dismisses the underlying work view, not the edit message", () => {
    hud!.setEdit(true, () => {
      hud!.setEdit(false, () => undefined);
      hud!.update(DONE);
    });
    hud!.persist({ kind: "done", tone: "ok", text: "Chế độ sửa" });

    closeBtn().click();
    expect(pill().style.display).toBe("none");

    hud!.update(DONE);
    expect(pill().style.display).toBe("none");

    // Genuinely changed progress still reopens...
    hud!.update({ total: 9, done: 4, error: 0, empty: 0, running: true });
    expect(pill().style.display).not.toBe("none");
  });

  it("X is keyboard operable and named in Vietnamese", () => {
    hud!.update(DONE);
    const btn = closeBtn();
    expect(btn.getAttribute("aria-label")).toBe("Đóng thanh công cụ");
    expect(btn.tagName).toBe("BUTTON");

    btn.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    expect(pill().style.display).toBe("none");
  });

  it("Space also closes without scrolling the page", () => {
    hud!.update(DONE);
    const btn = closeBtn();
    const ev = new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true });
    btn.dispatchEvent(ev);
    expect(ev.defaultPrevented).toBe(true);
    expect(pill().style.display).toBe("none");
  });

  it("still lets the no-work feedback flash out on its own", () => {
    vi.useFakeTimers();
    hud!.flash(emptyView(), TTL_MS.empty);
    vi.advanceTimersByTime(TTL_MS.empty + 1);
    expect(pill().style.display).toBe("none");
  });
});

describe("stop control", () => {
  it("shows a stop control while a run is in flight and fires on stop", () => {
    const cb = vi.fn();
    hud!.setStop(true, cb);
    const stop = pill().querySelector<HTMLButtonElement>(".mt-hud__stop");
    expect(stop, "stop control must be in the pill").not.toBeNull();
    stop!.click();
    expect(cb).toHaveBeenCalledTimes(1);
  });

  it("removes the stop control when the run settles", () => {
    const cb = vi.fn();
    hud!.setStop(true, cb);
    hud!.setStop(false);
    expect(pill().querySelector(".mt-hud__stop")).toBeNull();
  });
});

describe("peek control", () => {
  it("fires hold true while pressed and false on release", () => {
    const cb = vi.fn();
    hud!.setPeek(cb);
    const btn = pill().querySelector<HTMLButtonElement>(".mt-hud__peek");
    expect(btn, "peek control must be in the pill").not.toBeNull();

    btn!.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
    expect(cb).toHaveBeenCalledWith(true);
    btn!.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
    expect(cb).toHaveBeenLastCalledWith(false);
  });

  it("releases the original when the pointer leaves or the button blurs", () => {
    const cb = vi.fn();
    hud!.setPeek(cb);
    const btn = pill().querySelector<HTMLButtonElement>(".mt-hud__peek")!;
    btn.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
    btn.dispatchEvent(new PointerEvent("pointerleave", { bubbles: true }));
    btn.dispatchEvent(new PointerEvent("pointercancel", { bubbles: true }));
    btn.dispatchEvent(new Event("blur"));
    expect(cb.mock.calls.map(([hold]) => hold)).toEqual([true, false, false, false]);
  });

  it("survives the pill being rebuilt by a state update", () => {
    hud!.setPeek(vi.fn());
    hud!.update({ total: 1, done: 1, error: 0, empty: 0, running: false });
    expect(pill().querySelector(".mt-hud__peek")).not.toBeNull();
  });

  it("does not start a pill drag from the peek control", () => {
    hud!.setPeek(vi.fn());
    hud!.update({ total: 2, done: 1, error: 0, empty: 0, running: true });
    const btn = pill().querySelector<HTMLElement>(".mt-hud__peek")!;
    btn.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, clientX: 150, clientY: 115, button: 0 }));
    document.dispatchEvent(new PointerEvent("pointermove", { bubbles: true, clientX: 320, clientY: 320 }));
    document.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
    expect(pill().style.left).toBe("");
  });
});

describe("edit toggle", () => {
  it("reports the requested state and reflects it in aria-pressed", () => {
    const onToggle = vi.fn();
    hud!.setEdit(false, onToggle);
    const btn = pill().querySelector<HTMLButtonElement>(".mt-hud__edit")!;
    expect(btn.getAttribute("aria-pressed")).toBe("false");

    btn.click();
    expect(onToggle).toHaveBeenCalledWith(true);

    // The caller owns the state: it must feed the new value back in.
    hud!.setEdit(true, onToggle);
    expect(pill().querySelector(".mt-hud__edit")!.getAttribute("aria-pressed")).toBe("true");
  });
});

describe("drag", () => {
  function dragBy(el: HTMLElement, dx: number, dy: number): void {
    const r = { left: 100, top: 100, right: 200, bottom: 130, width: 100, height: 30 };
    el.getBoundingClientRect = () => r as DOMRect;
    el.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, clientX: 150, clientY: 115, button: 0 }));
    document.dispatchEvent(new PointerEvent("pointermove", { bubbles: true, clientX: 150 + dx, clientY: 115 + dy }));
    document.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
  }

  it("moves the pill by pointer drag without touching its content", () => {
    hud!.update({ total: 5, done: 2, error: 0, empty: 0, running: true });
    const el = pill();
    const textBefore = el.querySelector(".mt-hud__label")?.textContent;
    dragBy(el, 40, -30);
    expect(el.style.left).toBe("140px");
    expect(el.style.top).toBe("70px");
    expect(el.querySelector(".mt-hud__label")?.textContent).toBe(textBefore);
  });

  it("does not start a drag from the stop control", () => {
    const cb = vi.fn();
    hud!.update({ total: 5, done: 2, error: 0, empty: 0, running: true });
    hud!.setStop(true, cb);
    const stop = pill().querySelector<HTMLElement>(".mt-hud__stop")!;
    stop.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, clientX: 150, clientY: 115, button: 0 }));
    document.dispatchEvent(new PointerEvent("pointermove", { bubbles: true, clientX: 300, clientY: 300 }));
    document.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
    expect(pill().style.left).toBe("");
  });

  it("a plain click without movement is not a drag", () => {
    const cb = vi.fn();
    hud!.onRetry(cb);
    hud!.update({ total: 4, done: 2, error: 2, empty: 0, running: false });
    const el = pill();
    el.getBoundingClientRect = () =>
      ({ left: 100, top: 100, right: 200, bottom: 130, width: 100, height: 30 }) as DOMRect;
    el.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, clientX: 150, clientY: 115, button: 0 }));
    document.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
    el.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(el.style.left).toBe("");
    expect(cb).toHaveBeenCalledTimes(1);
  });
});

describe("onRetry", () => {
  it("retries once per click while an error is showing and stays visible", () => {
    vi.useFakeTimers();
    const cb = vi.fn();
    hud!.onRetry(cb);
    hud!.update({ total: 4, done: 2, error: 2, empty: 0, running: false });

    pill().dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(cb).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(60_000);
    expect(pill().style.display).not.toBe("none");
  });

  it("ignores clicks in non-error states", () => {
    const cb = vi.fn();
    hud!.onRetry(cb);
    hud!.update({ total: 5, done: 1, error: 0, empty: 0, running: true });
    pill().dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(cb).not.toHaveBeenCalled();
  });

  it("stops being clickable once the error clears", () => {
    const cb = vi.fn();
    hud!.onRetry(cb);
    hud!.update({ total: 4, done: 4, error: 0, empty: 0, running: false });
    pill().dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(cb).not.toHaveBeenCalled();
  });
});

describe("HUD_CSS_rules", () => {
  it("carries spinner, ring and reduced-motion rules for both injection paths", () => {
    expect(HUD_CSS).toContain("@keyframes mt-spin");
    expect(HUD_CSS).toContain("@keyframes mt-pulse");
    expect(HUD_CSS).toContain(".mt-ring");
    expect(HUD_CSS).toContain("prefers-reduced-motion");
  });

  it("styles the in-pill stop control", () => {
    expect(HUD_CSS).toContain(".mt-hud__stop");
  });

  it("styles the close control and shows keyboard focus on every pill button", () => {
    expect(HUD_CSS).toContain(".mt-hud__close");
    expect(HUD_CSS).toContain(".mt-hud button:focus-visible");
  });

  it("injects once per UI root even when several pills are created", () => {
    createHud().destroy();
    createHud().destroy();
    const { root } = uiRoot();
    const adopted = root.adoptedStyleSheets?.length ?? 0;
    const tags = root.querySelectorAll("style[data-mt-hud-css]").length;
    // Exactly one of the two paths may have produced a copy of the rules.
    expect(adopted + tags).toBe(1);
  });
});

describe("a UI host the page removed", () => {
  // The host comes back whenever the UI root is looked up. A keyboard-only
  // reader moves no mouse, so the pill's own repaint has to do the lookup.
  it("comes back with the pill on the next repaint", () => {
    const { host } = uiRoot();
    host.remove();
    hud!.update({ total: 2, done: 0, error: 0, empty: 0, running: true });
    // Read before pill(): its own uiRoot() lookup would reconnect the host.
    expect(host.isConnected).toBe(true);
    expect(host.parentNode).toBe(document.documentElement);
    expect(pill().style.display).toBe("flex");
    expect(text()).toBe("Đang dịch 0/2 ảnh...");
  });

  it("opens the consent dialog in the reconnected root", async () => {
    const { host, root } = uiRoot();
    host.remove();
    let openedIn: Node | undefined;
    const restore = stubDialog((dlg) => {
      openedIn = dlg.getRootNode();
      expect(host.isConnected, "showModal() throws on a detached dialog").toBe(true);
    });
    try {
      const answer = hud!.prompt({ kind: "consent", tone: "warn", text: "Dịch tiếp?" });
      expect(openedIn).toBe(root);
      accept();
      await expect(answer).resolves.toBe(true);
    } finally {
      restore();
    }
  });
});

describe("page fonts", () => {
  // Every page that loads the content script creates the HUD, and most never
  // show it: fetching and decoding two font files there is wasted work.
  function freshHud(): Hud {
    hud?.destroy();
    vi.mocked(ensurePageFonts).mockClear();
    hud = createHud();
    expect(ensurePageFonts, "nothing is registered until the pill paints").not.toHaveBeenCalled();
    return hud;
  }

  it("registers the HUD face on the first paint, not when the pill is created", () => {
    freshHud().update({ total: 2, done: 0, error: 0, empty: 0, running: true });
    expect(ensurePageFonts).toHaveBeenCalledWith(document);
  });

  it("registers the HUD face before the consent dialog opens", async () => {
    const h = freshHud();
    const registeredAtOpen: number[] = [];
    const restore = stubDialog(() => registeredAtOpen.push(vi.mocked(ensurePageFonts).mock.calls.length));
    try {
      const answer = h.prompt({ kind: "consent", tone: "warn", text: "Dịch tiếp?" });
      accept();
      await expect(answer).resolves.toBe(true);
      expect(registeredAtOpen).toEqual([1]);
      expect(ensurePageFonts).toHaveBeenCalledWith(document);
    } finally {
      restore();
    }
  });
});

describe("destroy", () => {
  it("removes the pill so nothing lingers on the page", () => {
    hud!.update({ total: 1, done: 1, error: 0, empty: 0, running: false });
    hud!.destroy();
    expect(uiRoot().root.querySelector('[data-mt-hud="1"]')).toBeNull();
    hud = undefined;
  });
});

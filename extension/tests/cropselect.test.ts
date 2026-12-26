// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CropSelector,
  MIN_CROP_PX,
  MIN_PAGE_BOX_PX,
  clientRectToPageBox,
  mergeCropBlocks,
} from "../src/cropselect";
import type { AnchorBox, Size } from "../src/overlay";
import type { Block, Box } from "../src/types";
import { uiRoot } from "../src/uiroot";

function block(id: number, box: Box, source = "", translation = ""): Block {
  return {
    id,
    box,
    render_box: box,
    kind: "text_bubble",
    source,
    translation,
    style: { color: "#000000", stroke_color: "#ffffff", stroke_width: 0, font_px: 16, font: "dialogue" },
  };
}

describe("clientRectToPageBox", () => {
  const view: AnchorBox = { left: 100, top: 50, right: 900, bottom: 650 };
  const page: Size = { w: 800, h: 600 };

  it("maps a viewport rect 1:1 into page pixels", () => {
    expect(
      clientRectToPageBox(view, page, { left: 200, top: 150, right: 500, bottom: 450 }),
    ).toEqual({ x: 100, y: 100, w: 300, h: 300 });
  });

  it("scales a fitted view back to page pixels using floor for origin and ceil for edges", () => {
    const small: AnchorBox = { left: 0, top: 0, right: 100, bottom: 100 };
    expect(
      clientRectToPageBox(small, { w: 333, h: 333 }, { left: 2, top: 2, right: 5, bottom: 5 }),
    ).toEqual({ x: 6, y: 6, w: 11, h: 11 });
  });

  it("clamps the dragged rect to the visible image frame before mapping", () => {
    expect(
      clientRectToPageBox(
        { left: 100, top: 100, right: 500, bottom: 500 },
        { w: 1000, h: 1000 },
        { left: -50, top: 50, right: 600, bottom: 700 },
      ),
    ).toEqual({ x: 0, y: 0, w: 1000, h: 1000 });
  });

  it("returns null for non-positive view or page dimensions", () => {
    const rect = { left: 10, top: 10, right: 100, bottom: 100 };
    expect(clientRectToPageBox({ left: 0, top: 0, right: 0, bottom: 100 }, page, rect)).toBeNull();
    expect(clientRectToPageBox({ left: 0, top: 0, right: 100, bottom: 0 }, page, rect)).toBeNull();
    expect(clientRectToPageBox(view, { w: 0, h: 600 }, rect)).toBeNull();
    expect(clientRectToPageBox(view, { w: 800, h: 0 }, rect)).toBeNull();
  });

  it("rejects a rect that is fully outside the image frame", () => {
    expect(
      clientRectToPageBox(view, page, { left: 950, top: 100, right: 1200, bottom: 300 }),
    ).toBeNull();
  });

  it("enforces MIN_PAGE_BOX_PX on both axes", () => {
    const unit: AnchorBox = { left: 0, top: 0, right: 100, bottom: 100 };
    const unitPage: Size = { w: 100, h: 100 };
    expect(MIN_PAGE_BOX_PX).toBe(8);
    expect(
      clientRectToPageBox(unit, unitPage, { left: 0, top: 0, right: 7, bottom: 50 }),
    ).toBeNull();
    expect(
      clientRectToPageBox(unit, unitPage, { left: 0, top: 0, right: 50, bottom: 7 }),
    ).toBeNull();
    expect(
      clientRectToPageBox(unit, unitPage, { left: 0, top: 0, right: 8, bottom: 8 }),
    ).toEqual({ x: 0, y: 0, w: 8, h: 8 });
  });
});

describe("mergeCropBlocks", () => {
  it("assigns sequential ids starting at 1 when there are no existing blocks", () => {
    const incoming = [
      { ...block(99, { x: 0, y: 0, w: 10, h: 10 }, "a"), translation: "A" },
      { ...block(42, { x: 20, y: 20, w: 10, h: 10 }, "b"), translation: "B" },
    ];
    const snapshot = JSON.parse(JSON.stringify(incoming));
    const merged = mergeCropBlocks([], incoming);

    expect(merged.map((b) => b.id)).toEqual([1, 2]);
    expect(merged.map((b) => b.translation)).toEqual(["A", "B"]);
    expect(incoming).toEqual(snapshot);
  });

  it("starts new ids at maxExistingId + 1", () => {
    const existing = [
      block(3, { x: 0, y: 0, w: 10, h: 10 }),
      block(10, { x: 20, y: 0, w: 10, h: 10 }),
      block(7, { x: 40, y: 0, w: 10, h: 10 }),
    ];
    const merged = mergeCropBlocks(existing, [
      block(1, { x: 0, y: 20, w: 10, h: 10 }, "new one"),
      block(2, { x: 20, y: 20, w: 10, h: 10 }, "new two"),
    ]);

    expect(merged).toHaveLength(5);
    expect(merged.map((b) => b.id)).toEqual([3, 10, 7, 11, 12]);
  });

  it("deduplicates a matching box+source by updating the existing translation in place", () => {
    const box = { x: 10, y: 20, w: 100, h: 50 };
    const existing = [block(4, box, "こんにちは", "hello")];
    const incoming = [{ ...block(77, box, "こんにちは"), translation: "hi there" }];
    const merged = mergeCropBlocks(existing, incoming);

    expect(merged).toHaveLength(1);
    expect(merged[0]).toMatchObject({ id: 4, source: "こんにちは", translation: "hi there" });
    expect(existing[0].translation).toBe("hello");
  });

  it("does not merge blocks whose source or box differs", () => {
    const box = { x: 10, y: 20, w: 100, h: 50 };
    const existing = [block(1, box, "same source", "hello")];
    const merged = mergeCropBlocks(existing, [
      { ...block(2, box, "other source"), translation: "other" },
      { ...block(3, { x: 11, y: 20, w: 100, h: 50 }, "same source"), translation: "moved" },
    ]);

    expect(merged).toHaveLength(3);
    expect(merged.map((b) => b.id)).toEqual([1, 2, 3]);
    expect(merged.map((b) => b.translation)).toEqual(["hello", "other", "moved"]);
  });

  it("keeps repeated matching incoming blocks from duplicating the target", () => {
    const box = { x: 0, y: 0, w: 30, h: 30 };
    const merged = mergeCropBlocks(
      [block(5, box, "src", "old")],
      [
        { ...block(101, box, "src"), translation: "first" },
        { ...block(102, box, "src"), translation: "second" },
      ],
    );

    expect(merged).toHaveLength(1);
    expect(merged[0].id).toBe(5);
    expect(merged[0].translation).toBe("second");
  });
});

function pointer(
  target: EventTarget,
  type: string,
  x: number,
  y: number,
  opts: { button?: number } = {},
): MouseEvent {
  const ev = new MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    clientX: x,
    clientY: y,
    button: opts.button ?? 0,
  });
  target.dispatchEvent(ev);
  return ev;
}

describe("CropSelector", () => {
  let host: HTMLDivElement;
  let target: HTMLDivElement;
  let findTarget: ReturnType<typeof vi.fn<(x: number, y: number) => Element | null>>;
  let onSelect: ReturnType<typeof vi.fn<(target: Element, rect: AnchorBox) => void>>;
  let selector: CropSelector | null = null;

  function make(options: { useDefaultHost?: boolean } = {}): CropSelector {
    selector = new CropSelector({
      ...(options.useDefaultHost ? {} : { host }),
      findTarget,
      onSelect,
    });
    return selector;
  }

  function cropBox(): HTMLElement {
    const node = host.querySelector<HTMLElement>('[data-mt-overlay="crop"]');
    expect(node, "selection box must be mounted in the host").toBeTruthy();
    return node!;
  }

  beforeEach(() => {
    document.body.innerHTML = "";
    for (const node of document.querySelectorAll("mt-ui")) node.remove();
    host = document.createElement("div");
    document.body.appendChild(host);
    target = document.createElement("div");
    document.body.appendChild(target);
    findTarget = vi.fn<(x: number, y: number) => Element | null>(() => target);
    onSelect = vi.fn<(target: Element, rect: AnchorBox) => void>();
    selector = null;
  });

  afterEach(() => {
    selector?.destroy();
    for (const node of document.querySelectorAll("mt-ui")) node.remove();
    vi.restoreAllMocks();
  });

  it("mounts a pointer-transparent dashed crop box with no inline z-index", () => {
    make();
    const box = cropBox();

    expect(box.getAttribute("data-mt-overlay")).toBe("crop");
    expect(box.style.position).toBe("fixed");
    expect(box.style.pointerEvents).toBe("none");
    expect(box.style.display).toBe("none");
    expect(box.style.borderStyle).toBe("dashed");
    expect(box.style.borderWidth).toBe("2px");
    expect(box.style.borderColor).toBe("rgb(37, 99, 235)");
    expect(box.style.background).toContain("rgba(37, 99, 235, 0.16)");
    expect(box.getAttribute("style")).not.toContain("z-index");
  });

  it("mounts into uiRoot().root when no host option is given", () => {
    make({ useDefaultHost: true });
    const box = uiRoot().root.querySelector<HTMLElement>('[data-mt-overlay="crop"]');
    expect(box).toBeTruthy();
    expect(box?.getAttribute("data-mt-overlay")).toBe("crop");
  });

  it("ignores pointer input until enabled", () => {
    make();
    pointer(target, "pointerdown", 10, 10);
    pointer(target, "pointermove", 100, 100);
    const up = pointer(target, "pointerup", 100, 100);
    pointer(target, "click", 100, 100);

    expect(findTarget).not.toHaveBeenCalled();
    expect(selector!.isDragging()).toBe(false);
    expect(up.defaultPrevented).toBe(false);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("does not prevent default on pointerdown and waits for MIN_CROP_PX on both axes", () => {
    make();
    selector!.enable();
    const down = pointer(target, "pointerdown", 10, 10);
    expect(down.defaultPrevented).toBe(false);
    expect(findTarget).toHaveBeenCalledWith(10, 10);
    expect(selector!.isDragging()).toBe(false);
    expect(cropBox().style.display).toBe("none");

    // Horizontal travel alone is below the square threshold: still a click.
    const shortMove = pointer(target, "pointermove", 10 + MIN_CROP_PX + 30, 20);
    expect(shortMove.defaultPrevented).toBe(false);
    expect(selector!.isDragging()).toBe(false);
    expect(cropBox().style.display).toBe("none");

    const up = pointer(target, "pointerup", 10 + MIN_CROP_PX + 30, 20);
    expect(up.defaultPrevented).toBe(false);
    expect(onSelect).not.toHaveBeenCalled();

    const click = pointer(target, "click", 40, 20);
    expect(click.defaultPrevented).toBe(false);
  });

  it("treats movement smaller than MIN_CROP_PX as a normal click on release", () => {
    make();
    selector!.enable();
    pointer(target, "pointerdown", 10, 10);
    pointer(target, "pointermove", 10 + MIN_CROP_PX - 1, 10 + MIN_CROP_PX - 1);
    pointer(target, "pointerup", 10 + MIN_CROP_PX - 1, 10 + MIN_CROP_PX - 1);
    pointer(target, "click", 25, 25);

    expect(onSelect).not.toHaveBeenCalled();
    expect(selector!.isDragging()).toBe(false);
  });

  it("activates visuals and suppresses propagation once both axes reach MIN_CROP_PX", () => {
    make();
    selector!.enable();
    const targetMove = vi.fn();
    target.addEventListener("pointermove", targetMove);

    pointer(target, "pointerdown", 10, 10);
    const move = pointer(target, "pointermove", 40, 50);

    expect(selector!.isDragging()).toBe(true);
    expect(move.defaultPrevented).toBe(true);
    expect(targetMove).not.toHaveBeenCalled();
    const box = cropBox();
    expect(box.style.display).toBe("block");
    expect(box.style.left).toBe("10px");
    expect(box.style.top).toBe("10px");
    expect(box.style.width).toBe("30px");
    expect(box.style.height).toBe("40px");
  });

  it("commits a normalized rect on pointerup and suppresses exactly one trailing click", () => {
    make();
    selector!.enable();
    const clickSpy = vi.fn();
    target.addEventListener("click", clickSpy);

    pointer(target, "pointerdown", 100, 120);
    pointer(target, "pointermove", 40, 50);
    const up = pointer(target, "pointerup", 40, 50);

    expect(up.defaultPrevented).toBe(true);
    expect(selector!.isDragging()).toBe(false);
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith(target, { left: 40, top: 50, right: 100, bottom: 120 });
    expect(cropBox().style.display).toBe("none");

    const swallowed = pointer(target, "click", 40, 50);
    expect(swallowed.defaultPrevented).toBe(true);
    expect(clickSpy).not.toHaveBeenCalled();

    const normal = pointer(target, "click", 40, 50);
    expect(normal.defaultPrevented).toBe(false);
    expect(clickSpy).toHaveBeenCalledTimes(1);
  });

  it("does not swallow a UI click after a drag that emitted no trailing click", () => {
    make();
    selector!.enable();
    const uiClick = vi.fn();
    const ui = uiRoot();
    ui.host.addEventListener("click", uiClick);

    // A drag that ends outside the target emits no browser click at all, so the
    // suppression flag would stay stale until the next pointerdown.
    pointer(target, "pointerdown", 10, 10);
    pointer(target, "pointermove", 80, 90);
    pointer(target, "pointerup", 80, 90);
    expect(onSelect).toHaveBeenCalledTimes(1);

    pointer(ui.host, "pointerdown", 5, 5);
    pointer(ui.host, "pointerup", 5, 5);
    const click = pointer(ui.host, "click", 5, 5);
    expect(click.defaultPrevented).toBe(false);
    expect(uiClick).toHaveBeenCalledTimes(1);
  });

  it("expires click suppression on the next task when no click follows the drag", () => {
    vi.useFakeTimers();
    try {
      make();
      selector!.enable();
      pointer(target, "pointerdown", 10, 10);
      pointer(target, "pointermove", 80, 90);
      pointer(target, "pointerup", 80, 90);
      vi.runAllTimers();

      const click = pointer(target, "click", 80, 90);
      expect(click.defaultPrevented).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("cancels an active drag on pointercancel without selecting or eating a click", () => {
    make();
    selector!.enable();
    pointer(target, "pointerdown", 10, 10);
    pointer(target, "pointermove", 60, 70);
    expect(selector!.isDragging()).toBe(true);

    const cancel = pointer(target, "pointercancel", 60, 70);
    expect(cancel.defaultPrevented).toBe(false);
    expect(selector!.isDragging()).toBe(false);
    expect(cropBox().style.display).toBe("none");

    pointer(target, "pointerup", 60, 70);
    const click = pointer(target, "click", 60, 70);
    expect(click.defaultPrevented).toBe(false);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("cancels an active drag on Escape without selecting", () => {
    make();
    selector!.enable();
    pointer(target, "pointerdown", 10, 10);
    pointer(target, "pointermove", 60, 70);
    expect(selector!.isDragging()).toBe(true);

    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    expect(selector!.isDragging()).toBe(false);
    expect(cropBox().style.display).toBe("none");

    pointer(target, "pointerup", 60, 70);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("ignores non-primary buttons and events originating inside the UI host", () => {
    make();
    selector!.enable();

    pointer(target, "pointerdown", 10, 10, { button: 2 });
    pointer(target, "pointermove", 100, 100);
    expect(selector!.isDragging()).toBe(false);
    pointer(target, "pointerup", 100, 100);
    expect(onSelect).not.toHaveBeenCalled();

    const ui = uiRoot();
    pointer(ui.host, "pointerdown", 10, 10);
    pointer(ui.host, "pointermove", 100, 100);
    expect(selector!.isDragging()).toBe(false);
    pointer(ui.host, "pointerup", 100, 100);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("does nothing when findTarget returns null", () => {
    findTarget.mockReturnValue(null);
    make();
    selector!.enable();

    pointer(target, "pointerdown", 10, 10);
    const move = pointer(target, "pointermove", 100, 100);
    pointer(target, "pointerup", 100, 100);

    expect(findTarget).toHaveBeenCalledTimes(1);
    expect(move.defaultPrevented).toBe(false);
    expect(selector!.isDragging()).toBe(false);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("disables and cancels an active drag, and re-enables cleanly", () => {
    make();
    selector!.enable();
    pointer(target, "pointerdown", 10, 10);
    pointer(target, "pointermove", 60, 70);
    selector!.disable();

    expect(selector!.isDragging()).toBe(false);
    expect(cropBox().style.display).toBe("none");
    pointer(target, "pointermove", 90, 90);
    pointer(target, "pointerup", 90, 90);
    expect(onSelect).not.toHaveBeenCalled();

    selector!.enable();
    pointer(target, "pointerdown", 20, 20);
    pointer(target, "pointermove", 60, 70);
    expect(selector!.isDragging()).toBe(true);
    pointer(target, "pointerup", 60, 70);
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith(target, { left: 20, top: 20, right: 60, bottom: 70 });
  });

  it("removes its overlay and listeners on destroy", () => {
    make();
    selector!.enable();
    selector!.destroy();

    expect(host.querySelector('[data-mt-overlay="crop"]')).toBeNull();
    pointer(target, "pointerdown", 10, 10);
    pointer(target, "pointermove", 100, 100);
    pointer(target, "pointerup", 100, 100);
    expect(selector!.isDragging()).toBe(false);
    expect(onSelect).not.toHaveBeenCalled();
  });
});

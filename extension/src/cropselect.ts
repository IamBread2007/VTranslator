// Drag-to-select overlay for missed dialogue in Alt+E edit mode.
// Classic-script compatible: content.js is injected without ESM wrapping.

import type { AnchorBox, Size } from "./overlay";
import type { Block, Box } from "./types";
import { uiRoot } from "./uiroot";

/** Minimum drag width and height in viewport px; smaller drags remain normal clicks. */
export const MIN_CROP_PX = 16;
/** Minimum result box in page px; a thinner box is not a usable dialogue block. */
export const MIN_PAGE_BOX_PX = 8;

/**
 * Map a viewport-coordinate drag onto integer page pixels.
 *
 * The drag is clipped to the visible image frame first, so dragging off the
 * edge of a fitted page still selects the part that is actually on screen.
 */
export function clientRectToPageBox(view: AnchorBox, page: Size, rect: AnchorBox): Box | null {
  const viewW = view.right - view.left;
  const viewH = view.bottom - view.top;
  if (!(viewW > 0) || !(viewH > 0) || !(page.w > 0) || !(page.h > 0)) return null;

  const left = Math.max(rect.left, view.left);
  const top = Math.max(rect.top, view.top);
  const right = Math.min(rect.right, view.right);
  const bottom = Math.min(rect.bottom, view.bottom);

  const sx = page.w / viewW;
  const sy = page.h / viewH;
  const clampX = (value: number): number => Math.max(0, Math.min(page.w, value));
  const clampY = (value: number): number => Math.max(0, Math.min(page.h, value));

  const x = clampX(Math.floor((left - view.left) * sx));
  const y = clampY(Math.floor((top - view.top) * sy));
  const rightEdge = clampX(Math.ceil((right - view.left) * sx));
  const bottomEdge = clampY(Math.ceil((bottom - view.top) * sy));
  const w = rightEdge - x;
  const h = bottomEdge - y;
  if (w < MIN_PAGE_BOX_PX || h < MIN_PAGE_BOX_PX) return null;
  return { x, y, w, h };
}

function sameCrop(
  a: { box: Box; source: string },
  b: { box: Box; source: string },
): boolean {
  return (
    a.source === b.source &&
    a.box.x === b.box.x &&
    a.box.y === b.box.y &&
    a.box.w === b.box.w &&
    a.box.h === b.box.h
  );
}

function copyBlock(block: Block): Block {
  return {
    ...block,
    box: { ...block.box },
    render_box: { ...block.render_box },
    style: { ...block.style },
    slice_widths: block.slice_widths ? [...block.slice_widths] : block.slice_widths,
  };
}

/**
 * Combine existing page blocks with newly cropped blocks without mutating either.
 *
 * Cropped blocks are deduplicated by box+source (the same identity edits.ts uses);
 * a repeat crop updates the translation rather than adding a second overlay.
 */
export function mergeCropBlocks(existing: readonly Block[], incoming: readonly Block[]): Block[] {
  const result = existing.map(copyBlock);
  let nextId = 1;
  if (existing.length > 0) {
    let maxId = existing[0].id;
    for (let i = 1; i < existing.length; i++) {
      if (existing[i].id > maxId) maxId = existing[i].id;
    }
    nextId = maxId + 1;
  }

  for (const incomingBlock of incoming) {
    const match = result.find((block) => sameCrop(block, incomingBlock));
    if (match) {
      match.translation = incomingBlock.translation;
      continue;
    }
    result.push({ ...copyBlock(incomingBlock), id: nextId });
    nextId += 1;
  }
  return result;
}

export interface CropSelectorOptions {
  host?: HTMLElement | ShadowRoot;
  findTarget: (clientX: number, clientY: number) => Element | null;
  onSelect: (target: Element, rect: AnchorBox) => void;
}

interface DragState {
  target: Element;
  pointerId: number | undefined;
  startX: number;
  startY: number;
  curX: number;
  curY: number;
  active: boolean;
}

function px(value: number): string {
  return `${Math.round(value)}px`;
}

function dragRect(drag: DragState): AnchorBox {
  return {
    left: Math.min(drag.startX, drag.curX),
    top: Math.min(drag.startY, drag.curY),
    right: Math.max(drag.startX, drag.curX),
    bottom: Math.max(drag.startY, drag.curY),
  };
}

/**
 * Pointer-drag rectangle that turns an arbitrary image region into a crop block.
 *
 * Capture-phase window listeners keep a commit from also reaching the reader's
 * paging handlers or the EditLayer click path; a drag shorter than MIN_CROP_PX
 * on either axis leaves the normal click untouched.
 */
export class CropSelector {
  private readonly opts: CropSelectorOptions;
  private readonly host: HTMLElement | ShadowRoot;
  private readonly win: Window;
  private readonly uiHost: HTMLElement;
  private readonly box: HTMLElement;
  private enabled = false;
  private listening = false;
  private destroyed = false;
  private drag: DragState | null = null;
  private suppressClick = false;

  constructor(opts: CropSelectorOptions) {
    this.opts = opts;
    this.host = opts.host ?? uiRoot().root;
    const view = this.host.ownerDocument.defaultView;
    if (!view) throw new Error("CropSelector host is not attached to a window");
    this.win = view;
    this.uiHost = uiRoot(this.host.ownerDocument).host;

    const node = this.host.ownerDocument.createElement("div");
    node.setAttribute("data-mt-overlay", "crop");
    // Stacking comes from the UI root's [data-mt-overlay] rule; an inline
    // z-index would be hidden by ad-block rules matching style attributes.
    node.style.position = "fixed";
    node.style.display = "none";
    node.style.pointerEvents = "none";
    node.style.boxSizing = "border-box";
    node.style.border = "2px dashed #2563eb";
    node.style.background = "rgba(37, 99, 235, 0.16)";
    this.box = node;
    this.host.appendChild(node);
  }

  enable(): void {
    if (this.destroyed || this.enabled) return;
    this.enabled = true;
    this.attach();
  }

  disable(): void {
    this.enabled = false;
    this.cancelDrag();
    this.suppressClick = false;
    this.detach();
  }

  isDragging(): boolean {
    return this.drag !== null && this.drag.active;
  }

  destroy(): void {
    if (this.destroyed) return;
    this.enabled = false;
    this.detach();
    this.cancelDrag();
    this.suppressClick = false;
    this.destroyed = true;
    this.box.remove();
  }

  private attach(): void {
    if (this.listening) return;
    this.listening = true;
    this.win.addEventListener("pointerdown", this.onPointerDown, true);
    this.win.addEventListener("pointermove", this.onPointerMove, true);
    this.win.addEventListener("pointerup", this.onPointerUp, true);
    this.win.addEventListener("pointercancel", this.onPointerCancel, true);
    this.win.addEventListener("keydown", this.onKeyDown, true);
    this.win.addEventListener("click", this.onClick, true);
  }

  private detach(): void {
    if (!this.listening) return;
    this.listening = false;
    this.win.removeEventListener("pointerdown", this.onPointerDown, true);
    this.win.removeEventListener("pointermove", this.onPointerMove, true);
    this.win.removeEventListener("pointerup", this.onPointerUp, true);
    this.win.removeEventListener("pointercancel", this.onPointerCancel, true);
    this.win.removeEventListener("keydown", this.onKeyDown, true);
    this.win.removeEventListener("click", this.onClick, true);
  }

  private cancelDrag(): void {
    this.drag = null;
    this.box.style.display = "none";
  }

  private matchesPointer(drag: DragState, event: PointerEvent): boolean {
    return (
      drag.pointerId === undefined ||
      event.pointerId === undefined ||
      event.pointerId === drag.pointerId
    );
  }

  private paint(drag: DragState): void {
    const rect = dragRect(drag);
    this.box.style.left = px(rect.left);
    this.box.style.top = px(rect.top);
    this.box.style.width = px(rect.right - rect.left);
    this.box.style.height = px(rect.bottom - rect.top);
  }

  private readonly onPointerDown = (event: PointerEvent): void => {
    if (!this.enabled || this.destroyed) return;
    if (event.button !== 0) return;

    // Any fresh press is a new intent; a stale suppression from an earlier drag
    // that produced no click must not swallow it.
    this.suppressClick = false;

    // A press inside our own shadow UI is an editor/control click, never a crop.
    const origin = event.target as Node | null;
    if (origin && typeof origin.nodeType === "number" && this.uiHost.contains(origin)) return;

    const target = this.opts.findTarget(event.clientX, event.clientY);
    if (!target) return;

    this.drag = {
      target,
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      curX: event.clientX,
      curY: event.clientY,
      active: false,
    };
  };

  private readonly onPointerMove = (event: PointerEvent): void => {
    const drag = this.drag;
    if (!drag || !this.matchesPointer(drag, event)) return;

    drag.curX = event.clientX;
    drag.curY = event.clientY;
    if (!drag.active) {
      if (
        Math.abs(drag.curX - drag.startX) < MIN_CROP_PX ||
        Math.abs(drag.curY - drag.startY) < MIN_CROP_PX
      ) {
        return;
      }
      drag.active = true;
      this.box.style.display = "block";
    }
    event.preventDefault();
    event.stopPropagation();
    this.paint(drag);
  };

  private readonly onPointerUp = (event: PointerEvent): void => {
    const drag = this.drag;
    if (!drag || !this.matchesPointer(drag, event)) return;

    if (!drag.active) {
      this.cancelDrag();
      return;
    }

    drag.curX = event.clientX;
    drag.curY = event.clientY;
    event.preventDefault();
    event.stopPropagation();

    const rect = dragRect(drag);
    const target = drag.target;
    this.cancelDrag();

    if (
      rect.right - rect.left < MIN_CROP_PX ||
      rect.bottom - rect.top < MIN_CROP_PX
    ) {
      return;
    }
    // The release of a crop drag also produces a click on the image; consume
    // only that one so it cannot open the EditLayer of a nearby bubble. If the
    // drag ended outside the target, the browser emits no click at all, so the
    // flag must expire on the next task instead of waiting for one.
    this.suppressClick = true;
    this.win.setTimeout(() => {
      this.suppressClick = false;
    }, 0);
    this.opts.onSelect(target, rect);
  };

  private readonly onPointerCancel = (event: PointerEvent): void => {
    const drag = this.drag;
    if (!drag || !this.matchesPointer(drag, event)) return;
    this.cancelDrag();
  };

  private readonly onKeyDown = (event: KeyboardEvent): void => {
    if (event.key !== "Escape" || !this.drag) return;
    this.cancelDrag();
  };

  private readonly onClick = (event: MouseEvent): void => {
    if (!this.suppressClick) return;
    this.suppressClick = false;
    event.preventDefault();
    event.stopPropagation();
  };
}

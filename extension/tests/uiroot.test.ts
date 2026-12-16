// @vitest-environment jsdom
import { describe, it, expect, afterEach, vi } from "vitest";
import { HOST_CSS, uiRoot } from "../src/uiroot";

afterEach(() => {
  for (const host of document.querySelectorAll("mt-ui")) host.remove();
});

describe("uiRoot", () => {
  it("mounts one host per document", () => {
    const first = uiRoot();
    const second = uiRoot();
    expect(second).toBe(first);
    expect(document.querySelectorAll("mt-ui")).toHaveLength(1);
    expect(first.host.parentNode).toBe(document.documentElement);
    // Open, so the integration suite's locators can reach the controls.
    expect(first.host.shadowRoot).toBe(first.root);
  });

  it("pins the host from its shadow root, leaving the style attribute empty", () => {
    const { host, root } = uiRoot();
    // User-origin ad-block CSS (`[style*="z-index:"]{display:none!important}`)
    // matches a style attribute carrying z-index, so the host must not have one.
    expect(host.hasAttribute("style")).toBe(false);
    expect(HOST_CSS).toContain(":host");
    const css =
      root.querySelector("style[data-mt-host-css]")?.textContent ??
      root.adoptedStyleSheets
        ?.map((sheet) => Array.from(sheet.cssRules, (rule) => rule.cssText).join("\n"))
        .join("\n") ??
      "";
    for (const declaration of [
      "all: initial !important",
      "display: block !important",
      "position: fixed !important",
      "z-index: 2147483647 !important",
      "pointer-events: none !important",
    ]) {
      expect(css, declaration).toContain(declaration);
    }
  });

  it("promotes to the top layer when supported", () => {
    // jsdom has no popover API; Chrome does. A document of its own, because the
    // shared one was mounted by an earlier test: only a fresh document takes
    // the first-mount path rather than the reconnect.
    const doc = document.implementation.createHTMLDocument("first mount");
    const proto = HTMLElement.prototype as Partial<HTMLElement>;
    const show = vi.fn();
    proto.showPopover = show;
    try {
      const { host } = uiRoot(doc);
      expect(host.ownerDocument).toBe(doc);
      expect(host.parentNode).toBe(doc.documentElement);
      expect(host.getAttribute("popover")).toBe("manual");
      expect(show).toHaveBeenCalledTimes(1);
      expect(show.mock.contexts[0]).toBe(host);
    } finally {
      delete proto.showPopover;
    }
  });

  it("reconnects the same host after the page removes it", () => {
    // The HUD, overlay and editor keep the root they were built with, so a
    // second host would leave every one of them in a detached tree.
    const proto = HTMLElement.prototype as Partial<HTMLElement>;
    const show = vi.fn();
    proto.showPopover = show;
    try {
      const first = uiRoot();
      const shown = show.mock.calls.length;
      first.host.remove();

      const next = uiRoot();
      expect(next.host).toBe(first.host);
      expect(next.root).toBe(first.root);
      expect(first.host.isConnected).toBe(true);
      expect(first.host.parentNode).toBe(document.documentElement);
      expect(document.querySelectorAll("mt-ui")).toHaveLength(1);
      // Removing a popover hides it, so the reconnect has to show it again.
      expect(show).toHaveBeenCalledTimes(shown + 1);
      expect(show.mock.contexts.at(-1)).toBe(first.host);
    } finally {
      delete proto.showPopover;
    }
  });

  it("puts a host the page moved back on <html> and shows it again", () => {
    // A move is a removal and an insertion, so the popover is hidden even
    // though the host never stops being connected.
    const proto = HTMLElement.prototype as Partial<HTMLElement>;
    const show = vi.fn();
    proto.showPopover = show;
    try {
      const first = uiRoot();
      const shown = show.mock.calls.length;
      document.body.appendChild(first.host);
      expect(first.host.isConnected).toBe(true);

      const next = uiRoot();
      expect(next).toBe(first);
      expect(first.host.parentNode).toBe(document.documentElement);
      expect(document.querySelectorAll("mt-ui")).toHaveLength(1);
      expect(show).toHaveBeenCalledTimes(shown + 1);
      expect(show.mock.contexts.at(-1)).toBe(first.host);
    } finally {
      delete proto.showPopover;
    }
  });
});

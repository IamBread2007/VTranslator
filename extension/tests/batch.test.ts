import { describe, it, expect } from "vitest";
import { Batch, BatchOutcomes, newBatchId } from "../src/batch";

const CFG = { consentThreshold: 10, maxPages: 60 };

describe("newBatchId", () => {
  it("returns a distinct id per call", () => {
    const ids = new Set(Array.from({ length: 50 }, () => newBatchId()));
    expect(ids.size).toBe(50);
  });
});

describe("Batch", () => {
  it("admits the first 10 pages without asking", () => {
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) expect(b.admit(`p${i}`)).toEqual({ proceed: true, reason: "ok" });
    expect(b.accepted).toBe(10);
  });

  it("requires consent before the 11th unique page", () => {
    // The gate fires at dispatch time, so a lazy reader that reveals more pages
    // mid-batch cannot slip past a decision the user already made.
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    expect(b.admit("p10")).toEqual({ proceed: false, reason: "consent-required" });
    expect(b.accepted).toBe(10); // not counted, because it was not dispatched
  });

  it("counts a repeated URL once, so a remount cannot re-trip consent", () => {
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    expect(b.admit("p3")).toEqual({ proceed: true, reason: "ok" });
    expect(b.accepted).toBe(10);
  });

  it("requires consent repeatedly until it is granted", () => {
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    expect(b.admit("p10").reason).toBe("consent-required");
    expect(b.admit("p11").reason).toBe("consent-required");
  });

  it("proceeds for new pages once consent is granted", () => {
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    expect(b.admit("p10").reason).toBe("consent-required");
    b.grantConsent(10);
    expect(b.admit("p10")).toEqual({ proceed: true, reason: "ok" });
    expect(b.accepted).toBe(11);
  });

  it("asks again when the consented headroom runs out", () => {
    // Consent covers the pages the dialog actually showed. A lazy reader that
    // reveals more must re-ask rather than spend the user's money unwilled.
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    b.grantConsent(5);
    for (let i = 10; i < 15; i++) expect(b.admit(`p${i}`).proceed).toBe(true);
    expect(b.admit("p15")).toEqual({ proceed: false, reason: "consent-required" });
  });

  it("extends consent when the user approves another batch of pages", () => {
    // Regression: keeping only the maximum ever granted meant a second approval
    // of the same size added nothing, so a long chapter could never be finished
    // without the user confirming once and watching it stall at that number.
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);

    b.grantConsent(5);
    for (let i = 10; i < 15; i++) expect(b.admit(`p${i}`).proceed).toBe(true);

    b.grantConsent(5); // user approves five more, of the same size as before
    for (let i = 15; i < 20; i++) expect(b.admit(`p${i}`).proceed).toBe(true);

    expect(b.accepted).toBe(20);
    expect(b.admit("p20").reason).toBe("consent-required");
  });

  it("ignores a non-positive grant rather than shrinking the approval", () => {
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    b.grantConsent(5);
    b.grantConsent(0);
    b.grantConsent(-3);
    for (let i = 10; i < 15; i++) expect(b.admit(`p${i}`).proceed).toBe(true);
    expect(b.admit("p15").reason).toBe("consent-required");
  });

  it("starts the approval at the threshold and never above the cap", () => {
    const b = new Batch(CFG);
    expect(b.approvedLimit).toBe(10);
    b.grantConsent(10_000);
    // The cap is a separate gate; the approval is not allowed to raise it.
    expect(b.approvedLimit).toBe(10_010);
    expect(b.admit(`p${0}`).reason).toBe("ok");
    for (let i = 1; i < 60; i++) b.admit(`p${i}`);
    expect(b.admit("p60").reason).toBe("cap-reached");
  });

  it("caps granted consent so it cannot authorise past the cap", () => {
    const b = new Batch({ consentThreshold: 10, maxPages: 12 });
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    b.grantConsent(100);
    expect(b.admit("p10").proceed).toBe(true);
    expect(b.admit("p11").proceed).toBe(true);
    expect(b.admit("p12")).toEqual({ proceed: false, reason: "cap-reached" });
  });

  it("stops at the cap and never auto-dispatches beyond it", () => {
    // Review Focus #5: a 65-page chapter must stop at 60.
    const b = new Batch(CFG);
    b.grantConsent(1000);
    for (let i = 0; i < 65; i++) b.admit(`p${i}`);
    expect(b.accepted).toBe(60);
    expect(b.admit("p65")).toEqual({ proceed: false, reason: "cap-reached" });
  });

  it("reports the cap before the consent gate once the cap is lower", () => {
    // A user who sets a cap below the threshold must never be asked to confirm
    // work that is already forbidden.
    const b = new Batch({ consentThreshold: 60, maxPages: 10 });
    for (let i = 0; i < 10; i++) expect(b.admit(`p${i}`).proceed).toBe(true);
    expect(b.admit("p10")).toEqual({ proceed: false, reason: "cap-reached" });
  });

  it("gives a new batch a fresh identity so a restart cannot inherit the old cap", () => {
    const a = new Batch(CFG);
    a.grantConsent(1000);
    for (let i = 0; i < 60; i++) a.admit(`p${i}`);
    expect(a.admit("extra").reason).toBe("cap-reached");

    const b = new Batch(CFG);
    expect(b.admit("extra")).toEqual({ proceed: true, reason: "ok" });
    expect(b.id).not.toBe(a.id);
  });

  it("reports a new batch id after reset so late responses can be rejected", () => {
    const b = new Batch(CFG);
    const first = b.id;
    b.admit("p0");
    b.reset();
    expect(b.id).not.toBe(first);
    expect(b.accepted).toBe(0);
  });

  it("drops granted consent on reset so a restart must ask again", () => {
    const b = new Batch(CFG);
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    b.grantConsent(1000);
    b.reset();
    for (let i = 0; i < 10; i++) b.admit(`p${i}`);
    expect(b.admit("p10").reason).toBe("consent-required");
  });
});
describe("BatchOutcomes", () => {
  it("counts distinct pages independently", () => {
    const o = new BatchOutcomes();
    o.record("p1", "empty");
    o.record("p2", "done");
    expect([o.done, o.empty, o.error]).toEqual([1, 1, 0]);
  });

  it("cancels the previous outcome when an empty page is retried successfully", () => {
    // The HUD and ETA read these counters as settled work. Leaving the empty
    // count in place would claim a translated page still has no readable text.
    const o = new BatchOutcomes();
    o.record("p1", "empty");
    o.record("p1", "done");
    expect([o.done, o.empty, o.error]).toEqual([1, 0, 0]);
    expect(o.settled).toBe(1);
  });

  it("cancels an errored outcome when its retry succeeds", () => {
    const o = new BatchOutcomes();
    o.record("p1", "error");
    o.record("p1", "done");
    expect([o.done, o.empty, o.error]).toEqual([1, 0, 0]);
  });

  it("re-recording the same outcome does not double count", () => {
    const o = new BatchOutcomes();
    o.record("p1", "done");
    o.record("p1", "done");
    expect(o.done).toBe(1);
  });

  it("clear drops both the counts and the per-URL history", () => {
    const o = new BatchOutcomes();
    o.record("p1", "empty");
    o.clear();
    expect([o.done, o.empty, o.error, o.settled]).toEqual([0, 0, 0, 0]);
    // A fresh batch must count p1 again rather than cancel a stale entry.
    o.record("p1", "done");
    expect([o.done, o.empty]).toEqual([1, 0]);
  });
});

describe("Batch pre-flight", () => {
  it("asks before the first paid request when initial discovery exceeds the limit", () => {
    // 33 pages found up front with a threshold of 10 must be confirmed before
    // page 1, not after ten pages have already been paid for.
    const b = new Batch(CFG);
    expect(b.needsConsent(33)).toBe(true);
    expect(b.accepted).toBe(0);

    b.grantConsent(23); // user approved exactly the 33 that were found
    expect(b.needsConsent(33)).toBe(false);
    expect(b.admit("p0")).toEqual({ proceed: true, reason: "ok" });
  });

  it("does not ask when discovery is exactly at the threshold", () => {
    expect(new Batch(CFG).needsConsent(10)).toBe(false);
  });

it("does not ask for a short chapter, and leaves late pages to the dispatch gate", () => {
    // A short strip needs no dialog. The automatic allowance still covers the
    // first 10 pages; only once that is spent does a lazily revealed page trip
    // the dispatch gate.
    const b = new Batch(CFG);
    expect(b.needsConsent(4)).toBe(false);
    for (let i = 0; i < 10; i++) expect(b.admit(`p${i}`).proceed).toBe(true);
    expect(b.admit("p10").reason).toBe("consent-required");
  });

  it("still asks at pre-flight for a lazy reader that already exceeds the limit", () => {
    // Lazily mounted is not a reason to skip the prompt when the pages are
    // already known: the user is still about to pay for 40 of them.
    const b = new Batch(CFG);
    expect(b.needsConsent(40)).toBe(true);
  });
});

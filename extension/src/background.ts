// MV3 service worker: resilient image fetch + server bridge + context menu.
import { buildRefererRule, allocRuleId, releaseRuleId } from "./referer";
import { blobToB64, patchInpaintedCrop, renderPage } from "./render";
import { loadSettings } from "./settings";
import type { ProviderSettings, Settings } from "./settings";
import type {
  AddressEntry,
  Block,
  CropTranslateOptions,
  CropTranslateResponse,
  GlossaryEntry,
  ImageBytes,
  LlmOptions,
  SourceLang,
  TranslateOptions,
  TranslateResponse,
} from "./types";

interface TranslateRequest {
  type: "translate";
  url: string;
  pageUrl: string;
  prevContext: string[];
  glossary?: GlossaryEntry[];
  addressRules?: AddressEntry[];
  /** Identifies the run that requested this page, so Stop can target it. */
  batchId: string;
  /**
   * Page bytes the content script read itself. Present for page-scoped `blob:`
   * URLs, which this worker cannot fetch; absent for ordinary http(s) pages,
   * which keep the existing fetch path.
   */
  imageData?: ImageBytes;
}

/** Re-translate only a dragged region of an already translated page. */
interface TranslateCropRequest {
  type: "translate-crop";
  url: string;
  pageUrl: string;
  cropBox: Block["box"];
  prevContext: string[];
  glossary?: GlossaryEntry[];
  addressRules?: AddressEntry[];
  batchId: string;
  imageData?: ImageBytes;
}

/** Composite the crop's translated blocks into the full page in the worker. */
interface PatchRenderRequest {
  type: "patch-render";
  inpaintedB64: string;
  cropBox: Block["box"];
  cropInpaintedB64: string;
  blocks: Block[];
}

/**
 * Ask the worker to abandon an in-flight request.
 *
 * `tabId` is explicit because the stop may be raised from a context menu or a
 * command, where there is no `sender.tab`. When it is omitted the batch is
 * stopped in every tab, which is correct because batch ids are unique per run.
 */
interface StopRequest {
  type: "mt-stop";
  batchId: string;
  tabId?: number;
}

/**
 * The content script mirroring its counts onto this tab's toolbar badge.
 * `badge` is already the rendered text+color pair from hudstate.badgeFor, so
 * this worker never re-derives wording — one module owns the clamp and the
 * colors, the other only forwards them.
 */
interface ProgressRequest {
  type: "mt-progress";
  badge: { text: string; color: string };
}

/**
 * Composite a page in the worker's realm.
 *
 * The document's CSP decides whether its content-script world may compile
 * wasm, and strict reader sites do not allow it. Carrying the server's
 * `inpainted_png` through unchanged and drawing here removes the page policy
 * from the render path; the reply is the finished PNG plus the same overflow
 * pairs the in-page compositor used to report.
 */
interface RenderRequest {
  type: "render";
  inpaintedB64: string;
  blocks: Block[];
}

type IncomingMessage =
  | TranslateRequest
  | TranslateCropRequest
  | PatchRenderRequest
  | ProgressRequest
  | StopRequest
  | RenderRequest;

type Step = "fetch" | "server" | "stopped";

const SERVER_TIMEOUT_MS = 120_000;

class StepError extends Error {
  constructor(
    message: string,
    readonly step: Step,
  ) {
    super(message);
  }
}

/**
 * The request was abandoned because the user pressed Stop, not because anything
 * failed. Reporting it as a server error would show a red "trang lỗi" count for
 * a page the user deliberately cancelled.
 */
class StoppedError extends StepError {
  constructor() {
    super("Đã dừng theo yêu cầu", "stopped");
  }
}

function isImageMime(type: string): boolean {
  return type.startsWith("image/") || type === "" || type === "application/octet-stream";
}

/**
 * Decode base64 bytes relayed by the content script.
 *
 * Any failure here is a transport problem, not a server one: the page could not
 * hand over a usable bitmap.
 */
function relayedImage(data: ImageBytes): Blob {
  let binary: string;
  try {
    binary = atob(data.b64);
  } catch {
    throw new StepError("Ảnh chuyển từ trang bị lỗi (base64)", "fetch");
  }
  if (binary.length === 0) throw new StepError("Ảnh chuyển từ trang bị rỗng", "fetch");
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return new Blob([bytes], { type: data.mime });
}

/**
 * Decode the inpainted PNG a render request carries.
 *
 * Same shape as `relayedImage`, but the mime is fixed: the only bitmap this op
 * receives is the server's PNG, and trusting a caller-supplied label would let
 * a relay bug masquerade as a different format.
 */
function inpaintedPng(b64: string): Blob {
  let binary: string;
  try {
    binary = atob(b64);
  } catch {
    throw new Error("Ảnh nền bị lỗi (base64)");
  }
  if (binary.length === 0) throw new Error("Ảnh nền bị rỗng");
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return new Blob([bytes], { type: "image/png" });
}

function extensionInitiatorDomain(): string | undefined {
  try {
    return new URL(chrome.runtime.getURL("manifest.json")).hostname;
  } catch {
    return undefined; // older runtimes with unusual extension URIs
  }
}

const fetchInFlight = new Map<string, Promise<Blob>>();

function rejectOnStop(stop: AbortSignal): Promise<never> {
  return new Promise((_resolve, reject) => {
    if (stop.aborted) {
      reject(new StoppedError());
      return;
    }
    stop.addEventListener("abort", () => reject(new StoppedError()), { once: true });
  });
}

async function fetchImage(
  url: string,
  pageUrl: string,
  stop?: AbortSignal,
): Promise<Blob> {
  const doFetch = async (): Promise<Blob> => {
    let resp = await fetch(url, { credentials: "include" });
    if (resp.status === 401 || resp.status === 403) {
      // Hotlink protection: replay once with the reader page as Referer.
      const id = allocRuleId();
      const rule = buildRefererRule(id, url, pageUrl, {
        initiatorDomain: extensionInitiatorDomain(),
      });
      try {
        await chrome.declarativeNetRequest.updateSessionRules({
          removeRuleIds: [id],
          addRules: [rule],
        });
        resp = await fetch(url, { credentials: "include" });
      } finally {
        await chrome.declarativeNetRequest
          .updateSessionRules({ removeRuleIds: [id] })
          .catch(() => undefined);
        releaseRuleId(id);
      }
    }
    if (!resp.ok) throw new StepError(`Không tải được ảnh (HTTP ${resp.status})`, "fetch");
    const blob = await resp.blob();
    if (!isImageMime(blob.type) || blob.size === 0) {
      // Do not forward an HTML error page or empty body to the server.
      throw new StepError("Ảnh tải về không hợp lệ (không phải image/png|jpeg)", "fetch");
    }
    return blob;
  };

  // Tabs translating the same URL share the network fetch only; translation
  // per-call context stays separate (ordering lives in the content script).
  const existing = fetchInFlight.get(url);
  const job = existing ?? doFetch();
  if (!existing) {
    fetchInFlight.set(url, job);
    void job.finally(() => fetchInFlight.delete(url));
  }
  // Racing rather than aborting is deliberate: the shared promise belongs to
  // every tab using that URL, so cancelling one tab's download would destroy a
  // result another tab is still waiting for. The stopped tab stops waiting.
  if (!stop) return job;
  return Promise.race([job, rejectOnStop(stop)]);
}

/**
 * Live requests, keyed by `${tabId}:${batchId}`.
 *
 * Stop is scoped to both halves because one tab can run a batch while another
 * runs a different one, and stopping "the" batch without a tab would take down
 * work the user did not ask to cancel.
 */
const inFlight = new Map<string, AbortController>();

function flightKey(tabId: number | undefined, batchId: string | undefined): string | null {
  if (tabId === undefined || !batchId) return null;
  return `${tabId}:${batchId}`;
}

/** Abort matching requests and forget them. Returns how many were cancelled. */
function abortBatch(batchId: string, tabId?: number): number {
  let cancelled = 0;
  for (const [key, ac] of [...inFlight]) {
    const [keyTab, keyBatch] = key.split(":");
    if (keyBatch !== batchId) continue;
    if (tabId !== undefined && Number(keyTab) !== tabId) continue;
    inFlight.delete(key);
    ac.abort();
    cancelled += 1;
  }
  return cancelled;
}

function toLlmOptions(profile: ProviderSettings): LlmOptions {
  return {
    kind: profile.kind,
    base_url: profile.baseUrl.trim(),
    api_key: profile.apiKey,
    model: profile.model.trim(),
    vision: profile.vision,
  };
}

/** Google needs no URL/model; an OpenAI-compatible profile needs both. */
function isUsableProfile(profile: ProviderSettings): boolean {
  return profile.kind === "google" || Boolean(profile.baseUrl.trim() && profile.model.trim());
}

function buildTranslateOptions(
  msg: Pick<TranslateRequest, "prevContext" | "glossary" | "addressRules">,
  settings: Settings | null,
): TranslateOptions {
  // An OpenAI-compatible profile is usable only when both required fields
  // survive trimming; sending half a profile would override the server's .env
  // fallback with values that cannot work. Google needs neither.
  const kind = settings?.provider.kind ?? "openai";
  const baseUrl = settings?.provider.baseUrl.trim() ?? "";
  const model = settings?.provider.model.trim() ?? "";
  const llm: LlmOptions | undefined =
    kind === "google" || (baseUrl && model)
      ? {
          kind,
          base_url: baseUrl,
          api_key: settings?.provider.apiKey ?? "",
          model,
          vision: settings?.provider.vision ?? true,
        }
      : undefined;
  const llmFallbacks = (settings?.fallbackProviders ?? [])
    .filter(isUsableProfile)
    .map(toLlmOptions);
  return {
    source_lang: (settings?.sourceLang ?? "auto") as SourceLang,
    target_lang: settings?.targetLang ?? "vi",
    prev_context: msg.prevContext,
    ...(msg.glossary ? { glossary: msg.glossary } : {}),
    ...(msg.addressRules ? { address_rules: msg.addressRules } : {}),
    ...(llm ? { llm } : {}),
    ...(llmFallbacks.length ? { llm_fallbacks: llmFallbacks } : {}),
    llm_strategy: settings?.providerStrategy ?? "failover",
  };
}

async function callServer(
  image: Blob,
  options: TranslateOptions,
  stop?: AbortSignal,
): Promise<TranslateResponse> {
  return postToServer<TranslateResponse>("/translate", image, options, stop);
}

async function callCropServer(
  image: Blob,
  options: CropTranslateOptions,
  stop?: AbortSignal,
): Promise<CropTranslateResponse> {
  return postToServer<CropTranslateResponse>("/translate-crop", image, options, stop);
}

async function postToServer<T>(
  path: string,
  image: Blob,
  options: TranslateOptions | CropTranslateOptions,
  stop?: AbortSignal,
): Promise<T> {
  // The relay path has no fetch to race against Stop, so an already-aborted
  // batch must be rejected here or it would still spend a server request.
  if (stop?.aborted) throw new StoppedError();
  const settings = await loadSettings();
  // The settings read is an await before the abort listener exists: a Stop that
  // lands during it must not fall through to the request.
  if (stop?.aborted) throw new StoppedError();
  const form = new FormData();
  // Preserve the relayed/fetched type: a PNG re-labelled as JPEG is still
  // readable by the server, but the label should not contradict the bytes.
  form.append("image", new Blob([image], { type: image.type || "image/jpeg" }), "page.jpg");
  form.append("options", JSON.stringify(options));

  const ac = new AbortController();
  // The timeout and the user's Stop share one controller: whichever fires first
  // cancels the fetch, and the reason is read back below so the two are not
  // reported as the same failure.
  const onStop = () => ac.abort();
  stop?.addEventListener("abort", onStop, { once: true });
  const timer = setTimeout(() => ac.abort(), SERVER_TIMEOUT_MS);
  let resp: Response;
  try {
    resp = await fetch(`${settings.serverUrl.replace(/\/$/, "")}${path}`, {
      method: "POST",
      body: form,
      signal: ac.signal,
    });
  } catch {
    clearTimeout(timer);
    stop?.removeEventListener("abort", onStop);
    if (stop?.aborted) throw new StoppedError();
    if (ac.signal.aborted) throw new StepError("Đã hết thời gian 120s - thử lại", "server");
    throw new StepError("Server local chưa chạy (python -m mt)", "server");
  }
  clearTimeout(timer);
  stop?.removeEventListener("abort", onStop);

  if (resp.status === 413) throw new StepError("Ảnh quá lớn", "server");
  if (!resp.ok) {
    const detail = await resp.json().catch(() => null);
    throw new StepError(
      (detail && typeof detail.detail === "string" && detail.detail) ||
        `Server lỗi (HTTP ${resp.status})`,
      "server",
    );
  }
  return (await resp.json()) as T;
}

chrome.runtime.onMessage.addListener((msg: IncomingMessage, sender, sendResponse) => {
  if (msg.type === "mt-progress") {
    const tabId = sender.tab?.id;
    if (tabId !== undefined) {
      void chrome.action.setBadgeText({ tabId, text: msg.badge.text });
      void chrome.action.setBadgeBackgroundColor({ tabId, color: msg.badge.color });
    }
    return undefined;
  }
  if (msg.type === "mt-stop") {
    // No tab means "this batch anywhere"; a batch id is unique per run, so that
    // is unambiguous even though it is broader than a tab-scoped stop.
    const cancelled = abortBatch(msg.batchId, msg.tabId ?? sender.tab?.id);
    sendResponse({ cancelled });
    return undefined;
  }
  if (msg.type === "render") {
    // The canvas/wasm work is async; keep the response channel open and turn
    // every failure into `{ error }`, including a wasm compile refusal, so the
    // page can show the reason instead of "message port closed".
    void (async () => {
      try {
        const overflows: [number, number][] = [];
        const blob = await renderPage(inpaintedPng(msg.inpaintedB64), msg.blocks, {
          onOverflow: (id, minPx) => overflows.push([id, minPx]),
        });
        sendResponse({ b64: await blobToB64(blob), overflows });
      } catch (err) {
        sendResponse({ error: err instanceof Error ? err.message : String(err) });
      }
    })();
    return true;
  }
  if (msg.type === "patch-render") {
    void (async () => {
      try {
        const patched = await patchInpaintedCrop(
          inpaintedPng(msg.inpaintedB64),
          msg.cropBox,
          inpaintedPng(msg.cropInpaintedB64),
        );
        const overflows: [number, number][] = [];
        const rendered = await renderPage(patched, msg.blocks, {
          onOverflow: (id, minPx) => overflows.push([id, minPx]),
        });
        sendResponse({
          b64: await blobToB64(rendered),
          inpaintedB64: await blobToB64(patched),
          overflows,
        });
      } catch (err) {
        sendResponse({ error: err instanceof Error ? err.message : String(err) });
      }
    })();
    return true;
  }
  if (msg.type !== "translate" && msg.type !== "translate-crop") return undefined;
  const key = flightKey(sender.tab?.id, msg.batchId);
  // One controller per tab+batch, reused across the pages of that run so a Stop
  // arriving between two pages still cancels the one that is about to start.
  const ac = key !== null ? (inFlight.get(key) ?? new AbortController()) : undefined;
  if (key !== null && ac !== undefined) inFlight.set(key, ac);
  void (async () => {
    try {
      const settings = await loadSettings().catch(() => null);
      // Relayed bytes skip fetchImage entirely: the content script already read
      // the page-scoped blob URL in the only context where it resolves.
      const image = msg.imageData
        ? relayedImage(msg.imageData)
        : await fetchImage(msg.url, msg.pageUrl, ac?.signal);
      const options = buildTranslateOptions(msg, settings);
      const resp =
        msg.type === "translate-crop"
          ? await callCropServer(image, { ...options, crop_box: msg.cropBox }, ac?.signal)
          : await callServer(image, options, ac?.signal);
      sendResponse(resp);
    } catch (err) {
      sendResponse({
        error: err instanceof Error ? err.message : String(err),
        step: err instanceof StepError ? err.step : "server",
      });
    } finally {
      if (key !== null && inFlight.get(key) === ac) inFlight.delete(key);
    }
  })();
  // sendResponse must stay pending until callServer settles; answering early
  // lets Chrome stop the worker 30 s into a slow fetch, and Playwright keeps the
  // worker alive, so the suite cannot catch it.
  return true; // async response
});

const MENU_ID = "mt-translate-image";

/**
 * Register the right-click entry, tolerating a menu that already exists.
 *
 * Service workers restart freely and `onInstalled` fires for install, update
 * and chrome_update, so this routinely runs against a profile that already has
 * the item: menus outlive the worker that created them. `removeAll` is
 * asynchronous, so a bare `create` can still land on a surviving id and fail
 * with "Cannot create item with duplicate id".
 *
 * The callback is not optional: an API call that sets `lastError` without
 * reading it is reported by Chrome as an unchecked runtime error, which is
 * noise the user cannot act on and which would otherwise hide real failures.
 */
function registerContextMenu(): void {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create(
      { id: MENU_ID, title: "Dịch ảnh này", contexts: ["image"] },
      () => {
        const err = chrome.runtime.lastError;
        // A duplicate means the item is already present, which is the desired
        // end state: report it and move on rather than failing the listener.
        if (err) console.warn(`MT context menu: ${err.message}`);
      },
    );
  });
}

chrome.runtime.onInstalled.addListener(registerContextMenu);

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId !== MENU_ID || !info.srcUrl || !tab?.id) return;
  // Enqueue in the content script; never bypass the sequential queue.
  chrome.tabs
    .sendMessage(tab.id, { type: "mt-translate-url", url: info.srcUrl })
    .catch(() => undefined);
});

// Alt+T is registered as a browser command, so the page never sees the
// keydown; forward it to the active tab instead.
chrome.commands.onCommand.addListener((command) => {
  if (command === "translate-page") {
    void chrome.tabs.query({ active: true, currentWindow: true }).then((tabs) => {
      const id = tabs[0]?.id;
      if (id !== undefined) {
        void chrome.tabs.sendMessage(id, { type: "mt-enqueue-nearby" }).catch(() => undefined);
      }
    });
    return;
  }
  if (command === "stop-page") {
    // Forwarded to the tab rather than acted on here: only the page knows which
    // batch is running, and the worker owns the request it needs to cancel.
    void chrome.tabs.query({ active: true, currentWindow: true }).then((tabs) => {
      const id = tabs[0]?.id;
      if (id !== undefined) {
        void chrome.tabs.sendMessage(id, { type: "mt-stop-batch" }).catch(() => undefined);
      }
    });
  }
});

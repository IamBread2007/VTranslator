import { loadSettings, saveSettings, DEFAULTS } from "./settings";
import type { ProviderSettings, Settings } from "./settings";
import {
  MODE_EXAMPLES,
  READER_MODES,
  normalizeHost,
  normalizeMode,
  type ReaderMode,
} from "./sites";

const $ = <T extends HTMLElement>(id: string) =>
  document.getElementById(id) as T;

const status = $<HTMLDivElement>("status");

/** What the user sees for each mode, rather than the internal slug. */
const MODE_LABELS: Record<ReaderMode, string> = {
  auto: "Tự động (chỉ ảnh gần màn hình)",
  "vertical-scroll": "Cuộn dọc — một cột dài",
  paged: "Lật trang — bấm sang trang sau",
  "horizontal-slide": "Lướt ngang — như lật sách",
};

/** Kept in module scope so the add-form edits the same record the list renders. */
let modes: Record<string, ReaderMode> = {};

/**
 * Settings once the asynchronous load resolves, or null while it is in flight.
 * A Save arriving during that window must wait for the same load instead of
 * writing defaults over what is already stored.
 */
let loaded: Settings | null = null;
let loading: Promise<Settings> | null = null;

function loadOnce(): Promise<Settings> {
  loading ??= loadSettings();
  return loading;
}

/**
 * Every settings write runs through this chain. Each write is a
 * read-modify-write, so two forms saving at once would otherwise read the same
 * base and the later one would drop the earlier one's fields.
 */
let saveQueue: Promise<unknown> = Promise.resolve();

function queueSave<T>(task: () => Promise<T>): Promise<T> {
  // Start after the previous write settles either way: one failed save must
  // not stop the saves queued behind it.
  const run = saveQueue.then(task);
  saveQueue = run.catch(() => undefined);
  return run;
}

/**
 * Merge a patch over the settings stored right now, then write the result.
 *
 * Must run inside `queueSave`: reading storage here, rather than reusing the
 * snapshot taken when the page opened, is what keeps a later form from rolling
 * back an earlier form's fields.
 */
async function mergeSave(patch: (fresh: Settings) => Settings): Promise<void> {
  const next = patch(await loadSettings());
  await saveSettings(next);
  loaded = next;
}

/**
 * Fields the user has already edited while stored settings were loading.
 *
 * `init()` fills the form from storage after an await, so without this a fast
 * typist (or a test filling the form) would see their input replaced by the
 * old value a moment later. Input events are captured at the document so the
 * guard exists before init runs.
 */
const touched = new Set<HTMLElement>();

// Checkboxes only emit `change`, and some browsers coalesce their `input`, so
// both are captured; the guard must cover the vision box as well.
document.addEventListener(
  "input",
  (e) => {
    if (e.target instanceof HTMLElement) touched.add(e.target);
  },
  true,
);
document.addEventListener(
  "change",
  (e) => {
    if (e.target instanceof HTMLElement) touched.add(e.target);
  },
  true,
);

function setInitial(id: string, value: string): void {
  const el = $<HTMLInputElement | HTMLSelectElement>(id);
  if (!touched.has(el)) el.value = value;
}

function setInitialChecked(id: string, value: boolean): void {
  const el = $<HTMLInputElement>(id);
  if (!touched.has(el)) el.checked = value;
}

function show(msg: string, ok: boolean): void {
  status.textContent = msg;
  status.className = ok ? "ok" : "err";
}

const providerForm = $<HTMLFormElement>("providerForm");
const providerBaseUrl = $<HTMLInputElement>("providerBaseUrl");
const providerApiKey = $<HTMLInputElement>("providerApiKey");
const providerModel = $<HTMLInputElement>("providerModel");
const providerVision = $<HTMLInputElement>("providerVision");
const providerKind = $<HTMLSelectElement>("providerKind");
const providerSave = $<HTMLButtonElement>("providerSave");
const providerSummary = $<HTMLDivElement>("providerErrorSummary");
const providerApiKeyRow = $<HTMLDivElement>("providerApiKeyRow");
const providerGoogleNote = $<HTMLDivElement>("providerGoogleNote");
const providerPrivacy = $<HTMLSpanElement>("providerPrivacy");
const toggleApiKey = $<HTMLButtonElement>("toggleApiKey");
const preferencesForm = $<HTMLFormElement>("preferencesForm");

const SECTIONS = ["connections", "preferences", "readers"] as const;
type SectionName = (typeof SECTIONS)[number];

function sectionFromHash(): SectionName | null {
  const value = window.location.hash.replace(/^#/, "");
  return (SECTIONS as readonly string[]).includes(value)
    ? (value as SectionName)
    : null;
}

/** A revealed key goes back behind dots whenever its panel is left. */
function maskApiKey(): void {
  providerApiKey.type = "password";
  toggleApiKey.setAttribute("aria-pressed", "false");
  toggleApiKey.setAttribute("aria-label", "Hiện API key");
  toggleApiKey.title = "Hiện API key";
}

function showSection(name: SectionName, updateHash = false): void {
  for (const section of SECTIONS) {
    $<HTMLElement>(section).hidden = section !== name;
  }
  for (const button of document.querySelectorAll<HTMLButtonElement>(
    ".moon-nav[data-section]",
  )) {
    button.setAttribute(
      "aria-pressed",
      String(button.dataset.section === name),
    );
  }
  maskApiKey();
  if (updateHash && window.location.hash !== `#${name}`) {
    window.history.replaceState(null, "", `#${name}`);
  }
}


interface Field {
  input: HTMLInputElement;
  error: HTMLParagraphElement;
  /** Used as the summary link text, so it must name the field the user sees. */
  label: string;
}

const PROVIDER_FIELDS: Record<"baseUrl" | "model", Field> = {
  baseUrl: {
    input: providerBaseUrl,
    error: $<HTMLParagraphElement>("providerBaseUrlError"),
    label: "API base URL",
  },
  model: {
    input: providerModel,
    error: $<HTMLParagraphElement>("providerModelError"),
    label: "Model",
  },
};

/** Empty means valid; otherwise a sentence shown next to the field. */
function baseUrlProblem(value: string): string {
  const raw = value.trim();
  if (!raw) return "Nhập API base URL (ví dụ http://127.0.0.1:8080/v1).";
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return "URL không hợp lệ.";
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    return "URL phải bắt đầu bằng http:// hoặc https://.";
  }
  return "";
}

function modelProblem(value: string): string {
  return value.trim() ? "" : "Nhập tên model.";
}

function setFieldError(field: Field, message: string): void {
  field.error.textContent = message;
  field.error.hidden = !message;
  if (message) field.input.setAttribute("aria-invalid", "true");
  else field.input.removeAttribute("aria-invalid");

  // Keep the hint id, swap only the error id, so a screen reader still hears
  // the example/helper text alongside the specific failure.
  const ids = (field.input.getAttribute("aria-describedby") ?? "")
    .split(/\s+/)
    .filter((id) => id && id !== field.error.id);
  if (message) ids.push(field.error.id);
  field.input.setAttribute("aria-describedby", ids.join(" "));
}

function renderProviderSummary(invalid: Field[]): void {
  const list = providerSummary.querySelector("ul");
  if (!list) return;
  list.replaceChildren(
    ...invalid.map((field) => {
      const li = document.createElement("li");
      const link = document.createElement("a");
      link.href = `#${field.input.id}`;
      link.textContent = field.label;
      link.addEventListener("click", (e) => {
        e.preventDefault();
        field.input.focus();
      });
      li.appendChild(link);
      return li;
    }),
  );
  providerSummary.hidden = false;
  providerSummary.focus();
}

/** Applies inline errors for every provider field and returns the invalid ones. */
function validateProvider(): Field[] {
  // Google owns its endpoint, so URL and model are neither shown nor required.
  if (providerKind.value === "google") {
    for (const field of Object.values(PROVIDER_FIELDS)) setFieldError(field, "");
    providerSummary.hidden = true;
    return [];
  }
  const problems = {
    baseUrl: baseUrlProblem(providerBaseUrl.value),
    model: modelProblem(providerModel.value),
  };
  const invalid: Field[] = [];
  for (const key of ["baseUrl", "model"] as const) {
    const field = PROVIDER_FIELDS[key];
    setFieldError(field, problems[key]);
    if (problems[key]) invalid.push(field);
  }
  if (invalid.length) renderProviderSummary(invalid);
  else providerSummary.hidden = true;
  return invalid;
}

function providerFromForm(): ProviderSettings {
  return {
    kind: providerKind.value === "google" ? "google" : "openai",
    baseUrl: providerBaseUrl.value.trim().replace(/\/+$/, ""),
    apiKey: providerApiKey.value,
    model: providerModel.value.trim(),
    vision: providerVision.checked,
  };
}

/** Guards against a second submit arriving while the first is still saving. */
let savingProvider = false;

async function saveProvider(): Promise<void> {
  // Both checks run before the first await: the button must go disabled while
  // the load is still in flight, otherwise a fast double submit starts twice.
  if (savingProvider || validateProvider().length) return;
  savingProvider = true;

  const label = providerSave.textContent;
  providerSave.disabled = true;
  providerSave.textContent = "Đang lưu…";
  // Snapshot the form at submit time, then merge it over fresh storage in the
  // queue so a provider save cannot drop another form's newer values.
  const provider = providerFromForm();
  try {
    await queueSave(() => mergeSave((fresh) => ({ ...fresh, provider })));
    show("Đã lưu nhà cung cấp", true);
  } catch (err) {
    // Covers a rejected initial load as well as a failed write.
    show(`Lưu thất bại: ${String(err)}`, false);
  } finally {
    savingProvider = false;
    providerSave.disabled = false;
    providerSave.textContent = label;
  }
}

/** Google needs no URL, model, key or vision, so those rows disappear with it. */
function applyProviderKind(): void {
  const google = providerKind.value === "google";
  for (const id of [
    "providerBaseUrlRow",
    "providerModelRow",
    "providerVisionRow",
  ]) {
    $<HTMLDivElement>(id).hidden = google;
  }
  providerApiKeyRow.hidden = google;
  providerGoogleNote.hidden = !google;
  providerPrivacy.innerHTML = google
    ? "Áp dụng từ lần dịch tiếp theo."
    : "Key chỉ lưu trên máy này.<br>Không đồng bộ qua Google.";
  if (google) maskApiKey();
}

for (const field of Object.values(PROVIDER_FIELDS)) {
  field.input.addEventListener("blur", (e) => {
    // A pointer click on Save focuses the button on mousedown, firing this blur
    // before mouseup. Writing an inline error now would grow the form and move
    // the button out from under the cursor, so the click never lands and no
    // submit runs. Submit validates every field synchronously instead.
    if (e.relatedTarget === providerSave) return;
    if (providerKind.value === "google") return;
    const problem =
      field === PROVIDER_FIELDS.baseUrl
        ? baseUrlProblem(field.input.value)
        : modelProblem(field.input.value);
    setFieldError(field, problem);
  });
}

// Bound synchronously so a submit before `init()` resolves still validates and
// joins the in-flight load instead of navigating away.
providerForm.addEventListener("submit", (e) => {
  e.preventDefault();
  void saveProvider();
});

providerKind.addEventListener("change", () => {
  applyProviderKind();
  validateProvider();
});

toggleApiKey.addEventListener("click", () => {
  const reveal = providerApiKey.type === "password";
  providerApiKey.type = reveal ? "text" : "password";
  toggleApiKey.setAttribute("aria-pressed", String(reveal));
  const label = reveal ? "Ẩn API key" : "Hiện API key";
  toggleApiKey.setAttribute("aria-label", label);
  toggleApiKey.title = label;
});

for (const button of document.querySelectorAll<HTMLButtonElement>(
  ".moon-nav[data-section]",
)) {
  button.addEventListener("click", () => {
    const section = button.dataset.section;
    if ((SECTIONS as readonly string[]).includes(section ?? "")) {
      showSection(section as SectionName, true);
    }
  });
}

// The page opens on the hash when it names a section, otherwise on the first
// one. A later hashchange follows links without resetting the page.
showSection(sectionFromHash() ?? "connections");
window.addEventListener("hashchange", () => {
  const section = sectionFromHash();
  if (section) showSection(section);
});

/** An emptied or malformed number box must not become NaN in stored settings. */
function intField(id: string, fallback: number): number {
  const n = Number.parseInt($<HTMLInputElement>(id).value, 10);
  return Number.isFinite(n) ? n : fallback;
}

function serverUrlFromForm(): string {
  return $<HTMLInputElement>("serverUrl").value.replace(/\/+$/, "");
}

/** Preferences own only these fields; provider and URL keep their own writes. */
function preferencesToSettings(s: Settings): Settings {
  return {
    ...s,
    sourceLang: $<HTMLSelectElement>("sourceLang")
      .value as Settings["sourceLang"],
    consentThreshold: intField("consentThreshold", DEFAULTS.consentThreshold),
    maxPages: intField("maxPages", DEFAULTS.maxPages),
  };
}

function renderModes(): void {
  const list = $<HTMLUListElement>("modes");
  const hosts = Object.keys(modes).sort();
  $<HTMLDivElement>("emptySites").hidden = hosts.length > 0;
  list.replaceChildren(
    ...hosts.map((host) => {
      const li = document.createElement("li");

      const name = document.createElement("span");
      name.className = "host";
      name.textContent = host;

      const select = document.createElement("select");
      for (const mode of READER_MODES) {
        const opt = document.createElement("option");
        opt.value = mode;
        opt.textContent = MODE_LABELS[mode];
        select.appendChild(opt);
      }
      select.value = modes[host];
      select.addEventListener("change", () => {
        modes[host] = normalizeMode(select.value);
        void persistModes("Đã lưu");
      });

      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Xoá";
      remove.addEventListener("click", () => {
        delete modes[host];
        renderModes();
        void persistModes("Đã lưu");
      });

      const examples = document.createElement("span");
      examples.className = "examples";
      examples.textContent = MODE_EXAMPLES[modes[host]].join(", ");

      li.append(name, select, remove, examples);
      return li;
    }),
  );
}

async function persistModes(msg: string): Promise<void> {
  // Snapshot at the call site: the list can be edited again before this write
  // reaches the front of the queue.
  const snapshot = { ...modes };
  try {
    await queueSave(() =>
      mergeSave((fresh) => ({ ...fresh, readerModes: snapshot })),
    );
    show(msg, true);
  } catch (err) {
    show(`Lưu thất bại: ${String(err)}`, false);
  }
}

async function checkConnection(): Promise<void> {
  const base = serverUrlFromForm();
  try {
    const url = new URL(base);
    if (url.protocol !== "http:" && url.protocol !== "https:") throw new Error();
  } catch {
    show("URL server local chưa hợp lệ", false);
    return;
  }
  try {
    const health = await fetch(`${base}/health`, { signal: AbortSignal.timeout(5000) });
    if (health.ok) {
      show("Server local đã chạy", true);
    } else {
      show("Server chạy nhưng trả về lỗi", false);
    }
  } catch {
    show("Server local chưa chạy", false);
  }
}

function initAddForm(): void {
  const select = $<HTMLSelectElement>("newMode");
  // `auto` is offered so a host can be listed explicitly, but it is the default
  // for everything and is dropped on save; the list only shows real choices.
  for (const mode of READER_MODES) {
    const opt = document.createElement("option");
    opt.value = mode;
    opt.textContent = MODE_LABELS[mode];
    select.appendChild(opt);
  }
  select.value = "paged";

  $<HTMLButtonElement>("addMode").addEventListener("click", () => {
    const host = normalizeHost($<HTMLInputElement>("newHost").value);
    if (!host) {
      show("Nhập tên trang trước", false);
      return;
    }
    modes[host] = normalizeMode(select.value);
    $<HTMLInputElement>("newHost").value = "";
    renderModes();
    void persistModes("Đã lưu");
  });

  $<HTMLButtonElement>("resetModes").addEventListener("click", () => {
    modes = {};
    renderModes();
    void persistModes("Đã lưu");
  });
}

async function init(): Promise<void> {
  const s = await loadOnce();
  loaded = s;
  setInitial("serverUrl", s.serverUrl);
  setInitial("sourceLang", s.sourceLang);
  setInitial(
    "targetLang",
    s.targetLang === "vi" ? "Tiếng Việt (vi)" : s.targetLang,
  );
  setInitial("consentThreshold", String(s.consentThreshold));
  setInitial("maxPages", String(s.maxPages));
  setInitial("providerKind", s.provider.kind);
  applyProviderKind();
  setInitial("providerBaseUrl", s.provider.baseUrl);
  // The key is prefilled only into its own password input, never echoed.
  setInitial("providerApiKey", s.provider.apiKey);
  setInitial("providerModel", s.provider.model);
  setInitialChecked("providerVision", s.provider.vision);
  modes = s.readerModes;
  renderModes();
  initAddForm();

  $<HTMLButtonElement>("check").addEventListener("click", () => {
    void checkConnection();
  });
  $<HTMLFormElement>("modesForm").addEventListener("submit", (e) => e.preventDefault());
}

// Bound synchronously: a Save clicked before `init()` finishes loading must
// still be handled here, not trigger a native form navigation. It joins the
// in-flight load so reader modes are present rather than empty.
$<HTMLFormElement>("form").addEventListener("submit", (e) => {
  e.preventDefault();
  void (async () => {
    try {
      // Read the URL inside the queued task, over the freshest stored settings,
      // so this save keeps what the provider and preferences forms just wrote.
      await queueSave(() =>
        mergeSave((fresh) => ({ ...fresh, serverUrl: serverUrlFromForm() })),
      );
      show("Đã lưu URL server", true);
    } catch (err) {
      show(`Lưu thất bại: ${String(err)}`, false);
    }
  })();
});

preferencesForm.addEventListener("submit", (e) => {
  e.preventDefault();
  void (async () => {
    try {
      await queueSave(() => mergeSave((fresh) => preferencesToSettings(fresh)));
      show("Đã lưu tuỳ chọn", true);
    } catch (err) {
      show(`Lưu thất bại: ${String(err)}`, false);
    }
  })();
});

void init().catch((err: unknown) => {
  show(`Không tải được cài đặt: ${String(err)}`, false);
});
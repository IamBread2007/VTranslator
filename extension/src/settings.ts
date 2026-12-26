import type { LlmStrategy, SourceLang } from "./types";
import { narrowReaderModes, type ReaderMode } from "./sites";

// The provider profile lives only in chrome.storage.local: sync would replicate
// a credential across Google-account devices. serverUrl is user-picked, not a
// credential. The provider key is a credential and the base URL describes a
// machine-local endpoint, so neither belongs on another device.
export interface ProviderSettings {
  kind: "openai" | "google";
  baseUrl: string;
  apiKey: string;
  model: string;
  vision: boolean;
}

export const MAX_FALLBACK_PROVIDERS = 8;

export interface Settings {
  serverUrl: string;
  sourceLang: SourceLang;
  targetLang: string;
  provider: ProviderSettings;
  /** Ordered backup profiles; part of the credential set so local-only too. */
  fallbackProviders: ProviderSettings[];
  providerStrategy: LlmStrategy;
  /** hostname -> reader layout, for sites the user declared a comic reader. */
  readerModes: Record<string, ReaderMode>;
  /** Unique pages a batch may dispatch before the user is asked to confirm. */
  consentThreshold: number;
  /** Absolute ceiling on unique pages per batch. Consent can never raise it. */
  maxPages: number;
}

export const DEFAULTS: Settings = {
  serverUrl: "http://127.0.0.1:8765",
  sourceLang: "auto",
  targetLang: "vi",
  // Empty URL and model mean "no profile saved", so the server keeps its .env
  // fallback. Vision defaults on because that is the pre-provider behavior.
  provider: { kind: "openai", baseUrl: "", apiKey: "", model: "", vision: true },
  fallbackProviders: [],
  providerStrategy: "failover",
  readerModes: {},
  consentThreshold: 10,
  maxPages: 60,
};

const SYNC_KEYS = [
  "serverUrl",
  "sourceLang",
  "targetLang",
  "readerModes",
  "consentThreshold",
  "maxPages",
] as const;
const LOCAL_KEYS = ["provider", "fallbackProviders", "providerStrategy"] as const;

const SOURCE_LANGS: readonly SourceLang[] = [
  "auto",
  "ja",
  "ko",
  "zh",
  "en",
  "pt",
  "es",
  "id",
  "fr",
];

function asStr(v: unknown, fallback: string): string {
  return typeof v === "string" ? v : fallback;
}

function asLang(v: unknown): SourceLang {
  return SOURCE_LANGS.includes(v as SourceLang) ? (v as SourceLang) : DEFAULTS.sourceLang;
}

/**
 * Narrow an untrusted provider record field by field.
 *
 * One bad field must not discard the rest: a user with a typo in the vision
 * checkbox still has a usable URL and model. Strings stay as stored, including
 * empty ones, because empty is the "not configured" marker.
 */
function narrowProvider(raw: unknown): ProviderSettings {
  if (typeof raw !== "object" || raw === null) return { ...DEFAULTS.provider };
  const p = raw as Record<string, unknown>;
  return {
    // A record written before the provider select existed has no kind and is
    // OpenAI-compatible, so an absent or unknown value means 'openai'.
    kind: p.kind === "google" ? "google" : "openai",
    baseUrl: asStr(p.baseUrl, DEFAULTS.provider.baseUrl),
    apiKey: asStr(p.apiKey, DEFAULTS.provider.apiKey),
    model: asStr(p.model, DEFAULTS.provider.model),
    vision: typeof p.vision === "boolean" ? p.vision : DEFAULTS.provider.vision,
  };
}

function narrowFallbacks(raw: unknown): ProviderSettings[] {
  if (!Array.isArray(raw)) return [];
  const out: ProviderSettings[] = [];
  for (const entry of raw) {
    if (typeof entry !== "object" || entry === null || Array.isArray(entry)) continue;
    out.push(narrowProvider(entry));
    if (out.length >= MAX_FALLBACK_PROVIDERS) break;
  }
  return out;
}

function narrowStrategy(raw: unknown): LlmStrategy {
  return raw === "round_robin" ? "round_robin" : "failover";
}

/**
 * Coerce an untrusted stored count to a whole number of at least 1.
 *
 * Zero and negatives are rejected rather than clamped, because a threshold of 0
 * would mean "ask before every single page" and a negative cap would make the
 * batch permanently undispatchable — both silently broken states the user could
 * not diagnose from the Options page.
 */
function asPositiveInt(v: unknown, fallback: number): number {
  if (typeof v !== "number" || !Number.isFinite(v) || v < 1) return fallback;
  return Math.floor(v);
}

// Stored values are untrusted (user/profile may have stale shapes), so each
// field is narrowed instead of cast. Keys absent from SYNC_KEYS are dropped,
// which is what keeps a pre-existing `autoSites` entry from an older version
// from resurfacing once auto-translate was removed.
function narrow(raw: Record<string, unknown>): Settings {
  return {
    serverUrl: asStr(raw.serverUrl, DEFAULTS.serverUrl),
    sourceLang: asLang(raw.sourceLang),
    targetLang: asStr(raw.targetLang, DEFAULTS.targetLang),
    provider: narrowProvider(raw.provider),
    fallbackProviders: narrowFallbacks(raw.fallbackProviders),
    providerStrategy: narrowStrategy(raw.providerStrategy),
    readerModes: narrowReaderModes(raw.readerModes),
    consentThreshold: asPositiveInt(raw.consentThreshold, DEFAULTS.consentThreshold),
    maxPages: asPositiveInt(raw.maxPages, DEFAULTS.maxPages),
  };
}

export async function loadSettings(): Promise<Settings> {
  const [sync, local] = await Promise.all([
    chrome.storage.sync.get([...SYNC_KEYS]),
    chrome.storage.local.get([...LOCAL_KEYS]),
  ]);
  return narrow({ ...sync, ...local });
}

export async function saveSettings(s: Settings): Promise<void> {
  await chrome.storage.sync.set({
    serverUrl: s.serverUrl,
    sourceLang: s.sourceLang,
    targetLang: s.targetLang,
    readerModes: s.readerModes,
    consentThreshold: asPositiveInt(s.consentThreshold, DEFAULTS.consentThreshold),
    maxPages: asPositiveInt(s.maxPages, DEFAULTS.maxPages),
  });
  await chrome.storage.local.set({
    provider: narrowProvider(s.provider),
    fallbackProviders: narrowFallbacks(s.fallbackProviders),
    providerStrategy: narrowStrategy(s.providerStrategy),
  });
}

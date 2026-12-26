// API v2 contract — must match server/mt/schemas.py field-for-field.

// Latin-script sources ("pt", "es", "id", "fr") are manual-only: the server's
// script fast-path cannot separate them from each other or from "en", so an auto
// request never resolves to them. "es" also covers Mexican Spanish.
export type SourceLang = "auto" | "ja" | "ko" | "zh" | "en" | "pt" | "es" | "id" | "fr";
export type ResolvedLang = "ja" | "ko" | "zh" | "en" | "pt" | "es" | "id" | "fr";
export type FontRole = "dialogue" | "shout" | "narration";

export interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface Style {
  color: string;
  stroke_color: string;
  stroke_width: number;
  font_px: number;
  font: FontRole;
  // Cached pages may predate the angle field; absent means upright.
  angle_deg?: number;
}

export interface Block {
  id: number;
  box: Box;
  render_box: Box;
  kind: "text_bubble" | "text_free";
  source: string;
  translation: string;
  style: Style;
  /**
   * Measured bubble contour: width fractions (0..1 of `box.w`) sampled evenly
   * from the bubble's top to its bottom, replacing the shrink+ellipse guess.
   * Null (or absent, from an older server) means layout falls back to the
   * rectangle/ellipse shape for this block.
   */
  slice_widths?: number[] | null;
}

export interface LlmOptions {
  kind: "openai" | "google";
  base_url: string;
  api_key: string;
  model: string;
  vision: boolean;
}

export interface TranslateOptions {
  source_lang: SourceLang;
  target_lang: string;
  prev_context: string[];
  glossary?: GlossaryEntry[];
  address_rules?: AddressEntry[];
  /** Absent when no usable provider profile is saved, so the server uses .env. */
  llm?: LlmOptions;
  llm_fallbacks?: LlmOptions[];
  llm_strategy?: LlmStrategy;
}

export interface GlossaryEntry {
  term: string;
  translation: string;
  note: string;
}

export interface AddressEntry {
  speaker: string;
  listener: string;
  scene: string;
  self_form: string;
  address_form: string;
  verified?: boolean;
}

export type LlmStrategy = "failover" | "round_robin";

/**
 * Page bytes relayed from the content script to the service worker.
 *
 * Readers such as MangaDex serve pages as page-scoped `blob:` URLs, which the
 * MV3 worker cannot fetch. The content script reads the bitmap where it lives
 * and sends it along with the translate message. Base64, not a typed array:
 * `chrome.runtime` messages are JSON-shaped, and a byte array would arrive as an
 * index-keyed object (the same reason `pngBlob` uses base64).
 */
export interface ImageBytes {
  b64: string;
  mime: string;
}

export interface TranslateResponse {
  width: number;
  height: number;
  inpainted_png: string;
  resolved_source_lang: ResolvedLang;
  blocks: Block[];
  warnings: string[];
  glossary?: GlossaryEntry[];
  address_rules?: AddressEntry[];
}

export interface CropTranslateOptions extends TranslateOptions {
  crop_box: Box;
}

export interface CropTranslateResponse {
  crop_box: Box;
  crop_inpainted_png: string;
  blocks: Block[];
  resolved_source_lang: ResolvedLang;
  warnings: string[];
  glossary?: GlossaryEntry[];
  address_rules?: AddressEntry[];
}

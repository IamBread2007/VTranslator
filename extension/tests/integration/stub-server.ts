import { createServer, type Server, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import type { LlmOptions } from "../../src/types";
import { solidPng } from "./harness";

export interface StubRequest {
  /** prev_context the extension sent, in order. */
  prevContext: string[];
  /** Provider profile the extension sent, if any. */
  llm: LlmOptions | undefined;
  /** Origin header the browser attached; the real server gates translation on it. */
  origin: string | undefined;
  bodyBytes: number;
}

/**
 * Read one multipart field by its real boundary.
 *
 * A regex that stops at the first `}` truncates `options` as soon as it carries
 * a nested `llm` object. Splitting on the boundary from Content-Type instead
 * keeps the entire field body, however deeply the JSON nests.
 */
export function multipartField(
  raw: string,
  contentType: string | undefined,
  name: string,
): string | undefined {
  const marker = /boundary=(?:"([^"]+)"|([^;]+))/i.exec(contentType ?? "");
  if (!marker) return undefined;
  const boundary = `--${(marker[1] ?? marker[2]).trim()}`;
  for (const part of raw.split(boundary).slice(1, -1)) {
    const headerEnd = part.indexOf("\r\n\r\n");
    if (headerEnd < 0) continue;
    const disposition = /content-disposition:[^\r\n]*/i.exec(part.slice(0, headerEnd))?.[0];
    if (!disposition || !disposition.includes(`name="${name}"`)) continue;
    return part.slice(headerEnd + 4).replace(/\r\n$/, "");
  }
  return undefined;
}

export interface StubServer {
  origin: string;
  requests: StubRequest[];
  /** Requests the client tore down before a response was written. */
  aborted: number[];
  /** Held requests, when started with `{ hold: true }`. */
  readonly held: number;
  /** Answers every held request. */
  release(): void;
  close(): Promise<void>;
}

export interface StubOptions {
  /**
   * Accept requests but never answer them, so a test can act while a page is
   * genuinely in flight. Needed to observe Stop rather than infer it.
   */
  hold?: boolean;
}

/**
 * A minimal stand-in for the local translate server.
 *
 * Lifecycle tests need pages to actually *succeed*: with no reachable server every
 * page lands in the error state, and an ordering assertion over failed pages says
 * nothing about whether the success path is correct. It also gives the tests a
 * place to observe prev_context, which is the only way to check that pages were
 * dispatched in reading order rather than merely completed.
 */
export async function startStubServer(opts: StubOptions = {}): Promise<StubServer> {
  const png = solidPng(800, 1200).toString("base64");
  const requests: StubRequest[] = [];
  const aborted: number[] = [];
  const heldResponses: ServerResponse[] = [];
  let held = 0;

  // A response with `blocks: []` is an unreadable page, not a success (the
  // content script marks it `empty` and offers a retry). These tests need the
  // success path to settle pages as done, so the stub answers with real blocks.
  const blocks = [
    {
      id: 1,
      box: { x: 40, y: 40, w: 300, h: 120 },
      render_box: { x: 40, y: 40, w: 300, h: 120 },
      kind: "text_bubble",
      source: "テキスト",
      translation: "Chữ",
      style: {
        color: "#000000",
        stroke_color: "#ffffff",
        stroke_width: 0,
        font_px: 24,
        font: "dialogue",
      },
      slice_widths: null,
    },
  ];

  const body = (): string =>
    JSON.stringify({
      width: 800,
      height: 1200,
      inpainted_png: png,
      resolved_source_lang: "ja",
      blocks,
      warnings: [],
    });

  const server: Server = createServer((req, res) => {
    if (req.method !== "POST") {
      res.writeHead(404).end();
      return;
    }
    // The client vanished. Which event reports it depends on how far the request
    // got: `aborted` when the body was still uploading, and a response that
    // closes before it finished being written otherwise. Both mean the same
    // thing to Stop, so both are counted.
    req.on("aborted", () => aborted.push(requests.length));
    res.on("close", () => {
      if (!res.writableFinished) aborted.push(requests.length);
    });
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      let prevContext: string[] = [];
      let llm: LlmOptions | undefined;
      const optionsRaw = multipartField(
        raw,
        typeof req.headers["content-type"] === "string"
          ? req.headers["content-type"]
          : undefined,
        "options",
      );
      if (optionsRaw) {
        try {
          const parsed = JSON.parse(optionsRaw) as {
            prev_context?: string[];
            llm?: LlmOptions;
          };
          prevContext = parsed.prev_context ?? [];
          llm = parsed.llm;
        } catch {
          prevContext = [];
        }
      }
      requests.push({
        prevContext,
        llm,
        origin: typeof req.headers.origin === "string" ? req.headers.origin : undefined,
        bodyBytes: raw.length,
      });

      if (opts.hold) {
        held += 1;
        heldResponses.push(res);
        return;
      }
      res.writeHead(200, { "content-type": "application/json" });
      res.end(body());
    });
  });

  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const addr = server.address() as AddressInfo;

  return {
    origin: `http://127.0.0.1:${addr.port}`,
    requests,
    aborted,
    get held() {
      return held;
    },
    release: () => {
      for (const res of heldResponses.splice(0)) {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(body());
      }
    },
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}
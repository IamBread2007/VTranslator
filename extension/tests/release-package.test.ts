import { createHash } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { inflateRawSync } from "node:zlib";
import { afterEach, describe, expect, it } from "vitest";

type Entry = { name: string; data: Uint8Array };

interface ReleaseModule {
  crc32(buf: Uint8Array): number;
  buildZipBuffer(entries: Entry[]): Buffer;
  collectDistEntries(distDir: string): Entry[];
  collectHelperEntries(helperDir: string | null): Entry[];
  packageExtension(opts?: {
    extensionDir?: string;
    outDir?: string;
    helperDir?: string | null;
    runBuild?: boolean;
  }): {
    zipPath: string;
    sha256Path: string;
    sha256: string;
    version: string;
    fileCount: number;
  };
}

const scriptUrl = pathToFileURL(resolve(import.meta.dirname, "../../scripts/package-release.mjs")).href;
const release = (await import(/* @vite-ignore */ scriptUrl)) as ReleaseModule;

const REQUIRED_FILES: Record<string, string> = {
  "manifest.json": '{"manifest_version":3,"version":"1.3.2"}',
  "content.js": "console.log('content');",
  "background.js": "console.log('background');",
  "options.js": "console.log('options');",
  "options.html": "<!doctype html><title>Options</title>",
  "options.css": "body{margin:0}",
  "layout.wasm": "wasm-bytes",
};

const tempRoots: string[] = [];

function tempDir(prefix: string): string {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  tempRoots.push(dir);
  return dir;
}

function writeFixtureDist(distDir: string, extra: Record<string, string> = {}): void {
  const files: Record<string, string> = {
    ...REQUIRED_FILES,
    "fonts/OFL.txt": "font license",
    "fonts/PatrickHand-Regular.woff2": "woff2-bytes",
    "assets/options/nazuna.jpg": "jpeg-bytes",
    "nested/deep/file.txt": "nested",
    ...extra,
  };
  for (const [rel, text] of Object.entries(files)) {
    const full = join(distDir, ...rel.split("/"));
    mkdirSync(dirname(full), { recursive: true });
    writeFileSync(full, text);
  }
  mkdirSync(join(distDir, "fonts"), { recursive: true });
}

function writeFixtureExtension(root: string, version: string): { extensionDir: string; distDir: string } {
  const extensionDir = join(root, "extension");
  const distDir = join(extensionDir, "dist");
  mkdirSync(distDir, { recursive: true });
  writeFileSync(
    join(extensionDir, "manifest.json"),
    JSON.stringify({ manifest_version: 3, version }, null, 2),
  );
  writeFixtureDist(distDir);
  return { extensionDir, distDir };
}

function parseZip(zip: Buffer): {
  names: string[];
  entries: { name: string; flags: number; method: number; crc: number; data: Buffer }[];
} {
  const eocdSig = Buffer.from("PK\x05\x06", "binary");
  const eocdOffset = zip.lastIndexOf(eocdSig);
  expect(eocdOffset, "EOCD record must exist").toBeGreaterThanOrEqual(0);
  const totalEntries = zip.readUInt16LE(eocdOffset + 10);
  const centralSize = zip.readUInt32LE(eocdOffset + 12);
  const centralOffset = zip.readUInt32LE(eocdOffset + 16);
  expect(zip.readUInt16LE(eocdOffset + 8)).toBe(totalEntries);

  const entries: { name: string; flags: number; method: number; crc: number; data: Buffer }[] = [];
  let pos = centralOffset;
  for (let i = 0; i < totalEntries; i++) {
    expect(zip.readUInt32LE(pos)).toBe(0x02014b50);
    const flags = zip.readUInt16LE(pos + 8);
    const method = zip.readUInt16LE(pos + 10);
    const crc = zip.readUInt32LE(pos + 16);
    const compressedSize = zip.readUInt32LE(pos + 20);
    const uncompressedSize = zip.readUInt32LE(pos + 24);
    const nameLen = zip.readUInt16LE(pos + 28);
    const extraLen = zip.readUInt16LE(pos + 30);
    const commentLen = zip.readUInt16LE(pos + 32);
    const localOffset = zip.readUInt32LE(pos + 42);
    const name = zip.subarray(pos + 46, pos + 46 + nameLen).toString("utf8");

    expect(zip.readUInt32LE(localOffset)).toBe(0x04034b50);
    expect(zip.readUInt16LE(localOffset + 6) & 0x0800).toBe(0x0800);
    expect(zip.readUInt16LE(localOffset + 8)).toBe(method);
    const localNameLen = zip.readUInt16LE(localOffset + 26);
    const localExtraLen = zip.readUInt16LE(localOffset + 28);
    const localName = zip
      .subarray(localOffset + 30, localOffset + 30 + localNameLen)
      .toString("utf8");
    expect(localName).toBe(name);
    const dataStart = localOffset + 30 + localNameLen + localExtraLen;
    const compressed = zip.subarray(dataStart, dataStart + compressedSize);
    const data = method === 8 ? inflateRawSync(compressed) : Buffer.from(compressed);
    expect(data.length).toBe(uncompressedSize);

    entries.push({ name, flags, method, crc, data });
    pos += 46 + nameLen + extraLen + commentLen;
  }
  expect(pos - centralOffset).toBe(centralSize);
  return { names: entries.map((e) => e.name), entries };
}

afterEach(() => {
  while (tempRoots.length > 0) {
    const dir = tempRoots.pop()!;
    if (existsSync(dir)) rmSync(dir, { recursive: true, force: true });
  }
});

describe("crc32", () => {
  it("matches the standard IEEE CRC-32 check value", () => {
    expect(release.crc32(Buffer.from("123456789", "ascii"))).toBe(0xcbf43926);
    expect(release.crc32(new Uint8Array(0))).toBe(0);
  });
});

describe("buildZipBuffer", () => {
  it("writes a PKZIP archive that round-trips every entry byte-for-byte", () => {
    const entries: Entry[] = [
      { name: "manifest.json", data: Buffer.from('{"version":"1.3.2"}', "utf8") },
      { name: "fonts/PatrickHand-Regular.woff2", data: new Uint8Array([0, 1, 2, 255, 128, 64]) },
      { name: "nested\\windows\\style.css", data: Buffer.from("body { color: red; }", "utf8") },
      { name: "empty.txt", data: new Uint8Array(0) },
    ];
    const zip = release.buildZipBuffer(entries);

    expect(zip.subarray(0, 4).toString("binary")).toBe("PK\x03\x04");
    expect(zip.includes(Buffer.from("PK\x01\x02", "binary"))).toBe(true);
    expect(zip.includes(Buffer.from("PK\x05\x06", "binary"))).toBe(true);

    const parsed = parseZip(zip);
    expect(parsed.names).toEqual([
      "manifest.json",
      "fonts/PatrickHand-Regular.woff2",
      "nested/windows/style.css",
      "empty.txt",
    ]);
    for (let i = 0; i < entries.length; i++) {
      const entry = parsed.entries[i];
      expect(entry.method).toBe(8);
      expect(entry.flags & 0x0800).toBe(0x0800);
      expect(entry.crc).toBe(release.crc32(entries[i].data));
      expect(Buffer.compare(entry.data, Buffer.from(entries[i].data))).toBe(0);
    }
  });

  it("produces a valid empty archive with only an end-of-central-directory record", () => {
    const zip = release.buildZipBuffer([]);
    expect(zip.length).toBe(22);
    expect(zip.subarray(0, 4).toString("binary")).toBe("PK\x05\x06");
    expect(zip.readUInt16LE(10)).toBe(0);
  });
});

describe("collectDistEntries", () => {
  it("collects every file recursively in deterministic sorted order with forward slashes", () => {
    const root = tempDir("mt-dist-");
    writeFixtureDist(root);

    const entries = release.collectDistEntries(root);
    const names = entries.map((e) => e.name);

    expect(names).toEqual([
      "assets/options/nazuna.jpg",
      "background.js",
      "content.js",
      "fonts/OFL.txt",
      "fonts/PatrickHand-Regular.woff2",
      "layout.wasm",
      "manifest.json",
      "nested/deep/file.txt",
      "options.css",
      "options.html",
      "options.js",
    ]);
    expect(names.every((n) => !n.includes("\\"))).toBe(true);
    for (const entry of entries) {
      const disk = readFileSync(join(root, ...entry.name.split("/")));
      expect(Buffer.compare(Buffer.from(entry.data), disk)).toBe(0);
    }
  });

  it("throws a descriptive error when layout.wasm is missing", () => {
    const root = tempDir("mt-dist-");
    writeFixtureDist(root);
    unlinkSync(join(root, "layout.wasm"));

    expect(() => release.collectDistEntries(root)).toThrow(/layout\.wasm/);
  });

  it("throws a descriptive error when manifest.json is missing", () => {
    const root = tempDir("mt-dist-");
    writeFixtureDist(root);
    unlinkSync(join(root, "manifest.json"));

    expect(() => release.collectDistEntries(root)).toThrow(/manifest\.json/);
  });

  it("throws a descriptive error when the fonts directory is missing", () => {
    const root = tempDir("mt-dist-");
    writeFixtureDist(root);
    rmSync(join(root, "fonts"), { recursive: true, force: true });

    expect(() => release.collectDistEntries(root)).toThrow(/fonts\//);
  });
});

describe("packageExtension", () => {
  it("writes versioned ZIP with dist/ intact plus auto-updater helpers and SHA256SUMS.txt", () => {
    const root = tempDir("mt-release-");
    const { extensionDir, distDir } = writeFixtureExtension(root, "9.9.9");
    const outDir = join(root, "dist-release");

    const result = release.packageExtension({ extensionDir, outDir });

    expect(result.version).toBe("9.9.9");
    expect(result.fileCount).toBe(release.collectDistEntries(distDir).length + 3);
    expect(basename(result.zipPath)).toBe("manga-translator-extension-v9.9.9.zip");
    expect(existsSync(result.zipPath)).toBe(true);
    expect(result.sha256Path).toBe(join(outDir, "SHA256SUMS.txt"));
    expect(existsSync(result.sha256Path)).toBe(true);

    const zip = readFileSync(result.zipPath);
    const digest = createHash("sha256").update(zip).digest("hex");
    expect(result.sha256).toBe(digest);
    expect(readFileSync(result.sha256Path, "utf8")).toBe(
      `${digest}  manga-translator-extension-v9.9.9.zip\n`,
    );

    const parsed = parseZip(zip);
    expect(parsed.names).toContain("dist/manifest.json");
    expect(parsed.names).toContain("dist/content.js");
    expect(parsed.names).toContain("dist/layout.wasm");
    expect(parsed.names).toContain("dist/fonts/PatrickHand-Regular.woff2");
    expect(parsed.names).toContain("update-extension.bat");
    expect(parsed.names).toContain("update-extension.ps1");
    expect(parsed.names).toContain("README-CAI-DAT.txt");
    expect(parsed.names).toEqual([...parsed.names].sort());
  });

  it("surfaces a missing required dist file as a descriptive error", () => {
    const root = tempDir("mt-release-");
    const { extensionDir, distDir } = writeFixtureExtension(root, "1.2.3");
    unlinkSync(join(distDir, "layout.wasm"));
    const outDir = join(root, "dist-release");

    expect(() => release.packageExtension({ extensionDir, outDir })).toThrow(/layout\.wasm/);
  });
});

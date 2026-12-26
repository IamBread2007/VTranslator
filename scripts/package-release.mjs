// Packages the built extension as a Chrome-installable ZIP plus SHA256SUMS.txt.
// Uses only Node built-ins so release packaging works on a clean checkout with
// no third-party archiver dependency.

import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  statSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { deflateRawSync } from "node:zlib";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(SCRIPT_DIR, "..");

const REQUIRED_DIST_FILES = [
  "manifest.json",
  "content.js",
  "background.js",
  "options.js",
  "options.html",
  "options.css",
  "layout.wasm",
];

const RELEASE_HELPER_FILES = [
  "update-extension.bat",
  "update-extension.ps1",
  "README-CAI-DAT.txt",
];

const ZIP_LOCAL_SIG = 0x04034b50;
const ZIP_CENTRAL_SIG = 0x02014b50;
const ZIP_EOCD_SIG = 0x06054b50;
const ZIP_VERSION = 20;
const ZIP_FLAGS_UTF8 = 0x0800;
const ZIP_METHOD_DEFLATE = 8;
// Fixed 1980-01-01 timestamp keeps archives reproducible across builds.
const ZIP_DOS_TIME = 0;
const ZIP_DOS_DATE = 33;

let crcTable = null;

function getCrcTable() {
  if (crcTable) return crcTable;
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[n] = c >>> 0;
  }
  crcTable = table;
  return table;
}

/** Standard IEEE 802.3 CRC-32 used by PKZIP. */
export function crc32(buf) {
  const table = getCrcTable();
  let crc = 0xffffffff;
  for (let i = 0; i < buf.length; i++) {
    crc = table[(crc ^ buf[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function compareNames(a, b) {
  return a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
}

/** Build a standard Deflate PKZIP archive entirely in memory. */
export function buildZipBuffer(entries) {
  if (!Array.isArray(entries)) throw new TypeError("entries must be an array");
  if (entries.length > 0xffff) throw new Error("ZIP archive has too many entries (max 65535)");

  const localChunks = [];
  const centralChunks = [];
  let offset = 0;

  for (const entry of entries) {
    if (!entry || typeof entry.name !== "string" || entry.name.length === 0) {
      throw new TypeError("ZIP entry name must be a non-empty string");
    }
    if (!(entry.data instanceof Uint8Array)) {
      throw new TypeError(`ZIP entry "${entry.name}" data must be a Uint8Array`);
    }
    const name = entry.name.replace(/\\/g, "/");
    const nameBytes = Buffer.from(name, "utf8");
    if (nameBytes.length > 0xffff) {
      throw new Error(`ZIP entry name is too long (${nameBytes.length} bytes): ${name}`);
    }
    const raw = Buffer.from(entry.data);
    const compressed = deflateRawSync(raw);
    if (raw.length > 0xffffffff || compressed.length > 0xffffffff) {
      throw new Error(`ZIP entry "${name}" exceeds the 4 GiB archive limit`);
    }
    if (offset > 0xffffffff) throw new Error("ZIP archive exceeds the 4 GiB offset limit");

    const crc = crc32(raw);
    const localOffset = offset;

    const local = Buffer.alloc(30);
    local.writeUInt32LE(ZIP_LOCAL_SIG, 0);
    local.writeUInt16LE(ZIP_VERSION, 4);
    local.writeUInt16LE(ZIP_FLAGS_UTF8, 6);
    local.writeUInt16LE(ZIP_METHOD_DEFLATE, 8);
    local.writeUInt16LE(ZIP_DOS_TIME, 10);
    local.writeUInt16LE(ZIP_DOS_DATE, 12);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(compressed.length, 18);
    local.writeUInt32LE(raw.length, 22);
    local.writeUInt16LE(nameBytes.length, 26);
    local.writeUInt16LE(0, 28);

    localChunks.push(local, nameBytes, compressed);
    offset += local.length + nameBytes.length + compressed.length;

    const central = Buffer.alloc(46);
    central.writeUInt32LE(ZIP_CENTRAL_SIG, 0);
    central.writeUInt16LE(ZIP_VERSION, 4);
    central.writeUInt16LE(ZIP_VERSION, 6);
    central.writeUInt16LE(ZIP_FLAGS_UTF8, 8);
    central.writeUInt16LE(ZIP_METHOD_DEFLATE, 10);
    central.writeUInt16LE(ZIP_DOS_TIME, 12);
    central.writeUInt16LE(ZIP_DOS_DATE, 14);
    central.writeUInt32LE(crc, 16);
    central.writeUInt32LE(compressed.length, 20);
    central.writeUInt32LE(raw.length, 24);
    central.writeUInt16LE(nameBytes.length, 28);
    central.writeUInt16LE(0, 30);
    central.writeUInt16LE(0, 32);
    central.writeUInt16LE(0, 34);
    central.writeUInt16LE(0, 36);
    central.writeUInt32LE(0, 38);
    central.writeUInt32LE(localOffset, 42);
    centralChunks.push(central, nameBytes);
  }

  const centralOffset = offset;
  const centralBuf = Buffer.concat(centralChunks);
  if (centralOffset > 0xffffffff || centralBuf.length > 0xffffffff) {
    throw new Error("ZIP central directory exceeds the 4 GiB limit");
  }

  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(ZIP_EOCD_SIG, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralBuf.length, 12);
  eocd.writeUInt32LE(centralOffset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localChunks, centralBuf, eocd]);
}

/** Recursively read dist files in deterministic name order after validating the build output. */
export function collectDistEntries(distDir) {
  if (!existsSync(distDir) || !statSync(distDir).isDirectory()) {
    throw new Error(`Extension dist directory is missing: ${distDir} (run node build.mjs)`);
  }
  for (const rel of REQUIRED_DIST_FILES) {
    const full = path.join(distDir, rel);
    if (!existsSync(full) || !statSync(full).isFile()) {
      throw new Error(`Extension dist is missing required file: ${rel} (run node build.mjs)`);
    }
  }
  const fontsDir = path.join(distDir, "fonts");
  if (!existsSync(fontsDir) || !statSync(fontsDir).isDirectory()) {
    throw new Error("Extension dist is missing required fonts/ directory (run node build.mjs)");
  }

  const entries = [];
  const walk = (dir, prefix) => {
    const dirents = readdirSync(dir, { withFileTypes: true }).sort((a, b) =>
      a.name < b.name ? -1 : a.name > b.name ? 1 : 0,
    );
    for (const dirent of dirents) {
      const full = path.join(dir, dirent.name);
      const rel = prefix ? `${prefix}/${dirent.name}` : dirent.name;
      if (dirent.isDirectory()) {
        walk(full, rel);
      } else if (dirent.isFile()) {
        entries.push({ name: rel, data: readFileSync(full) });
      } else if (dirent.isSymbolicLink()) {
        const target = statSync(full);
        if (target.isDirectory()) walk(full, rel);
        else if (target.isFile()) entries.push({ name: rel, data: readFileSync(full) });
      }
    }
  };
  walk(distDir, "");
  entries.sort(compareNames);
  return entries;
}

function readManifestVersion(extensionDir) {
  const manifestPath = path.join(extensionDir, "manifest.json");
  let raw;
  try {
    raw = readFileSync(manifestPath, "utf8");
  } catch (err) {
    throw new Error(
      `Cannot read extension manifest at ${manifestPath}: ${err instanceof Error ? err.message : String(err)}`,
    );
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (err) {
    throw new Error(
      `Invalid JSON in extension manifest ${manifestPath}: ${err instanceof Error ? err.message : String(err)}`,
    );
  }
  if (
    !parsed ||
    typeof parsed !== "object" ||
    typeof parsed.version !== "string" ||
    parsed.version.trim() === ""
  ) {
    throw new Error(`Extension manifest ${manifestPath} has no valid "version" string`);
  }
  return parsed.version.trim();
}

function runExtensionBuild(extensionDir) {
  const result = spawnSync(process.execPath, ["build.mjs"], {
    cwd: extensionDir,
    stdio: "inherit",
  });
  if (result.error) {
    throw new Error(`Failed to start extension build: ${result.error.message}`);
  }
  if (result.status !== 0) {
    throw new Error(`Extension build failed with exit code ${result.status ?? "unknown"}`);
  }
}

/** Collect optional release helper scripts bundled next to dist/ in the ZIP. */
export function collectHelperEntries(helperDir) {
  if (!helperDir || !existsSync(helperDir) || !statSync(helperDir).isDirectory()) {
    return [];
  }
  const entries = [];
  for (const name of RELEASE_HELPER_FILES) {
    const full = path.join(helperDir, name);
    if (!existsSync(full) || !statSync(full).isFile()) {
      throw new Error(`Release helper file is missing: ${full}`);
    }
    entries.push({ name, data: readFileSync(full) });
  }
  entries.sort(compareNames);
  return entries;
}

/** Build (optional), validate, zip, and checksum the extension release. */
export function packageExtension(opts = {}) {
  const extensionDir = path.resolve(opts.extensionDir ?? path.join(REPO_ROOT, "extension"));
  const outDir = path.resolve(opts.outDir ?? path.join(REPO_ROOT, "dist-release"));
  const helperDir =
    opts.helperDir === null
      ? null
      : path.resolve(opts.helperDir ?? path.join(REPO_ROOT, "scripts", "release"));
  if (opts.runBuild ?? false) runExtensionBuild(extensionDir);

  const version = readManifestVersion(extensionDir);
  // Keep every built file intact under dist/ so non-tech users load dist/ in
  // Chrome while the auto-updater script sits cleanly next to it at ZIP root.
  const distEntries = collectDistEntries(path.join(extensionDir, "dist")).map((entry) => ({
    name: `dist/${entry.name}`,
    data: entry.data,
  }));
  const helperEntries = collectHelperEntries(helperDir);
  const entries = [...distEntries, ...helperEntries].sort(compareNames);
  const zipBuffer = buildZipBuffer(entries);
  const fileName = `manga-translator-extension-v${version}.zip`;
  const sha256 = createHash("sha256").update(zipBuffer).digest("hex");

  mkdirSync(outDir, { recursive: true });
  const zipPath = path.join(outDir, fileName);
  const sha256Path = path.join(outDir, "SHA256SUMS.txt");
  writeFileSync(zipPath, zipBuffer);
  writeFileSync(sha256Path, `${sha256}  ${fileName}\n`, "utf8");

  return { zipPath, sha256Path, sha256, version, fileCount: entries.length };
}

function parseCliArgs(argv) {
  const opts = { skipBuild: false, outDir: undefined };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--skip-build") {
      opts.skipBuild = true;
    } else if (arg === "--out-dir") {
      const value = argv[++i];
      if (!value) throw new Error("--out-dir requires a directory argument");
      opts.outDir = value;
    } else if (arg.startsWith("--out-dir=")) {
      const value = arg.slice("--out-dir=".length);
      if (!value) throw new Error("--out-dir requires a directory argument");
      opts.outDir = value;
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }
  return opts;
}

function cliMain() {
  let args;
  try {
    args = parseCliArgs(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`${err instanceof Error ? err.message : String(err)}\n`);
    process.stderr.write("Usage: node scripts/package-release.mjs [--skip-build] [--out-dir <dir>]\n");
    process.exitCode = 1;
    return;
  }
  try {
    const result = packageExtension({
      runBuild: !args.skipBuild,
      ...(args.outDir ? { outDir: args.outDir } : {}),
    });
    process.stdout.write(`Packaged ${result.fileCount} files → ${result.zipPath}\n`);
    process.stdout.write(`SHA-256: ${result.sha256}\n`);
    process.stdout.write(`Checksums: ${result.sha256Path}\n`);
  } catch (err) {
    process.stderr.write(`Packaging failed: ${err instanceof Error ? err.message : String(err)}\n`);
    process.exitCode = 1;
  }
}

function isDirectRun() {
  const invoked = process.argv[1];
  if (!invoked) return false;
  const self = path.resolve(fileURLToPath(import.meta.url));
  const entry = path.resolve(invoked);
  return process.platform === "win32"
    ? self.toLowerCase() === entry.toLowerCase()
    : self === entry;
}

if (isDirectRun()) cliMain();

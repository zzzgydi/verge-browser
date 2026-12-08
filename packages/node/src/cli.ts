#!/usr/bin/env node
import { randomBytes } from "node:crypto";
import { constants as fsConstants } from "node:fs";
import { mkdir, open, readFile, rename, unlink, writeFile } from "node:fs/promises";
import { basename, dirname, resolve } from "node:path";
import { cac } from "cac";

import {
  VergeClient,
  type BrowserActionsPayload,
  type JsonObject,
  type SessionState,
  type StateImportMode,
  type VergeClientOptions,
} from "./client.js";
import {
  VergeAuthError,
  VergeConfigError,
  VergeConflictError,
  VergeError,
  VergeNotFoundError,
  VergeServerError,
  VergeValidationError,
} from "./errors.js";

const EXIT_OK = 0;
const EXIT_SERVER = 1;
const EXIT_CONFIG = 2;
const EXIT_AUTH = 3;
const EXIT_NOT_FOUND = 4;
const EXIT_CONFLICT = 5;
const EXIT_VALIDATION = 6;
const FALLBACK_VERSION = "0.0.0";

interface GlobalOptions {
  baseUrl?: string;
  token?: string;
  json?: boolean;
  help?: boolean;
  version?: boolean;
}

interface SandboxOptions extends GlobalOptions {
  alias?: string;
  kind?: "xvfb_vnc" | "xpra";
  browserEngine?: "chromium" | "cloakbrowser" | "camoufox" | "fingerprint-chromium";
  fingerprintSeed?: number | string;
  width?: number;
  height?: number;
  timezone?: string;
  locale?: string;
  enableGpu?: boolean;
  defaultUrl?: string;
  image?: string;
  metadata?: string;
  mode?: "one_time" | "reusable" | "permanent";
  ttlSec?: number;
  stateFile?: string;
  stateMode?: string;
  restoreUrl?: string;
}

interface StateOptions extends GlobalOptions {
  output?: string;
  input?: string;
  mode?: string;
  restoreUrl?: string;
  localStorage?: boolean;
}

interface BrowserScreenshotOptions extends GlobalOptions {
  type?: "window" | "page";
  format?: "png" | "jpeg" | "webp";
  targetId?: string;
  output?: string;
}

interface BrowserActionsOptions extends GlobalOptions {
  input?: string;
  payload?: string;
}

interface FileWriteOptions extends GlobalOptions {
  content?: string;
  overwrite?: boolean;
}

interface FileDownloadOptions extends GlobalOptions {
  output?: string;
}

interface CliIo {
  stdout: { log: (message: string) => void };
  stderr: { error: (message: string) => void };
}

interface RunCliOptions {
  argv: string[];
  clientFactory?: (options: VergeClientOptions) => VergeClient;
  io?: CliIo;
}

const VALUE_OPTIONS = new Map<string, string>([
  ["--base-url", "--base-url <url>"],
  ["--token", "--token <token>"],
  ["--metadata", "--metadata <json>"],
  ["--input", "--input <file>"],
  ["--payload", "--payload <json>"],
  ["--content", "--content <text>"],
  ["--output", "--output <path>"],
  ["--mode", "--mode <mode>"],
  ["--ttl-sec", "--ttl-sec <seconds>"],
  ["--fingerprint-seed", "--fingerprint-seed <seed>"],
  ["--timezone", "--timezone <timezone>"],
  ["--locale", "--locale <locale>"],
  ["--state-file", "--state-file <path>"],
  ["--state-mode", "--state-mode <mode>"],
  ["--restore-url", "--restore-url <url>"],
]);

const TOP_LEVEL_COMMANDS = new Set(["sandbox", "browser", "files", "state"]);

const defaultIo: CliIo = {
  stdout: { log: (message) => console.log(message) },
  stderr: { error: (message) => console.error(message) },
};

const MAX_FINGERPRINT_SEED = 2_147_483_647;
const POSITIVE_DECIMAL_INT_RE = /^[1-9]\d*$/;

function parseDimensionOption(
  name: "--width" | "--height" | "--ttl-sec",
  value: number | string | Array<number | string> | undefined | null,
): number | undefined {
  if (Array.isArray(value)) {
    if (value.length === 0) return undefined;
    return parseDimensionOption(name, value[value.length - 1]);
  }
  if (value === undefined || value === null || value === "") return undefined;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "number" && Number.isNaN(value)) return undefined;
  if (typeof value === "string" && value.trim() === "") return undefined;
  if (typeof value === "string" && Number.isFinite(Number(value)))
    return Number(value);
  throw new VergeConfigError(
    `option \`${name} <${name.slice(2)}>\` value is invalid`,
  );
}

function parseFingerprintSeedOption(
  value: number | string | Array<number | string> | undefined | null,
): number | undefined {
  if (Array.isArray(value)) {
    if (value.length === 0) return undefined;
    return parseFingerprintSeedOption(value[value.length - 1]);
  }
  if (value === undefined || value === null) return undefined;
  const raw = typeof value === "number" ? String(value) : value.trim();
  if (!POSITIVE_DECIMAL_INT_RE.test(raw)) {
    throw new VergeConfigError(
      `option \`--fingerprint-seed <seed>\` must be a positive 32-bit integer (1..${MAX_FINGERPRINT_SEED})`,
    );
  }
  const parsed = Number(raw);
  if (
    !Number.isSafeInteger(parsed) ||
    parsed < 1 ||
    parsed > MAX_FINGERPRINT_SEED
  ) {
    throw new VergeConfigError(
      `option \`--fingerprint-seed <seed>\` must be a positive 32-bit integer (1..${MAX_FINGERPRINT_SEED})`,
    );
  }
  return parsed;
}

function parseJsonObjectOption(
  name: string,
  value: string | undefined,
): JsonObject | undefined {
  if (!value) return undefined;
  try {
    const parsed = JSON.parse(value) as unknown;
    if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") {
      throw new Error("expected object");
    }
    return parsed as JsonObject;
  } catch {
    throw new VergeConfigError(`option \`${name}\` must be valid JSON object`);
  }
}

function parseJsonValueOption<T>(name: string, value: string): T {
  try {
    return JSON.parse(value) as T;
  } catch {
    throw new VergeConfigError(`option \`${name}\` must be valid JSON`);
  }
}

async function readJsonFile<T>(path: string, label: string): Promise<T> {
  try {
    const content = await readFile(path, "utf8");
    return JSON.parse(content) as T;
  } catch {
    throw new VergeConfigError(`${label} must be a readable JSON file`);
  }
}

async function writeOutputFile(
  path: string,
  data: Uint8Array | string,
): Promise<string> {
  const target = resolve(path);
  await mkdir(dirname(target), { recursive: true });
  await writeFile(target, data);
  return target;
}

async function writeSecretJsonFile(
  path: string,
  payload: unknown,
): Promise<string> {
  const target = resolve(path);
  const parent = dirname(target);
  await mkdir(parent, { recursive: true });
  const tempPath = resolve(
    parent,
    `.${basename(target)}.${process.pid}.${randomBytes(8).toString("hex")}.tmp`,
  );
  const flags = fsConstants.O_WRONLY | fsConstants.O_CREAT | fsConstants.O_EXCL;
  let handle: Awaited<ReturnType<typeof open>> | null = null;
  try {
    handle = await open(tempPath, flags, 0o600);
    await handle.writeFile(`${JSON.stringify(payload, null, 2)}\n`, "utf8");
    await handle.chmod(0o600);
    await handle.sync();
    await handle.close();
    handle = null;
    await rename(tempPath, target);
    return target;
  } catch (error) {
    if (handle !== null) {
      await handle.close().catch(() => {});
    }
    await unlink(tempPath).catch(() => {});
    throw error;
  }
}

function parseStateImportMode(
  name: "--mode" | "--state-mode",
  value: string | undefined,
): StateImportMode {
  if (value === undefined) return "merge";
  if (value === "merge" || value === "replace") return value;
  throw new VergeConfigError(`option \`${name}\` must be 'merge' or 'replace'`);
}

function isValidHttpOrigin(value: unknown): boolean {
  if (typeof value !== "string" || value.length === 0) return false;
  if (/[/?#]/.test(value.replace(/^https?:\/\//i, ""))) return false;
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
    if (!parsed.hostname) return false;
    if (parsed.username || parsed.password || parsed.search || parsed.hash) return false;
    return parsed.pathname === "/";
  } catch {
    return false;
  }
}

async function loadStateFile(path: string, label: string): Promise<SessionState> {
  const parsed = await readJsonFile<unknown>(path, label);
  if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") {
    throw new VergeConfigError(`${label} must contain a JSON object`);
  }
  const record = parsed as Record<string, unknown>;
  if (record.version !== undefined && record.version !== 1) {
    throw new VergeConfigError(`${label} 'version' must be 1`);
  }
  if (record.cookies !== undefined) {
    if (!Array.isArray(record.cookies)) {
      throw new VergeConfigError(`${label} 'cookies' must be a list`);
    }
    for (let i = 0; i < record.cookies.length; i += 1) {
      const cookie = record.cookies[i];
      if (!cookie || Array.isArray(cookie) || typeof cookie !== "object") {
        throw new VergeConfigError(`${label} 'cookies[${i}]' must be an object`);
      }
      const c = cookie as Record<string, unknown>;
      if (typeof c.name !== "string" || c.name.length === 0) {
        throw new VergeConfigError(`${label} 'cookies[${i}].name' must be a non-empty string`);
      }
      if (typeof c.domain !== "string" || c.domain.length === 0) {
        throw new VergeConfigError(`${label} 'cookies[${i}].domain' must be a non-empty string`);
      }
      if (c.value !== undefined && typeof c.value !== "string") {
        throw new VergeConfigError(`${label} 'cookies[${i}].value' must be a string`);
      }
    }
  }
  if (record.origins !== undefined) {
    if (!Array.isArray(record.origins)) {
      throw new VergeConfigError(`${label} 'origins' must be a list`);
    }
    for (let i = 0; i < record.origins.length; i += 1) {
      const entry = record.origins[i];
      if (!entry || Array.isArray(entry) || typeof entry !== "object") {
        throw new VergeConfigError(`${label} 'origins[${i}]' must be an object`);
      }
      const o = entry as Record<string, unknown>;
      if (!isValidHttpOrigin(o.origin)) {
        throw new VergeConfigError(
          `${label} 'origins[${i}].origin' must be a valid http:// or https:// origin`,
        );
      }
      if (o.localStorage !== undefined) {
        if (!Array.isArray(o.localStorage)) {
          throw new VergeConfigError(`${label} 'origins[${i}].localStorage' must be a list`);
        }
        for (let j = 0; j < o.localStorage.length; j += 1) {
          const item = o.localStorage[j];
          if (!item || Array.isArray(item) || typeof item !== "object") {
            throw new VergeConfigError(
              `${label} 'origins[${i}].localStorage[${j}]' must be an object`,
            );
          }
          const kv = item as Record<string, unknown>;
          if (typeof kv.name !== "string") {
            throw new VergeConfigError(
              `${label} 'origins[${i}].localStorage[${j}].name' must be a string`,
            );
          }
          if (kv.value !== undefined && typeof kv.value !== "string") {
            throw new VergeConfigError(
              `${label} 'origins[${i}].localStorage[${j}].value' must be a string`,
            );
          }
        }
      }
    }
  }
  return record as unknown as SessionState;
}

async function loadCliVersion(): Promise<string> {
  try {
    const packageJsonPath = new URL("../../package.json", import.meta.url);
    const content = await readFile(packageJsonPath, "utf8");
    const parsed = JSON.parse(content) as { version?: unknown };
    return typeof parsed.version === "string"
      ? parsed.version
      : FALLBACK_VERSION;
  } catch {
    return FALLBACK_VERSION;
  }
}

function createCli(
  clientFactory: (options: VergeClientOptions) => VergeClient,
  version: string,
) {
  const cli = cac("verge-browser");
  cli.help();
  cli.version(version);

  cli
    .option("--base-url <url>", "API base URL")
    .option("--token <token>", "API bearer token")
    .option("--json", "Emit JSON output");

  cli
    .command("sandbox <action> [idOrAlias]", "Manage sandboxes")
    .usage(
      "verge-browser sandbox <list|ls|create|get|update|pause|resume|rm|cdp|session|restart> [idOrAlias] [options]",
    )
    .option("--alias <alias>", "Sandbox alias")
    .option("--kind <kind>", "Sandbox kind: xvfb_vnc or xpra")
    .option(
      "--browser-engine <engine>",
      "Browser engine: chromium, cloakbrowser, camoufox or fingerprint-chromium",
    )
    .option(
      "--fingerprint-seed <seed>",
      "Positive 32-bit fingerprint seed (fingerprint-chromium only)",
    )
    .option("--width <width>", "Viewport width in pixels", { type: ["number"] })
    .option("--height <height>", "Viewport height in pixels", {
      type: ["number"],
    })
    .option("--default-url <url>", "Default browser URL")
    .option("--timezone <timezone>", "IANA timezone, e.g. Asia/Shanghai or America/New_York")
    .option("--locale <locale>", "Browser locale, e.g. en-US or zh-CN")
    .option("--enable-gpu", "Enable GPU acceleration (WebGL)")
    .option("--image <image>", "Runtime image override")
    .option("--metadata <json>", "Sandbox metadata as JSON object")
    .option("--mode <mode>", "Ticket mode: one_time, reusable, or permanent")
    .option("--ttl-sec <seconds>", "Ticket lifetime in seconds", { type: ["number"] })
    .option("--state-file <path>", "Import session state JSON file after sandbox creation")
    .option("--state-mode <mode>", "State import mode: merge or replace")
    .option("--restore-url <url>", "URL to open after importing session state")
    .action(
      async (
        action: string,
        idOrAlias: string | undefined,
        options: SandboxOptions,
      ) => {
        const client = clientFactory(toClientOptions(options));
        if (action === "list" || action === "ls") {
          return client.listSandboxes();
        }
        if (action === "create") {
          const width = parseDimensionOption("--width", options.width);
          const height = parseDimensionOption("--height", options.height);
          const fingerprintSeed = parseFingerprintSeedOption(
            options.fingerprintSeed,
          );
          const metadata = parseJsonObjectOption(
            "--metadata",
            options.metadata,
          );
          const stateMode = parseStateImportMode("--state-mode", options.stateMode);
          const statePayload = options.stateFile
            ? await loadStateFile(options.stateFile, "option `--state-file`")
            : undefined;
          let sandbox = await client.createSandbox({
            ...(options.alias ? { alias: options.alias } : {}),
            ...(options.kind ? { kind: options.kind } : { kind: "xvfb_vnc" }),
            ...(options.browserEngine ? { browser_engine: options.browserEngine } : {}),
            ...(fingerprintSeed !== undefined ? { fingerprint_seed: fingerprintSeed } : {}),
            ...(width !== undefined ? { width } : {}),
            ...(height !== undefined ? { height } : {}),
            ...(options.timezone ? { timezone: options.timezone } : {}),
            ...(options.locale ? { locale: options.locale } : {}),
            ...(options.defaultUrl ? { default_url: options.defaultUrl } : {}),
            ...(options.enableGpu !== undefined ? { enable_gpu: options.enableGpu } : {}),
            ...(options.image ? { image: options.image } : {}),
            ...(metadata ? { metadata } : {}),
          });
          if (statePayload !== undefined) {
            const sandboxId = sandbox.id;
            try {
              if (sandbox.status === "STARTING") {
                sandbox = await client.waitForSandboxReady(sandboxId);
              }
              const stateImport = await client.importState(sandboxId, statePayload, {
                mode: stateMode,
                ...(options.restoreUrl ? { restore_url: options.restoreUrl } : {}),
              });
              return { ...sandbox, state_import: stateImport };
            } catch (error) {
              if (error instanceof VergeError) {
                const ErrorCtor = error.constructor as new (message: string) => VergeError;
                throw new ErrorCtor(
                  `sandbox '${sandboxId}' was created, but state import failed: ${error.message}`,
                );
              }
              throw error;
            }
          }
          return sandbox;
        }

        if (!idOrAlias) {
          throw new VergeConfigError("missing <id-or-alias>");
        }
        if (action === "get") return client.getSandbox(idOrAlias);
        if (action === "update") {
          const metadata = parseJsonObjectOption(
            "--metadata",
            options.metadata,
          );
          if (!options.alias && !metadata) {
            throw new VergeConfigError(
              "missing update fields; pass --alias and/or --metadata",
            );
          }
          return client.updateSandbox(idOrAlias, {
            ...(options.alias !== undefined ? { alias: options.alias } : {}),
            ...(metadata ? { metadata } : {}),
          });
        }
        if (action === "pause") return client.pauseSandbox(idOrAlias);
        if (action === "resume") return client.resumeSandbox(idOrAlias);
        if (action === "rm") return client.deleteSandbox(idOrAlias);
        if (action === "cdp") {
          const ttlSec = parseDimensionOption("--ttl-sec", options.ttlSec);
          return client.getCdpInfo(idOrAlias, {
            ...(options.mode ? { mode: options.mode } : {}),
            ...(ttlSec !== undefined ? { ttl_sec: ttlSec } : {}),
          });
        }
        if (action === "session") {
          const ttlSec = parseDimensionOption("--ttl-sec", options.ttlSec);
          return client.getSessionUrl(idOrAlias, {
            ...(options.mode ? { mode: options.mode } : {}),
            ...(ttlSec !== undefined ? { ttl_sec: ttlSec } : {}),
          });
        }
        if (action === "restart") return client.restartBrowser(idOrAlias);
        throw new VergeConfigError(`unsupported sandbox command: ${action}`);
      },
    );

  cli
    .command(
      "browser <action> <idOrAlias> [...args]",
      "Inspect or control the browser inside a sandbox",
    )
    .usage("verge-browser browser <screenshot|actions|open|snapshot|click|fill|press|text|tabs|switch|url|title|upload> <idOrAlias> [args] [options]")
    .option("--type <type>", "Screenshot type: window or page")
    .option("--format <format>", "Screenshot format: png, jpeg, or webp")
    .option(
      "--target-id <targetId>",
      "Optional CDP target id for page screenshots",
    )
    .option("--output <path>", "Write screenshot bytes to a file")
    .option("--tab <name>", "Camoufox tab name")
    .option("-i, --interactive", "Interactive snapshot only")
    .option("--selector <css>", "Scope snapshot to selector")
    .option("--input <file>", "JSON file for browser actions payload")
    .option("--payload <json>", "Inline JSON payload for browser actions")
    .action(
      async (
        action: string,
        idOrAlias: string,
        args: string[],
        options: BrowserScreenshotOptions & BrowserActionsOptions & {tab?: string; interactive?: boolean; selector?: string},
      ) => {
        const client = clientFactory(toClientOptions(options));
        if (action === "screenshot") {
          const screenshot = await client.getBrowserScreenshot(idOrAlias, {
            ...(options.type ? { type: options.type } : {}),
            ...(options.format ? { format: options.format } : {}),
            ...(options.targetId ? { target_id: options.targetId } : {}),
          });
          if (options.output) {
            const target = await writeOutputFile(
              options.output,
              Buffer.from(screenshot.data_base64, "base64"),
            );
            return { ...screenshot, output: target };
          }
          return screenshot;
        }
        if (action === "actions") {
          const payload = await loadBrowserActionsPayload(options);
          return client.executeBrowserActions(idOrAlias, payload);
        }
        const fields: Record<string, string[]> = {
          open: ["url"], snapshot: [], click: ["ref"], fill: ["ref", "text"],
          press: ["key"], text: ["target"], tabs: [], switch: ["index"],
          url: [], title: [], upload: ["selector", "path"],
        };
        const expected = fields[action];
        if (!expected || args.length !== expected.length) {
          throw new VergeConfigError(`Invalid arguments for browser ${action}`);
        }
        const payload: Record<string, string | number | boolean> = {action, tab: options.tab ?? "default"};
        expected.forEach((field, index) => { payload[field] = field === "index" ? Number(args[index]) : args[index]!; });
        if (options.interactive) payload.interactive = true;
        if (options.selector) payload.selector = options.selector;
        return client.browserCommand(idOrAlias, payload);
      },
    );

  cli
    .command(
      "files <action> <idOrAlias> [path]",
      "Manage sandbox workspace files",
    )
    .usage(
      "verge-browser files <list|read|write|upload|download|rm> <idOrAlias> [path] [options]",
    )
    .option("--content <text>", "Inline text content for file writes")
    .option("--overwrite", "Overwrite existing files")
    .option("--output <path>", "Local output path for downloads")
    .action(
      async (
        action: string,
        idOrAlias: string,
        path: string | undefined,
        options: FileWriteOptions & FileDownloadOptions,
      ) => {
        const client = clientFactory(toClientOptions(options));
        if (action === "list") {
          return client.listFiles(idOrAlias, path ?? "/workspace");
        }
        if (!path) {
          throw new VergeConfigError("missing <path>");
        }
        if (action === "read") {
          const file = await client.readFile(idOrAlias, path);
          return options.json ? file : file.content;
        }
        if (action === "write") {
          if (options.content === undefined) {
            throw new VergeConfigError("missing required option --content");
          }
          return client.writeFile(idOrAlias, {
            path,
            content: options.content,
            overwrite: Boolean(options.overwrite),
          });
        }
        if (action === "upload") {
          const localPath = resolve(path);
          const bytes = await readFile(localPath);
          return client.uploadFile(idOrAlias, {
            filename: basename(localPath),
            data: bytes,
          });
        }
        if (action === "download") {
          const file = await client.downloadFile(idOrAlias, path);
          if (options.output) {
            const target = await writeOutputFile(options.output, file.data);
            return {
              path: file.path,
              output: target,
              contentType: file.contentType,
            };
          }
          return {
            path: file.path,
            contentType: file.contentType,
            data_base64: Buffer.from(file.data).toString("base64"),
          };
        }
        if (action === "rm") {
          return client.deleteFile(idOrAlias, path);
        }
        throw new VergeConfigError(`unsupported files command: ${action}`);
      },
    );

  cli
    .command(
      "state <action> <idOrAlias>",
      "Export or import browser session state (cookies & localStorage)",
    )
    .usage(
      "verge-browser state <export|import> <idOrAlias> [options]",
    )
    .option("--output <path>", "Write exported session state to file (0600)")
    .option("--input <file>", "Read session state JSON from file")
    .option("--mode <mode>", "State import mode: merge or replace")
    .option("--restore-url <url>", "URL to navigate to after importing state")
    .option("--no-local-storage", "Skip localStorage during export or import")
    .action(
      async (
        action: string,
        idOrAlias: string,
        options: StateOptions,
      ) => {
        const client = clientFactory(toClientOptions(options));
        const useLocalStorage = options.localStorage !== false;
        if (action === "export") {
          const exported = await client.exportState(idOrAlias, {
            include_local_storage: useLocalStorage,
          });
          if (options.output) {
            const target = await writeSecretJsonFile(options.output, exported);
            return {
              output: target,
              browser_engine: exported.browser_engine ?? null,
              cookies: exported.cookies.length,
              origins: (exported.origins ?? []).length,
              urls: exported.urls ?? [],
            };
          }
          return exported;
        }
        if (action === "import") {
          if (!options.input) {
            throw new VergeConfigError("missing required option --input");
          }
          const mode = parseStateImportMode("--mode", options.mode);
          const statePayload = await loadStateFile(options.input, "option `--input`");
          return client.importState(idOrAlias, statePayload, {
            mode,
            inject_local_storage: useLocalStorage,
            ...(options.restoreUrl ? { restore_url: options.restoreUrl } : {}),
          });
        }
        throw new VergeConfigError(`unsupported state command: ${action}`);
      },
    );

  return cli;
}

async function loadBrowserActionsPayload(
  options: BrowserActionsOptions,
): Promise<BrowserActionsPayload> {
  if (options.input) {
    return readJsonFile<BrowserActionsPayload>(
      options.input,
      "option `--input`",
    );
  }
  if (options.payload) {
    return parseJsonValueOption<BrowserActionsPayload>(
      "--payload",
      options.payload,
    );
  }
  throw new VergeConfigError(
    "missing browser actions payload; pass --input or --payload",
  );
}

function toClientOptions(options: GlobalOptions): VergeClientOptions {
  return {
    ...(options.baseUrl ? { baseUrl: options.baseUrl } : {}),
    ...(options.token ? { token: options.token } : {}),
  };
}

function validateGlobalOptionValues(argv: string[]): void {
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === undefined) continue;
    if (arg.startsWith("--fingerprint-seed=")) {
      parseFingerprintSeedOption(arg.slice("--fingerprint-seed=".length));
      continue;
    }
    const optionName = VALUE_OPTIONS.get(arg);
    if (!optionName) continue;

    const next = argv[index + 1];
    const afterNext = argv[index + 2];
    const valueLooksMissing =
      next === undefined ||
      next.startsWith("--") ||
      (TOP_LEVEL_COMMANDS.has(next) && afterNext !== undefined);
    if (valueLooksMissing) {
      throw new VergeConfigError(`option \`${optionName}\` value is missing`);
    }
    if (arg === "--fingerprint-seed") {
      parseFingerprintSeedOption(next);
    }
    index += 1;
  }
}

function emitResult(result: unknown, jsonOutput: boolean, io: CliIo): void {
  if (result === undefined) return;
  if (jsonOutput) {
    io.stdout.log(JSON.stringify(result, null, 2));
    return;
  }
  io.stdout.log(formatPlainText(result));
}

function formatPlainText(value: unknown, indent = 0): string {
  const prefix = "  ".repeat(indent);

  if (value === null || value === undefined) {
    return "null";
  }
  if (typeof value === "string") {
    return formatStringValue(value, indent);
  }
  if (
    typeof value === "number" ||
    typeof value === "boolean" ||
    typeof value === "bigint"
  ) {
    return String(value);
  }
  if (Array.isArray(value)) {
    if (value.length === 0) return `${prefix}(empty)`;
    return value
      .map((item) => {
        if (isPrimitive(item)) {
          return `${prefix}- ${formatScalar(item)}`;
        }
        const rendered = formatPlainText(item, indent + 1).split("\n");
        const [first = "", ...rest] = rendered;
        return [
          `${prefix}- ${first}`,
          ...rest.map((line) => `${prefix}  ${line}`),
        ].join("\n");
      })
      .join("\n");
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    if (entries.length === 0) return `${prefix}(empty)`;
    return entries
      .map(([key, child]) => formatObjectEntry(key, child, indent))
      .join("\n");
  }
  return String(value);
}

function formatObjectEntry(
  key: string,
  value: unknown,
  indent: number,
): string {
  const prefix = "  ".repeat(indent);
  if (isPrimitive(value)) {
    return `${prefix}${key}: ${formatScalar(value)}`;
  }
  const rendered = formatPlainText(value, indent + 1);
  return `${prefix}${key}:\n${rendered}`;
}

function formatStringValue(value: string, indent: number): string {
  if (!value.includes("\n")) return value;
  const prefix = "  ".repeat(indent);
  const block = value
    .split("\n")
    .map((line) => `${prefix}  ${line}`)
    .join("\n");
  return `|\n${block}`;
}

function formatScalar(value: unknown): string {
  if (value === null || value === undefined) return "null";
  if (typeof value === "string")
    return value.includes("\n") ? JSON.stringify(value) : value;
  return String(value);
}

function isPrimitive(
  value: unknown,
): value is string | number | boolean | null | undefined | bigint {
  return (
    value === null ||
    value === undefined ||
    ["string", "number", "boolean", "bigint"].includes(typeof value)
  );
}

function emitError(
  message: string,
  code: number,
  jsonOutput: boolean,
  io: CliIo,
): number {
  const payload = { ok: false, error: message, exit_code: code };
  if (jsonOutput) {
    io.stderr.error(JSON.stringify(payload, null, 2));
  } else {
    io.stderr.error(message);
  }
  return code;
}

function handleError(error: unknown, jsonOutput: boolean, io: CliIo): number {
  if (error instanceof VergeConfigError)
    return emitError(error.message, EXIT_CONFIG, jsonOutput, io);
  if (error instanceof VergeAuthError)
    return emitError(error.message, EXIT_AUTH, jsonOutput, io);
  if (error instanceof VergeNotFoundError)
    return emitError(error.message, EXIT_NOT_FOUND, jsonOutput, io);
  if (error instanceof VergeConflictError)
    return emitError(error.message, EXIT_CONFLICT, jsonOutput, io);
  if (error instanceof VergeValidationError)
    return emitError(error.message, EXIT_VALIDATION, jsonOutput, io);
  if (error instanceof VergeServerError)
    return emitError(error.message, EXIT_SERVER, jsonOutput, io);
  if (error instanceof Error && error.name === "CACError")
    return emitError(error.message, EXIT_CONFIG, jsonOutput, io);
  if (error instanceof Error)
    return emitError(error.message, EXIT_SERVER, jsonOutput, io);
  return emitError("unknown error", EXIT_SERVER, jsonOutput, io);
}

export async function runCli({
  argv,
  clientFactory = (options) => new VergeClient(options),
  io = defaultIo,
}: RunCliOptions): Promise<number> {
  const version = await loadCliVersion();
  const cli = createCli(clientFactory, version);

  try {
    validateGlobalOptionValues(argv);
    cli.parse(["node", "verge-browser", ...argv], { run: false });
    const matched = cli.matchedCommand;
    const options = cli.options as GlobalOptions;
    if (options.help || options.version) {
      return EXIT_OK;
    }
    if (!matched) {
      if (cli.args.length === 0) {
        cli.outputHelp();
        return EXIT_CONFIG;
      }
      throw new VergeConfigError(`unsupported command: ${cli.args.join(" ")}`);
    }

    const action = matched.commandAction;
    if (!action) {
      throw new VergeConfigError(`unsupported command: ${matched.rawName}`);
    }

    matched.checkRequiredArgs();
    matched.checkUnknownOptions();
    matched.checkOptionValue();

    const positionalArgs: Array<string | string[] | undefined> = [...cli.args];
    const variadicIndex = matched.args.findIndex((arg) => arg.variadic);
    if (variadicIndex >= 0) {
      positionalArgs.splice(variadicIndex, positionalArgs.length, cli.args.slice(variadicIndex));
    }
    while (positionalArgs.length < matched.args.length) {
      positionalArgs.push(undefined);
    }

    const result = await action.apply(matched, [...positionalArgs, options]);
    const forceJson =
      matched.name === "state" &&
      positionalArgs[0] === "export" &&
      !(options as StateOptions).output;
    emitResult(result, Boolean(options.json) || forceJson, io);
    return EXIT_OK;
  } catch (error) {
    return handleError(error, argv.includes("--json"), io);
  }
}

export async function main(argv: string[]): Promise<number> {
  return runCli({ argv });
}

const isMainModule = (): boolean => {
  if (!process.argv[1]) return false;
  const entry = basename(process.argv[1]).toLowerCase();
  return entry === "cli.js" || entry === "verge-browser" || entry === "verge-browser.cmd";
};

if (isMainModule()) {
  main(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  });
}

import {
  Client,
  StreamableHTTPClientTransport,
  type CallToolResult,
  type Tool,
} from "@modelcontextprotocol/client";
import {
  fromJsonSchema,
  McpServer,
  type JSONValue,
  type RegisteredTool,
} from "@modelcontextprotocol/server";
import { serveStdio } from "@modelcontextprotocol/server/stdio";
import { createHash, randomUUID } from "node:crypto";
import { lstat, mkdir, readFile, rename, unlink, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { isAbsolute, join, resolve as resolvePath } from "node:path";
import { parseArgs } from "node:util";
import { pathToFileURL } from "node:url";

const MODERN_PROTOCOL_VERSION = "2026-07-28";
const DEFAULT_REQUEST_TIMEOUT_MS = 120_000;
const MAX_REQUEST_TIMEOUT_MS = 1_860_000;
const DEFAULT_STARTUP_RETRY_MS = 10_000;
const MAX_STARTUP_RETRY_MS = 25_000;
const RETRY_BASE_DELAY_MS = 250;
const RETRY_MAX_DELAY_MS = 2_000;
const RETRY_ATTEMPT_TIMEOUT_MS = 5_000;
const RECONNECT_TIMEOUT_MS = 10_000;
const TOOL_CACHE_SCHEMA_VERSION = 1;
const MAX_ERROR_TEXT = 4_096;
const MAX_DIAGNOSTIC_FIELD = 64;
const MAX_DIAGNOSTIC_LINE = 512;
const ENV_NAME = /^[A-Z][A-Z0-9_]*$/;
const TRANSIENT_ERROR_CODES = new Set([
  "ECONNREFUSED",
  "ECONNRESET",
  "ECONNABORTED",
  "ETIMEDOUT",
  "EPIPE",
  "EHOSTUNREACH",
  "ENETUNREACH",
  "EAI_AGAIN",
  "ENOTFOUND",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_SOCKET",
]);
const READ_ONLY_MEMORY_TOOLS = new Set(["memory_recall", "memory_banks"]);

export const SERVER_VERSION_POLICIES = ["strict", "same-major", "any"] as const;
export type ServerVersionPolicy = (typeof SERVER_VERSION_POLICIES)[number];
const DEFAULT_SERVER_VERSION_POLICY: ServerVersionPolicy = "same-major";

// Strict SemVer 2.0.0 grammar; anything else (leading zeros, missing patch,
// "v" prefixes, opaque strings) is not interpretable by the same-major policy.
const SEMVER = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$/;

export interface Semver {
  // Canonical decimal strings, compared exactly: SemVer digit components are
  // unbounded and Number() would lose precision on huge components.
  major: string;
  minor: string;
  patch: string;
  prerelease: string;
  build: string;
}

export function parseServerVersion(value: unknown): Semver | null {
  if (typeof value !== "string") {
    return null;
  }
  const match = SEMVER.exec(value);
  if (!match) {
    return null;
  }
  const major = match[1];
  const minor = match[2];
  const patch = match[3];
  if (major === undefined || minor === undefined || patch === undefined) {
    // Unreachable: a full match always captures the three components.
    return null;
  }
  return {
    major,
    minor,
    patch,
    prerelease: match[4] ?? "",
    build: match[5] ?? "",
  };
}

export interface IdentityDecision {
  ok: boolean;
  kind: "match" | "drift" | "reject";
  // For kind "drift": a bounded operator notice. For kind "reject": the
  // fail-closed reason. Empty for an exact match.
  detail: string;
}

/** Escape terminal/log control characters (C0, DEL, C1) to literal text. */
function escapeControlCharacters(text: string): string {
  return text.replace(
    /[\u0000-\u001f\u007f-\u009f]/g,
    (character) =>
      `\\u${character.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
}

/** Redact a token, escape terminal/log control characters, then bound length. */
export function safeDiagnosticText(
  value: unknown,
  token: string,
  maxLen = MAX_DIAGNOSTIC_FIELD,
): string {
  const raw =
    value === undefined || value === null
      ? "not advertised"
      : value === ""
        ? "empty"
        : String(value);
  const redacted = token ? raw.replaceAll(token, "<redacted>") : raw;
  const escaped = escapeControlCharacters(redacted);
  if (escaped.length <= maxLen) {
    return escaped;
  }
  return maxLen > 1
    ? `${escaped.slice(0, maxLen - 1)}\u2026`
    : escaped.slice(0, maxLen);
}

function diagnosticField(value: unknown, token: string): string {
  return safeDiagnosticText(value, token, MAX_DIAGNOSTIC_FIELD);
}

function identityFailure(
  reason: string,
  clientVersion: string,
  remoteName: unknown,
  remoteVersion: unknown,
  policy: ServerVersionPolicy,
  token: string,
  protocolVersion: unknown,
): string {
  const endpointSummary =
    remoteName === undefined || remoteName === null
      ? "endpoint not advertised"
      : `endpoint ${diagnosticField(remoteName, token)} ${diagnosticField(remoteVersion, token)}`;
  return `controller identity mismatch: ${reason} (client anvil-serving ${diagnosticField(clientVersion, token)}; ${endpointSummary}; protocol: ${diagnosticField(protocolVersion, token)}; policy: ${policy})`;
}

/**
 * Evaluate the endpoint serverInfo against the client's installed version.
 * The name check is unconditional across policies; the version gate depends
 * on the policy. Remote-sourced fields are bounded and control-escaped here so
 * no controller-supplied string can forge log lines or carry a token echo
 * into operator-visible output.
 */
export function checkServerIdentity(
  remoteName: unknown,
  remoteVersion: unknown,
  clientVersion: string,
  policy: ServerVersionPolicy,
  token = "",
  protocolVersion: unknown = MODERN_PROTOCOL_VERSION,
): IdentityDecision {
  if (remoteName !== "anvil-serving") {
    return {
      ok: false,
      kind: "reject",
      detail: identityFailure(
        remoteName === undefined || remoteName === null
          ? "endpoint did not advertise serverInfo"
          : `endpoint identified as "${diagnosticField(remoteName, token)}", expected anvil-serving`,
        clientVersion,
        remoteName,
        remoteVersion,
        policy,
        token,
        protocolVersion,
      ),
    };
  }
  if (typeof remoteVersion === "string" && remoteVersion === clientVersion) {
    if (policy === "same-major") {
      // Validate the grammar even for identical versions: an opaque string
      // that happens to match is not a verified compatibility claim.
      if (!parseServerVersion(clientVersion) || !parseServerVersion(remoteVersion)) {
        return {
          ok: false,
          kind: "reject",
          detail: identityFailure(
            "version not interpretable under policy same-major; pass --server-version-policy strict or any to override",
            clientVersion,
            remoteName,
            remoteVersion,
            policy,
            token,
            protocolVersion,
          ),
        };
      }
    }
    return { ok: true, kind: "match", detail: "" };
  }
  if (policy === "strict") {
    return {
      ok: false,
      kind: "reject",
      detail: identityFailure(
        "endpoint version does not match the exact installed-version pin",
        clientVersion,
        remoteName,
        remoteVersion,
        policy,
        token,
        protocolVersion,
      ),
    };
  }
  const notice = `notice: controller endpoint anvil-serving ${diagnosticField(remoteVersion, token)} differs from client anvil-serving ${diagnosticField(clientVersion, token)} (protocol: ${diagnosticField(protocolVersion, token)}; policy: ${policy}; continuing)`;
  if (policy === "any") {
    return { ok: true, kind: "drift", detail: notice };
  }
  // same-major: both sides must be interpretable SemVer; major must match;
  // 0.x is pre-stability, so major.minor must match there as well. Prerelease
  // and build metadata are validated by grammar but do not affect the
  // compatibility decision.
  const client = parseServerVersion(clientVersion);
  const endpoint = parseServerVersion(remoteVersion);
  if (!client || !endpoint) {
    return {
      ok: false,
      kind: "reject",
      detail: identityFailure(
        "version not interpretable under policy same-major; pass --server-version-policy strict or any to override",
        clientVersion,
        remoteName,
        remoteVersion,
        policy,
        token,
        protocolVersion,
      ),
    };
  }
  const compatible =
    client.major === endpoint.major &&
    (client.major !== "0" || client.minor === endpoint.minor);
  if (!compatible) {
    return {
      ok: false,
      kind: "reject",
      detail: identityFailure(
        "endpoint version falls outside the policy range",
        clientVersion,
        remoteName,
        remoteVersion,
        policy,
        token,
        protocolVersion,
      ),
    };
  }
  return { ok: true, kind: "drift", detail: notice };
}

interface BridgeOptions {
  controllerUrl: URL;
  authEnv: string;
  token: string;
  serverVersion: string;
  serverVersionPolicy: ServerVersionPolicy;
  executionContext: Record<string, string> | undefined;
  startupRetryMs: number;
  toolCacheDir: string | null;
}

interface CachedToolCatalog {
  schemaVersion: number;
  controllerUrl: string;
  protocolVersion: string;
  tools: Tool[];
}

interface LiveSession {
  remote: Client;
  toolsByName: Map<string, Tool>;
  inFlight: number;
  retired: boolean;
}

function errorChain(error: unknown): Array<Record<string, unknown> | string> {
  const chain: Array<Record<string, unknown> | string> = [];
  const seen = new Set<unknown>();
  let current: unknown = error;
  while (current !== undefined && current !== null && chain.length < 6) {
    if (seen.has(current)) break;
    seen.add(current);
    if (typeof current === "object") {
      const record = current as Record<string, unknown>;
      chain.push(record);
      current = record.cause;
    } else {
      chain.push(String(current));
      break;
    }
  }
  return chain;
}

function extractHttpStatus(record: Record<string, unknown>): number | null {
  for (const field of ["status", "statusCode", "httpStatus"]) {
    const value = record[field];
    if (typeof value === "number" && Number.isInteger(value) && value >= 100 && value <= 599) {
      return value;
    }
  }
  if (typeof record.response === "object" && record.response !== null) {
    const nested = (record.response as Record<string, unknown>).status;
    if (typeof nested === "number" && Number.isInteger(nested) && nested >= 100 && nested <= 599) {
      return nested;
    }
  }
  return null;
}

/**
 * Classify whether a startup or tool-call error is a transient transport or
 * gateway availability failure. Identity, protocol, TLS, auth, scope, and HTTP
 * 4xx errors always return false so callers fail closed without retrying or
 * consulting a cached tool catalog.
 */
export function isTransientConnectError(
  error: unknown,
  options: { allowGenericTimeout?: boolean } = {},
): boolean {
  const allowGenericTimeout = options.allowGenericTimeout === true;
  const chain = errorChain(error);
  const messages: string[] = [];
  const codes: string[] = [];
  for (const entry of chain) {
    if (typeof entry === "string") {
      messages.push(entry);
    } else {
      if (typeof entry.message === "string") {
        messages.push(entry.message);
      }
      if (typeof entry.code === "string") {
        codes.push(entry.code.toUpperCase());
      }
    }
  }
  const combined = messages.join("\n").toLowerCase();

  // Fail closed on identity, protocol, TLS/certificate, authorization, or empty-catalog errors.
  if (
    codes.some(
      (code) =>
        code.startsWith("ERR_TLS_") ||
        code.startsWith("CERT_") ||
        code.includes("SELF_SIGNED_CERT") ||
        code === "UNABLE_TO_VERIFY_LEAF_SIGNATURE" ||
        code === "UNABLE_TO_GET_ISSUER_CERT" ||
        code === "UNABLE_TO_GET_ISSUER_CERT_LOCALLY" ||
        code === "DEPTH_ZERO_SELF_SIGNED_CERT",
    ) ||
    combined.includes("controller identity mismatch") ||
    combined.includes("controller advertised no mcp tools") ||
    combined.includes("unsupported mcp protocol version") ||
    combined.includes("insufficient scope") ||
    combined.includes("insufficient_scope") ||
    combined.includes("unauthorized") ||
    combined.includes("forbidden") ||
    combined.includes("authentication_error") ||
    combined.includes("invalid or missing api key") ||
    /\bcertificate\b|\bssl\b|\btls\b|self[- ]signed/.test(combined) ||
    /-32022\b/.test(combined)
  ) {
    return false;
  }

  let sawTransientStatus = false;
  for (const entry of chain) {
    if (typeof entry !== "object") continue;
    const status = extractHttpStatus(entry);
    if (status !== null) {
      if (status >= 400 && status < 500) {
        return false;
      }
      if (status === 502 || status === 503 || status === 504) {
        sawTransientStatus = true;
      }
    }
  }
  if (/\b(?:http|status(?:\s+code)?)\s*[:=]?\s*4\d\d\b/.test(combined)) {
    return false;
  }
  if (sawTransientStatus) {
    return true;
  }
  if (
    /\b(?:http|status(?:\s+code)?)\s*[:=]?\s*(?:502|503|504)\b|\b(?:502|503|504)\s+(?:bad gateway|service unavailable|gateway timeout)\b/.test(combined)
  ) {
    return true;
  }

  if (codes.some((code) => TRANSIENT_ERROR_CODES.has(code))) {
    return true;
  }
  if (
    /\b(?:econnrefused|econnreset|econnaborted|etimedout|epipe|ehostunreach|enetunreach|eai_again|enotfound|und_err_connect_timeout|und_err_socket)\b/i.test(combined) ||
    /socket hang up|network error|connection refused|connection reset|connection closed|not connected|premature close|other side closed/i.test(combined)
  ) {
    return true;
  }
  if (allowGenericTimeout && /fetch failed|timed out|timeout|aborted/i.test(combined)) {
    return true;
  }
  return false;
}

function parseStartupRetryMs(env: NodeJS.ProcessEnv): number {
  const raw = env.ANVIL_MCP_STARTUP_RETRY_MS;
  if (raw === undefined || raw === "") {
    return DEFAULT_STARTUP_RETRY_MS;
  }
  if (!/^\d+$/.test(raw)) {
    usageError("ANVIL_MCP_STARTUP_RETRY_MS must be a non-negative integer");
  }
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isSafeInteger(parsed)) {
    usageError("ANVIL_MCP_STARTUP_RETRY_MS must be a non-negative integer");
  }
  return Math.min(MAX_STARTUP_RETRY_MS, parsed);
}

export function resolveToolCacheDir(
  controllerUrl: URL,
  env: NodeJS.ProcessEnv,
): string | null {
  if (Object.hasOwn(env, "ANVIL_MCP_TOOL_CACHE_DIR")) {
    const explicit = env.ANVIL_MCP_TOOL_CACHE_DIR ?? "";
    if (explicit === "") {
      return null;
    }
    return isAbsolute(explicit) ? explicit : resolvePath(explicit);
  }
  if (controllerUrl.pathname === "/v1/memory/mcp") {
    const xdg = env.XDG_CACHE_HOME?.trim();
    const base = xdg ? xdg : join(homedir(), ".cache");
    return join(base, "anvil-serving", "mcp-tool-cache");
  }
  return null;
}

export function toolCacheFilePath(options: {
  toolCacheDir: string;
  controllerUrl: URL;
  token: string;
  serverVersion: string;
  serverVersionPolicy: ServerVersionPolicy;
}): string {
  const tokenDigest = createHash("sha256").update(options.token).digest("hex");
  const key = createHash("sha256")
    .update(
      `${options.controllerUrl.href}\0${tokenDigest}\0${options.serverVersion}\0${options.serverVersionPolicy}`,
    )
    .digest("hex");
  return join(options.toolCacheDir, `${key}.json`);
}

function isValidCachedTool(value: unknown): value is Tool {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return false;
  }
  const record = value as Record<string, unknown>;
  if (typeof record.name !== "string" || record.name.length === 0) {
    return false;
  }
  const schema = record.inputSchema;
  return typeof schema === "object" && schema !== null && !Array.isArray(schema);
}

export async function readToolCache(
  cacheFile: string,
  expectedControllerUrl: string,
): Promise<Tool[] | null> {
  try {
    const info = await lstat(cacheFile);
    if (!info.isFile()) {
      return null;
    }
    const raw = await readFile(cacheFile, "utf8");
    const parsed = JSON.parse(raw) as Partial<CachedToolCatalog>;
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      Array.isArray(parsed) ||
      parsed.schemaVersion !== TOOL_CACHE_SCHEMA_VERSION ||
      parsed.controllerUrl !== expectedControllerUrl ||
      parsed.protocolVersion !== MODERN_PROTOCOL_VERSION ||
      !Array.isArray(parsed.tools) ||
      parsed.tools.length === 0 ||
      !parsed.tools.every(isValidCachedTool)
    ) {
      return null;
    }
    return parsed.tools;
  } catch {
    return null;
  }
}

export async function writeToolCache(
  cacheDir: string,
  cacheFile: string,
  controllerUrl: string,
  tools: Tool[],
): Promise<void> {
  const tempFile = `${cacheFile}.${process.pid}.${randomUUID()}.tmp`;
  const payload: CachedToolCatalog = {
    schemaVersion: TOOL_CACHE_SCHEMA_VERSION,
    controllerUrl,
    protocolVersion: MODERN_PROTOCOL_VERSION,
    tools,
  };
  try {
    await mkdir(cacheDir, { recursive: true, mode: 0o700 });
    await writeFile(tempFile, JSON.stringify(payload), {
      encoding: "utf8",
      mode: 0o600,
    });
    await rename(tempFile, cacheFile);
  } catch {
    await unlink(tempFile).catch(() => undefined);
  }
}

function isReadOnlyTool(tool: Tool): boolean {
  return (
    tool.annotations?.readOnlyHint === true ||
    READ_ONLY_MEMORY_TOOLS.has(tool.name)
  );
}

function usageError(message: string): never {
  throw new Error(message);
}

function parseOptions(argv: string[], env: NodeJS.ProcessEnv): BridgeOptions {
  const nodeMajor = Number.parseInt(
    process.versions.node.split(".", 1)[0] ?? "",
    10,
  );
  if (!Number.isFinite(nodeMajor) || nodeMajor < 20) {
    usageError("Node.js 20 or newer is required for remote MCP controller mode");
  }
  const parsed = parseArgs({
    args: argv,
    allowPositionals: false,
    strict: true,
    options: {
      "controller-url": { type: "string" },
      "auth-env": { type: "string" },
      "server-version": { type: "string" },
      "server-version-policy": { type: "string" },
    },
  });
  const controllerValue = parsed.values["controller-url"];
  const authEnv = parsed.values["auth-env"];
  const serverVersion = parsed.values["server-version"];
  if (!controllerValue || !authEnv || !serverVersion) {
    usageError("--controller-url, --auth-env, and --server-version are required");
  }
  const serverVersionPolicy =
    parsed.values["server-version-policy"] ?? DEFAULT_SERVER_VERSION_POLICY;
  if (!SERVER_VERSION_POLICIES.includes(serverVersionPolicy as ServerVersionPolicy)) {
    usageError(
      `--server-version-policy must be one of: ${SERVER_VERSION_POLICIES.join(", ")}`,
    );
  }
  if (!ENV_NAME.test(authEnv)) {
    usageError("auth-env must name an ENV VAR matching ^[A-Z][A-Z0-9_]*$");
  }
  const token = (env[authEnv] ?? "").trim();
  if (!token) {
    usageError("auth env var is unset or empty");
  }

  let controllerUrl: URL;
  try {
    controllerUrl = new URL(controllerValue);
  } catch {
    usageError("controller-url must be an absolute http(s) URL");
  }
  if (!["http:", "https:"].includes(controllerUrl.protocol)) {
    usageError("controller-url must use http or https");
  }
  if (controllerUrl.username || controllerUrl.password) {
    usageError("controller-url must not contain credentials");
  }
  if (controllerUrl.search || controllerUrl.hash) {
    usageError("controller-url must not contain a query string or fragment");
  }
  if (controllerUrl.hostname.toLowerCase() === "localhost") {
    usageError("use 127.0.0.1 or a private/tailnet host, not localhost");
  }
  if (controllerUrl.pathname === "/" || controllerUrl.pathname === "") {
    controllerUrl.pathname = "/mcp";
  }
  let executionContext: Record<string, string> | undefined;
  const encodedContext = env.ANVIL_MCP_EXECUTION_CONTEXT;
  if (encodedContext !== undefined) {
    try {
      const value = JSON.parse(encodedContext.length <= 1024 ? encodedContext : "");
      const fields = ["topology", "execution_host", "execution_runtime"];
      if (value === null || typeof value !== "object" || Array.isArray(value)
          || Object.keys(value).length !== fields.length
          || !fields.every((field) => typeof value[field] === "string"
            && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(value[field]))) throw new Error();
      executionContext = value;
    } catch {
      usageError("ANVIL_MCP_EXECUTION_CONTEXT must contain exactly three bounded identity fields: topology, execution_host, execution_runtime");
    }
  }
  return {
    controllerUrl,
    authEnv,
    token,
    serverVersion,
    serverVersionPolicy: serverVersionPolicy as ServerVersionPolicy,
    executionContext,
    startupRetryMs: parseStartupRetryMs(env),
    toolCacheDir: resolveToolCacheDir(controllerUrl, env),
  };
}

export function requestTimeout(argumentsValue: unknown, path = "/mcp"): number {
  // Let the memory gateway return its bounded 300-second outcome first.
  if (path === "/v1/memory/mcp") return 310_000;
  if (
    typeof argumentsValue === "object" &&
    argumentsValue !== null &&
    "timeout_seconds" in argumentsValue
  ) {
    const seconds = (argumentsValue as Record<string, unknown>).timeout_seconds;
    if (typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0) {
      return Math.min(
        MAX_REQUEST_TIMEOUT_MS,
        Math.max(DEFAULT_REQUEST_TIMEOUT_MS, (seconds + 30) * 1_000),
      );
    }
  }
  return DEFAULT_REQUEST_TIMEOUT_MS;
}

export function safeErrorText(error: unknown, token: string): string {
  const raw = error instanceof Error ? error.message : String(error);
  const redacted = token ? raw.replaceAll(token, "<redacted>") : raw;
  return escapeControlCharacters(redacted).slice(0, MAX_ERROR_TEXT);
}

function jsonObject(value: unknown): Record<string, JSONValue> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return {};
  }
  return value as Record<string, JSONValue>;
}

function toolConfig(tool: Tool) {
  return {
    ...(tool.title ? { title: tool.title } : {}),
    ...(tool.description ? { description: tool.description } : {}),
    inputSchema: fromJsonSchema<Record<string, JSONValue>>(
      tool.inputSchema as Record<string, unknown>,
    ),
    ...(tool.outputSchema
      ? {
          outputSchema: fromJsonSchema<Record<string, JSONValue>>(
            tool.outputSchema as Record<string, unknown>,
          ),
        }
      : {}),
    ...(tool.annotations ? { annotations: tool.annotations } : {}),
    ...(tool.icons ? { icons: tool.icons } : {}),
    ...(tool._meta ? { _meta: tool._meta } : {}),
  };
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolvePromise) => {
    setTimeout(resolvePromise, ms);
  });
}

function connectTimeoutError(): Error {
  return Object.assign(new Error("connect timeout"), { code: "ETIMEDOUT" });
}

async function connectOnce(
  options: BridgeOptions,
  attemptDeadlineMs: number,
  lastDriftNoticeDetail: string,
  onRemoteClose: (remote: Client) => void,
): Promise<{ session: LiveSession; tools: Tool[]; lastDriftNoticeDetail: string }> {
  const connectRemainingMs = attemptDeadlineMs - Date.now();
  if (connectRemainingMs <= 0) {
    throw connectTimeoutError();
  }
  const remote = new Client(
    {
      name: "anvil-serving-mcp-bridge",
      version: options.serverVersion,
    },
    {
      capabilities: {},
      supportedProtocolVersions: [MODERN_PROTOCOL_VERSION],
      versionNegotiation: {
        mode: { pin: MODERN_PROTOCOL_VERSION },
      },
      cachePartition: "anvil-controller",
    },
  );
  const remoteTransport = new StreamableHTTPClientTransport(
    options.controllerUrl,
    {
      authProvider: {
        token: async () => options.token,
      },
      onInsufficientScope: "throw",
    },
  );
  remote.onclose = () => {
    onRemoteClose(remote);
  };
  await remote.connect(remoteTransport, {
    timeout: connectRemainingMs,
    maxTotalTimeout: connectRemainingMs,
  });

  try {
    const remoteIdentity = remote.getServerVersion();
    const negotiatedProtocol =
      remote.getNegotiatedProtocolVersion() ?? MODERN_PROTOCOL_VERSION;
    const decision = checkServerIdentity(
      remoteIdentity?.name,
      remoteIdentity?.version,
      options.serverVersion,
      options.serverVersionPolicy,
      options.token,
      negotiatedProtocol,
    );
    if (!decision.ok) {
      usageError(decision.detail);
    }
    let nextDriftNoticeDetail = "";
    if (decision.kind === "drift") {
      nextDriftNoticeDetail = decision.detail;
      if (decision.detail !== lastDriftNoticeDetail) {
        process.stderr.write(
          `${safeDiagnosticText(decision.detail, options.token, MAX_DIAGNOSTIC_LINE)}\n`,
        );
      }
    }

    const listRemainingMs = attemptDeadlineMs - Date.now();
    if (listRemainingMs <= 0) {
      throw connectTimeoutError();
    }
    const listed = await remote.listTools(undefined, {
      cacheMode: "refresh",
      timeout: listRemainingMs,
      maxTotalTimeout: listRemainingMs,
    });
    if (listed.tools.length === 0) {
      usageError("controller advertised no MCP tools");
    }
    const toolsByName = new Map(listed.tools.map((tool) => [tool.name, tool]));
    return {
      session: { remote, toolsByName, inFlight: 0, retired: false },
      tools: listed.tools,
      lastDriftNoticeDetail: nextDriftNoticeDetail,
    };
  } catch (error) {
    await remote.close().catch(() => undefined);
    throw error;
  }
}

async function connectAndDiscover(
  options: BridgeOptions,
  retryBudgetMs: number,
  lastDriftNoticeDetail: string,
  onRemoteClose: (remote: Client) => void,
): Promise<{ session: LiveSession; tools: Tool[]; lastDriftNoticeDetail: string }> {
  if (retryBudgetMs <= 0) {
    return connectOnce(
      options,
      Date.now() + 30_000,
      lastDriftNoticeDetail,
      onRemoteClose,
    );
  }
  const deadline = Date.now() + retryBudgetMs;
  let delayMs = RETRY_BASE_DELAY_MS;
  let lastError: unknown;
  while (true) {
    const remainingMs = deadline - Date.now();
    if (remainingMs <= 0) {
      throw lastError ?? connectTimeoutError();
    }
    const attemptDeadlineMs = Date.now() + Math.min(remainingMs, RETRY_ATTEMPT_TIMEOUT_MS);
    try {
      return await connectOnce(
        options,
        attemptDeadlineMs,
        lastDriftNoticeDetail,
        onRemoteClose,
      );
    } catch (error) {
      lastError = error;
      if (!isTransientConnectError(error, { allowGenericTimeout: true })) {
        throw error;
      }
      const afterMs = deadline - Date.now();
      if (afterMs <= 0) {
        throw lastError;
      }
      await sleep(Math.min(delayMs, afterMs));
      delayMs = Math.min(delayMs * 2, RETRY_MAX_DELAY_MS);
    }
  }
}

async function buildBridge(options: BridgeOptions): Promise<McpServer> {
  const cacheFile = options.toolCacheDir
    ? toolCacheFilePath({
        toolCacheDir: options.toolCacheDir,
        controllerUrl: options.controllerUrl,
        token: options.token,
        serverVersion: options.serverVersion,
        serverVersionPolicy: options.serverVersionPolicy,
      })
    : null;

  let activeSession: LiveSession | null = null;
  let connectInFlight: Promise<LiveSession> | null = null;
  let closed = false;
  let lastDriftNoticeDetail = "";
  let initialTools: Tool[];

  const dropSession = (session: LiveSession, force = false) => {
    if (activeSession === session) {
      activeSession = null;
    }
    session.retired = true;
    if (force || session.inFlight === 0) {
      void session.remote.close().catch(() => undefined);
    }
  };

  const handleRemoteClose = (remote: Client) => {
    if (activeSession?.remote === remote) {
      dropSession(activeSession, true);
    }
  };

  try {
    const connected = await connectAndDiscover(
      options,
      options.startupRetryMs,
      lastDriftNoticeDetail,
      handleRemoteClose,
    );
    activeSession = connected.session;
    initialTools = connected.tools;
    lastDriftNoticeDetail = connected.lastDriftNoticeDetail;
    if (options.toolCacheDir && cacheFile) {
      await writeToolCache(
        options.toolCacheDir,
        cacheFile,
        options.controllerUrl.href,
        connected.tools,
      );
    }
  } catch (error) {
    if (!isTransientConnectError(error, { allowGenericTimeout: true }) || !cacheFile) {
      throw error;
    }
    const cachedTools = await readToolCache(cacheFile, options.controllerUrl.href);
    if (!cachedTools) {
      throw error;
    }
    process.stderr.write(
      "notice: controller temporarily unreachable at startup; serving cached tool catalog and deferring live identity verification until tool call\n",
    );
    initialTools = cachedTools;
  }

  const server = new McpServer(
    {
      name: "anvil-serving",
      version: options.serverVersion,
    },
    {
      capabilities: { tools: { listChanged: true } },
      instructions:
        "Operate Anvil Serving through explicit, bounded tools. " +
        "Media generation accepts named workflows only. " +
        "Mutating tools retain their dry-run, confirmation, and human gates.",
    },
  );

  const registeredTools = new Map<
    string,
    { fingerprint: string; handle: RegisteredTool }
  >();

  const ensureConnected = async (): Promise<LiveSession> => {
    if (activeSession !== null) {
      return activeSession;
    }
    if (connectInFlight !== null) {
      return connectInFlight;
    }
    const pending = (async (): Promise<LiveSession> => {
      const connected = await connectOnce(
        options,
        Date.now() + RECONNECT_TIMEOUT_MS,
        lastDriftNoticeDetail,
        handleRemoteClose,
      );
      if (closed) {
        await connected.session.remote.close().catch(() => undefined);
        throw new Error("bridge closed");
      }
      lastDriftNoticeDetail = connected.lastDriftNoticeDetail;
      activeSession = connected.session;
      syncRegisteredTools(connected.tools, true);
      if (options.toolCacheDir && cacheFile) {
        await writeToolCache(
          options.toolCacheDir,
          cacheFile,
          options.controllerUrl.href,
          connected.tools,
        );
      }
      return connected.session;
    })();
    connectInFlight = pending;
    try {
      return await pending;
    } finally {
      if (connectInFlight === pending) {
        connectInFlight = null;
      }
    }
  };

  const invokeOnSession = async (
    session: LiveSession,
    liveTool: Tool,
    args: Record<string, JSONValue>,
    argumentsValue: unknown,
    confirmed: boolean,
  ): Promise<CallToolResult> => {
    const timeout = requestTimeout(argumentsValue, options.controllerUrl.pathname);
    session.inFlight += 1;
    try {
      return await session.remote.callTool(
        {
          name: liveTool.name,
          arguments: args,
          ...(confirmed && options.executionContext
            ? { context: options.executionContext }
            : {}),
        },
        {
          timeout,
          maxTotalTimeout: timeout,
          toolDefinition: liveTool,
          ...(confirmed
            ? { headers: { "X-Anvil-Idempotency-Key": randomUUID() } }
            : {}),
        },
      );
    } finally {
      session.inFlight -= 1;
      if (session.retired && session.inFlight === 0) {
        void session.remote.close().catch(() => undefined);
      }
    }
  };

  const createToolHandler = (toolName: string) => {
    return async (argumentsValue: unknown): Promise<CallToolResult> => {
      const args = jsonObject(argumentsValue);
      const confirmed = args.confirm === true && args.dry_run !== true;
      let session: LiveSession;
      try {
        session = await ensureConnected();
      } catch (error) {
        return {
          content: [
            {
              type: "text",
              text: safeErrorText(error, options.token),
            },
          ],
          isError: true,
        };
      }
      const liveTool = session.toolsByName.get(toolName);
      if (!liveTool) {
        return {
          content: [
            {
              type: "text",
              text: "tool is not currently available from controller",
            },
          ],
          isError: true,
        };
      }
      try {
        return await invokeOnSession(
          session,
          liveTool,
          args,
          argumentsValue,
          confirmed,
        );
      } catch (error) {
        if (!isTransientConnectError(error)) {
          return {
            content: [
              {
                type: "text",
                text: safeErrorText(error, options.token),
              },
            ],
            isError: true,
          };
        }
        dropSession(session);
        // Only retry read-only, unconfirmed tools once after a transient drop;
        // never auto-replay mutating calls (e.g. memory_retain or confirm=true).
        if (!isReadOnlyTool(liveTool) || confirmed) {
          return {
            content: [
              {
                type: "text",
                text: safeErrorText(error, options.token),
              },
            ],
            isError: true,
          };
        }
        let retriedSession: LiveSession;
        try {
          retriedSession = await ensureConnected();
        } catch (retryConnectError) {
          return {
            content: [
              {
                type: "text",
                text: safeErrorText(retryConnectError, options.token),
              },
            ],
            isError: true,
          };
        }
        const retriedTool = retriedSession.toolsByName.get(toolName);
        if (!retriedTool) {
          return {
            content: [
              {
                type: "text",
                text: "tool is not currently available from controller",
              },
            ],
            isError: true,
          };
        }
        try {
          return await invokeOnSession(
            retriedSession,
            retriedTool,
            args,
            argumentsValue,
            confirmed,
          );
        } catch (retryCallError) {
          if (isTransientConnectError(retryCallError)) {
            dropSession(retriedSession);
          }
          return {
            content: [
              {
                type: "text",
                text: safeErrorText(retryCallError, options.token),
              },
            ],
            isError: true,
          };
        }
      }
    };
  };

  const syncRegisteredTools = (tools: Tool[], notifyIfChanged: boolean) => {
    let changed = false;
    const nextNames = new Set<string>();
    for (const tool of tools) {
      nextNames.add(tool.name);
      const fingerprint = JSON.stringify(tool);
      const existing = registeredTools.get(tool.name);
      if (existing && existing.fingerprint === fingerprint) {
        continue;
      }
      if (existing) {
        existing.handle.remove();
      }
      const handle = server.registerTool(
        tool.name,
        toolConfig(tool),
        createToolHandler(tool.name),
      );
      registeredTools.set(tool.name, { fingerprint, handle });
      changed = true;
    }
    for (const [name, entry] of [...registeredTools.entries()]) {
      if (!nextNames.has(name)) {
        entry.handle.remove();
        registeredTools.delete(name);
        changed = true;
      }
    }
    if (changed && notifyIfChanged && server.isConnected()) {
      try {
        server.sendToolListChanged();
      } catch {
        // Ignore notification errors if the client transport closed concurrently.
      }
    }
  };

  syncRegisteredTools(initialTools, false);

  server.server.onclose = () => {
    closed = true;
    if (activeSession !== null) {
      dropSession(activeSession, true);
    }
  };
  return server;
}

export async function main(
  argv: string[] = process.argv.slice(2),
  env: NodeJS.ProcessEnv = process.env,
): Promise<void> {
  const options = parseOptions(argv, env);
  const handle = serveStdio(() => buildBridge(options), {
    legacy: "serve",
    onerror: (error) => {
      process.stderr.write(`${safeErrorText(error, options.token)}\n`);
    },
  });
  const shutdown = async () => {
    await handle.close();
  };
  process.once("SIGINT", () => {
    void shutdown();
  });
  process.once("SIGTERM", () => {
    void shutdown();
  });
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(process.argv[1]).href
) {
  main().catch((error) => {
    const tokenNameIndex = process.argv.indexOf("--auth-env");
    const tokenName =
      tokenNameIndex >= 0 ? process.argv[tokenNameIndex + 1] : undefined;
    const token = tokenName ? (process.env[tokenName] ?? "") : "";
    process.stderr.write(`${safeErrorText(error, token)}\n`);
    process.exitCode = 2;
  });
}

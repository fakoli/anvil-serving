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
} from "@modelcontextprotocol/server";
import { serveStdio } from "@modelcontextprotocol/server/stdio";
import { randomUUID } from "node:crypto";
import { parseArgs } from "node:util";
import { pathToFileURL } from "node:url";

const MODERN_PROTOCOL_VERSION = "2026-07-28";
const DEFAULT_REQUEST_TIMEOUT_MS = 120_000;
const MAX_REQUEST_TIMEOUT_MS = 1_860_000;
const MAX_ERROR_TEXT = 4_096;
const MAX_DIAGNOSTIC_FIELD = 64;
const MAX_DIAGNOSTIC_LINE = 512;
const ENV_NAME = /^[A-Z][A-Z0-9_]*$/;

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

async function buildBridge(options: BridgeOptions): Promise<McpServer> {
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
  await remote.connect(remoteTransport, {
    timeout: 30_000,
    maxTotalTimeout: 30_000,
  });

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
    await remote.close();
    usageError(decision.detail);
  }
  if (decision.kind === "drift") {
    process.stderr.write(
      `${safeDiagnosticText(decision.detail, options.token, MAX_DIAGNOSTIC_LINE)}\n`,
    );
  }

  const listed = await remote.listTools(undefined, {
    cacheMode: "refresh",
    timeout: 30_000,
    maxTotalTimeout: 30_000,
  });
  if (listed.tools.length === 0) {
    await remote.close();
    usageError("controller advertised no MCP tools");
  }

  const server = new McpServer(
    {
      name: "anvil-serving",
      version: options.serverVersion,
    },
    {
      capabilities: { tools: {} },
      instructions:
        "Operate Anvil Serving through explicit, bounded tools. " +
        "Media generation accepts named workflows only. " +
        "Mutating tools retain their dry-run, confirmation, and human gates.",
    },
  );
  for (const tool of listed.tools) {
    server.registerTool(
      tool.name,
      toolConfig(tool),
      async (argumentsValue): Promise<CallToolResult> => {
        const args = jsonObject(argumentsValue);
        const confirmed = args.confirm === true && args.dry_run !== true;
        try {
          return await remote.callTool(
            {
              name: tool.name,
              arguments: args,
              ...(confirmed && options.executionContext ? { context: options.executionContext } : {}),
            },
            {
              timeout: requestTimeout(argumentsValue, options.controllerUrl.pathname),
              maxTotalTimeout: requestTimeout(argumentsValue, options.controllerUrl.pathname),
              toolDefinition: tool,
              ...(confirmed
                ? { headers: { "X-Anvil-Idempotency-Key": randomUUID() } }
                : {}),
            },
          );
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
      },
    );
  }
  server.server.onclose = () => {
    void remote.close();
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

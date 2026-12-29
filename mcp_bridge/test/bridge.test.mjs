import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { once } from "node:events";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { mkdtemp, readdir, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  Client as ModernClient,
} from "@modelcontextprotocol/client";
import {
  StdioClientTransport as ModernStdioClientTransport,
} from "@modelcontextprotocol/client/stdio";
import {
  Client as LegacyClient,
} from "mcp-sdk-v1/client/index.js";
import {
  StdioClientTransport as LegacyStdioClientTransport,
} from "mcp-sdk-v1/client/stdio.js";

const BRIDGE = fileURLToPath(
  new URL("../../anvil_serving/_node/mcp_proxy.mjs", import.meta.url),
);
const TOKEN = "test-controller-token";
const VERSION = "0.17.0";
const SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo";
const PROTOCOL_KEY = "io.modelcontextprotocol/protocolVersion";
const MAX_NATIVE_IMAGE_BASE64_BYTES = 8 * 1024 * 1024;
const EXECUTION_CONTEXT = { topology: "test-mesh", execution_host: "primary-node", execution_runtime: "controller-container" };

test("the distributed notice retains the pinned SDK and validator licenses", async () => {
  const notice = await readFile(new URL("../../anvil_serving/_node/THIRD_PARTY_NOTICES.txt", import.meta.url), "utf8");
  for (const name of ["@modelcontextprotocol/client", "@modelcontextprotocol/core", "@modelcontextprotocol/server", "zod"]) {
    const metadata = JSON.parse(await readFile(new URL(`../node_modules/${name}/package.json`, import.meta.url), "utf8"));
    assert.ok(notice.includes(`${name} ${metadata.version}`));
    const license = await readFile(new URL(`../node_modules/${name}/LICENSE`, import.meta.url), "utf8");
    assert.ok(notice.includes(license.trimEnd()), `${name} full license missing`);
  }
});

test("memory calls allow the gateway deadline without changing controller budgets", async () => {
  const { requestTimeout } = await import(pathToFileURL(BRIDGE).href);
  assert.equal(requestTimeout({}, "/v1/memory/mcp"), 310_000);
  assert.equal(requestTimeout({ timeout_seconds: 1800 }, "/v1/memory/mcp"), 310_000);
  assert.equal(requestTimeout({}), 120_000);
  assert.equal(requestTimeout({ timeout_seconds: 300 }), 330_000);
});

function controllerResult(id, result, meta) {
  return {
    jsonrpc: "2.0",
    id,
    result: {
      resultType: "complete",
      ...result,
      _meta: meta,
    },
  };
}

async function startController(options = {}) {
  // options.serverName === null omits serverInfo entirely (genuine missing
  // identity); options.serverVersion may be any string, including malformed.
  const meta =
    options.serverName === null
      ? {}
      : {
          [SERVER_INFO_KEY]: {
            name: options.serverName ?? "anvil-serving",
            version: options.serverVersion ?? VERSION,
          },
        };
  const requests = [];
  const toolCalls = [];
  const server = createServer(async (request, response) => {
    if (request.method === "GET") {
      response.writeHead(405, { Allow: "POST" });
      response.end();
      return;
    }
    assert.equal(request.method, "POST");
    assert.equal(request.headers.authorization, `Bearer ${TOKEN}`);
    let raw = "";
    for await (const chunk of request) {
      raw += chunk;
    }
    const body = JSON.parse(raw);
    requests.push({ body, headers: request.headers });
    assert.equal(body.params._meta[PROTOCOL_KEY], "2026-07-28");
    assert.equal(request.headers["mcp-protocol-version"], "2026-07-28");
    assert.equal(request.headers["mcp-method"], body.method);

    let payload;
    if (body.method === "server/discover") {
      payload = options.rejectDiscover
        ? {
            jsonrpc: "2.0",
            id: body.id,
            error: {
              code: -32022,
              message: "unsupported MCP protocol version",
            },
          }
        : controllerResult(body.id, {
            supportedVersions: ["2026-07-28"],
            capabilities: { tools: {} },
            instructions: "Test controller.",
            ttlMs: 30_000,
            cacheScope: "private",
          }, meta);
    } else if (body.method === "tools/list") {
      payload = controllerResult(body.id, {
        tools: [
          {
            name: "echo",
            description: "Echo a bounded string.",
            inputSchema: {
              type: "object",
              additionalProperties: false,
              properties: {
                value: { type: "string", maxLength: 32 },
                confirm: { type: "boolean" },
                dry_run: { type: "boolean" },
              },
              required: ["value"],
              maxProperties: 3,
            },
          },
          {
            name: "media_workflow_run",
            description: "Submit one named media workflow.",
            inputSchema: {
              type: "object",
              additionalProperties: false,
              properties: {
                workflow_id: { type: "string", maxLength: 128 },
                version: { type: "string", maxLength: 64 },
                parameters: { type: "object", maxProperties: 32 },
                idempotency_key: { type: "string", maxLength: 128 },
              },
              required: [
                "workflow_id",
                "version",
                "parameters",
                "idempotency_key",
              ],
              maxProperties: 4,
            },
            _meta: { "anvil/requiredScope": "media:submit" },
          },
        ],
        ttlMs: 30_000,
        cacheScope: "private",
      }, meta);
    } else if (body.method === "tools/call") {
      assert.equal(request.headers["mcp-name"], body.params.name);
      toolCalls.push(body.params);
      if (body.params.arguments.value === "force-error") {
        payload = {
          jsonrpc: "2.0",
          id: body.id,
          error: {
            code: -32603,
            message: `upstream rejected bearer ${TOKEN}`,
          },
        };
      } else if (body.params.arguments.value === "hostile-error") {
        payload = {
          jsonrpc: "2.0",
          id: body.id,
          error: {
            code: -32603,
            message: `upstream\nfailed \u001b[31m bearer ${TOKEN} ${"z".repeat(5000)}`,
          },
        };
      } else if (body.params.arguments.value === "large-image") {
        payload = controllerResult(body.id, {
          content: [
            {
              type: "image",
              data: "A".repeat(MAX_NATIVE_IMAGE_BASE64_BYTES),
              mimeType: "image/png",
            },
          ],
          structuredContent: {
            byteLength: (MAX_NATIVE_IMAGE_BASE64_BYTES / 4) * 3,
          },
          isError: false,
        }, meta);
      } else if (body.params.name === "media_workflow_run") {
        payload = controllerResult(body.id, {
          content: [
            {
              type: "text",
              text: JSON.stringify({
                job: { id: "job_opaque_identifier", state: "queued" },
              }),
            },
          ],
          structuredContent: {
            job: { id: "job_opaque_identifier", state: "queued" },
            created: true,
          },
          isError: false,
        }, meta);
      } else {
        payload = controllerResult(body.id, {
          content: [
            {
              type: "text",
              text: body.params.arguments.value,
            },
          ],
          structuredContent: {
            value: body.params.arguments.value,
          },
          isError: false,
        }, meta);
      }
    } else {
      payload = {
        jsonrpc: "2.0",
        id: body.id,
        error: { code: -32601, message: "method not found" },
      };
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify(payload));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert.equal(typeof address, "object");
  return {
    url: `http://127.0.0.1:${address.port}/mcp`,
    requests,
    toolCalls,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

function bridgeTransport(Transport, controllerUrl, extraArgs = []) {
  return new Transport({
    command: process.execPath,
    args: [
      BRIDGE,
      "--controller-url",
      controllerUrl,
      "--auth-env",
      "ANVIL_CONTROLLER_TOKEN",
      "--server-version",
      VERSION,
      ...extraArgs,
    ],
    env: {
      ...process.env,
      ANVIL_CONTROLLER_TOKEN: TOKEN,
      ANVIL_MCP_EXECUTION_CONTEXT: JSON.stringify(EXECUTION_CONTEXT),
    },
  });
}

test("legacy SDK 1.29 and modern SDK 2.3 use the same bridge", async () => {
  const controller = await startController();
  try {
    const legacy = new LegacyClient({
      name: "openclaw-compatible-test",
      version: "1.0.0",
    });
    await legacy.connect(
      bridgeTransport(LegacyStdioClientTransport, controller.url),
    );
    assert.equal(legacy.getServerVersion().name, "anvil-serving");
    assert.deepEqual(
      (await legacy.listTools()).tools.map((tool) => tool.name),
      ["echo", "media_workflow_run"],
    );
    const legacyResult = await legacy.callTool({
      name: "echo",
      arguments: { value: "legacy" },
    });
    assert.equal(legacyResult.isError, false);
    assert.equal(legacyResult.structuredContent.value, "legacy");
    const legacyMedia = await legacy.callTool({
      name: "media_workflow_run",
      arguments: {
        workflow_id: "image.test",
        version: "v1",
        parameters: { prompt: "mountain" },
        idempotency_key: "legacy-media",
      },
    });
    assert.equal(legacyMedia.isError, false);
    assert.equal(legacyMedia.structuredContent.job.state, "queued");
    assert.equal(
      (await legacy.listTools()).tools.find(
        (tool) => tool.name === "media_workflow_run",
      )._meta["anvil/requiredScope"],
      "media:submit",
    );

    const callsBeforeInvalid = controller.toolCalls.length;
    const invalidResult = await legacy.callTool({
      name: "echo",
      arguments: { value: 42 },
    });
    assert.equal(invalidResult.isError, true);
    assert.equal(controller.toolCalls.length, callsBeforeInvalid);

    const redactedResult = await legacy.callTool({
      name: "echo",
      arguments: { value: "force-error" },
    });
    assert.equal(redactedResult.isError, true);
    assert.match(JSON.stringify(redactedResult), /<redacted>/);
    assert.doesNotMatch(JSON.stringify(redactedResult), new RegExp(TOKEN));
    await legacy.close();

    const modern = new ModernClient(
      {
        name: "modern-test",
        version: "1.0.0",
      },
      {
        supportedProtocolVersions: ["2026-07-28"],
        versionNegotiation: {
          mode: { pin: "2026-07-28" },
        },
      },
    );
    await modern.connect(
      bridgeTransport(ModernStdioClientTransport, controller.url),
    );
    assert.equal(modern.getProtocolEra(), "modern");
    assert.deepEqual(
      (await modern.listTools()).tools.map((tool) => tool.name),
      ["echo", "media_workflow_run"],
    );
    const modernResult = await modern.callTool({
      name: "echo",
      arguments: { value: "modern" },
    });
    assert.equal(modernResult.isError, false);
    assert.equal(modernResult.structuredContent.value, "modern");
    const modernMedia = await modern.callTool({
      name: "media_workflow_run",
      arguments: {
        workflow_id: "video.test",
        version: "v1",
        parameters: { prompt: "ocean" },
        idempotency_key: "modern-media",
      },
    });
    assert.equal(modernMedia.isError, false);
    assert.equal(modernMedia.structuredContent.job.id, "job_opaque_identifier");
    const modernImage = await modern.callTool({
      name: "echo",
      arguments: { value: "large-image" },
    });
    assert.equal(modernImage.isError, false);
    assert.equal(modernImage.content[0].type, "image");
    assert.equal(
      modernImage.content[0].data.length,
      MAX_NATIVE_IMAGE_BASE64_BYTES,
    );
    assert.equal(
      modernImage.structuredContent.byteLength,
      6 * 1024 * 1024,
    );
    await modern.close();

    assert.deepEqual(
      controller.toolCalls.map((call) => call.name),
      [
        "echo",
        "media_workflow_run",
        "echo",
        "echo",
        "media_workflow_run",
        "echo",
      ],
    );
    assert.ok(
      controller.requests.every(
        (entry) => entry.body.params._meta[PROTOCOL_KEY] === "2026-07-28",
      ),
    );
  } finally {
    await controller.close();
  }
});

test("confirmed calls carry distinct request-local operation keys", async () => {
  const controller = await startController();
  const client = new LegacyClient({ name: "mutation-key-test", version: "1" });
  try {
    await client.connect(bridgeTransport(LegacyStdioClientTransport, controller.url));
    await Promise.all([
      { value: "one", confirm: true },
      { value: "two", confirm: true, dry_run: false },
      { value: "preview", confirm: true, dry_run: true },
      { value: "read" },
    ].map((args) => client.callTool({ name: "echo", arguments: args })));
    const calls = controller.requests.filter((entry) => entry.body.method === "tools/call");
    const keys = [];
    for (const call of calls) {
      const args = call.body.params.arguments;
      const key = call.headers["x-anvil-idempotency-key"];
      if (args.confirm === true && args.dry_run !== true) {
        assert.match(key ?? "", /^[0-9a-f-]{36}$/);
        assert.deepEqual(call.body.params.context, EXECUTION_CONTEXT);
        keys.push(key);
      } else {
        assert.equal(key, undefined);
        assert.equal(call.body.params.context, undefined);
      }
    }
    assert.equal(keys.length, 2);
    assert.equal(new Set(keys).size, 2);
  } finally {
    await client.close();
    await controller.close();
  }
});

test("malformed configured operation context fails before connecting", async () => {
  for (const context of ["{", "[]", JSON.stringify({ ...EXECUTION_CONTEXT, extra: "x" }), JSON.stringify({ ...EXECUTION_CONTEXT, execution_host: "bad/host" }), JSON.stringify({ ...EXECUTION_CONTEXT, execution_host: "host\n" })]) {
    const child = spawn(process.execPath, [BRIDGE, "--controller-url", "http://127.0.0.1:8765/mcp", "--auth-env", "ANVIL_CONTROLLER_TOKEN", "--server-version", VERSION], {
      env: { PATH: process.env.PATH, ANVIL_CONTROLLER_TOKEN: TOKEN, ANVIL_MCP_EXECUTION_CONTEXT: context },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stderr = "";
    child.stderr.setEncoding("utf8");
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    const [code] = await once(child, "exit");
    assert.equal(code, 2);
    assert.match(stderr, /ANVIL_MCP_EXECUTION_CONTEXT must contain/);
    assert.doesNotMatch(stderr, new RegExp(TOKEN));
  }
});

test("the bridge fails closed when its token environment is absent", async () => {
  const child = spawn(
    process.execPath,
    [
      BRIDGE,
      "--controller-url",
      "http://127.0.0.1:8765/mcp",
      "--auth-env",
      "ANVIL_CONTROLLER_TOKEN",
      "--server-version",
      VERSION,
    ],
    {
      env: {
        PATH: process.env.PATH,
      },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  let stderr = "";
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  const [code] = await once(child, "exit");
  assert.equal(code, 2);
  assert.match(stderr, /auth env var is unset or empty/);
  assert.doesNotMatch(stderr, new RegExp(TOKEN));
});

async function importBridge() {
  return import(pathToFileURL(BRIDGE).href);
}

test("server version parsing accepts only strict semver 2.0.0", async () => {
  const { parseServerVersion } = await importBridge();
  for (const value of ["0.17.0", "3.3.0", "3.3.0-rc.1", "1.2.3+build.5", "3.3.0-rc.1+build.5", "10.20.30"]) {
    assert.ok(parseServerVersion(value), value);
  }
  for (const value of ["3.3", "v3.3.0", "03.3.0", "3.3.0 ", "", "3.3.0-rc..1", "3.3.0+", "x.y.z", null, undefined, 3.3, {}, ["3.3.0"]]) {
    assert.equal(parseServerVersion(value), null, JSON.stringify(value ?? null));
  }
});

test("strict identity policy requires the exact installed version", async () => {
  const { checkServerIdentity } = await importBridge();
  const match = checkServerIdentity("anvil-serving", "3.3.0", "3.3.0", "strict");
  assert.equal(match.ok, true);
  assert.equal(match.kind, "match");
  const drifted = checkServerIdentity("anvil-serving", "3.2.1", "3.3.0", "strict");
  assert.equal(drifted.ok, false);
  assert.equal(drifted.kind, "reject");
  assert.match(drifted.detail, /endpoint version does not match the exact installed-version pin/);
  assert.match(drifted.detail, /client anvil-serving 3\.3\.0; endpoint anvil-serving 3\.2\.1; protocol: 2026-07-28; policy: strict/);
  const missing = checkServerIdentity("anvil-serving", undefined, "3.3.0", "strict");
  assert.equal(missing.ok, false);
  assert.match(missing.detail, /endpoint anvil-serving not advertised/);
  // undefined remoteVersion must not match an empty clientVersion.
  const emptyClient = checkServerIdentity("anvil-serving", undefined, "", "strict");
  assert.equal(emptyClient.ok, false);
  const emptyRemote = checkServerIdentity("anvil-serving", "", "3.3.0", "strict");
  assert.equal(emptyRemote.ok, false);
  assert.match(emptyRemote.detail, /endpoint anvil-serving empty/);
  const foreign = checkServerIdentity("evil-proxy", "3.3.0", "3.3.0", "strict");
  assert.equal(foreign.ok, false);
  assert.match(foreign.detail, /endpoint identified as "evil-proxy"/);
  assert.match(foreign.detail, /endpoint evil-proxy 3\.3\.0/);
  assert.doesNotMatch(foreign.detail, /endpoint anvil-serving/);
  const absent = checkServerIdentity(undefined, undefined, "3.3.0", "strict");
  assert.equal(absent.ok, false);
  assert.match(absent.detail, /did not advertise serverInfo/);
  assert.match(absent.detail, /endpoint not advertised/);
  assert.doesNotMatch(absent.detail, /endpoint anvil-serving/);
});

test("same-major policy accepts minor drift in both directions", async () => {
  const { checkServerIdentity } = await importBridge();
  const backward = checkServerIdentity("anvil-serving", "3.2.1", "3.3.0", "same-major");
  assert.equal(backward.ok, true);
  assert.equal(backward.kind, "drift");
  assert.match(backward.detail, /^notice:/);
  assert.match(backward.detail, /protocol: 2026-07-28; policy: same-major/);
  const forward = checkServerIdentity("anvil-serving", "3.4.0", "3.3.0", "same-major");
  assert.equal(forward.ok, true);
  const prerelease = checkServerIdentity("anvil-serving", "3.3.0-rc.1", "3.3.0", "same-major");
  assert.equal(prerelease.ok, true);
  const majorMismatch = checkServerIdentity("anvil-serving", "4.0.0", "3.3.0", "same-major");
  assert.equal(majorMismatch.ok, false);
  assert.match(majorMismatch.detail, /policy: same-major/);
  // 0.x is pre-stability: major.minor must match as well.
  const zeroMinor = checkServerIdentity("anvil-serving", "0.18.0", "0.17.0", "same-major");
  assert.equal(zeroMinor.ok, false);
  const zeroPatch = checkServerIdentity("anvil-serving", "0.17.3", "0.17.0", "same-major");
  assert.equal(zeroPatch.ok, true);
  const uninterpretable = checkServerIdentity("anvil-serving", "latest", "3.3.0", "same-major");
  assert.equal(uninterpretable.ok, false);
  assert.match(uninterpretable.detail, /not interpretable under policy same-major/);
  assert.match(uninterpretable.detail, /--server-version-policy strict or any/);
  const uninterpretableClient = checkServerIdentity("anvil-serving", "3.3.0", "v3.3.0", "same-major");
  assert.equal(uninterpretableClient.ok, false);
  // Identical versions still validate the grammar under same-major; strict
  // keeps exact-string behavior.
  const identicalMalformed = checkServerIdentity("anvil-serving", "latest", "latest", "same-major");
  assert.equal(identicalMalformed.ok, false);
  assert.match(identicalMalformed.detail, /not interpretable/);
  const identicalValid = checkServerIdentity("anvil-serving", "3.3.0", "3.3.0", "same-major");
  assert.equal(identicalValid.ok, true);
  assert.equal(identicalValid.kind, "match");
  const identicalOpaqueUnderStrict = checkServerIdentity("anvil-serving", "latest", "latest", "strict");
  assert.equal(identicalOpaqueUnderStrict.ok, true);
  // Huge components compare exactly (string equality), not through Number().
  const bigA = "9007199254740992.0.0";
  const bigB = "9007199254740993.0.0";
  assert.equal(checkServerIdentity("anvil-serving", bigB, bigA, "same-major").ok, false);
  assert.equal(checkServerIdentity("anvil-serving", bigA, bigA, "same-major").ok, true);
  // Every identity failure names client version, endpoint identity/version, protocol, policy.
  const foreignAny = checkServerIdentity("evil-proxy", "9.9.9", "1.0.0", "any", "", "2026-07-28");
  assert.match(foreignAny.detail, /endpoint identified as "evil-proxy"/);
  assert.match(foreignAny.detail, /client anvil-serving 1\.0\.0/);
  assert.match(foreignAny.detail, /endpoint evil-proxy 9\.9\.9/);
  assert.doesNotMatch(foreignAny.detail, /endpoint anvil-serving/);
  assert.match(foreignAny.detail, /protocol: 2026-07-28/);
  assert.match(foreignAny.detail, /policy: any/);
});

test("any policy gates on the endpoint name only", async () => {
  const { checkServerIdentity } = await importBridge();
  const drifted = checkServerIdentity("anvil-serving", "9.9.9", "1.0.0", "any");
  assert.equal(drifted.ok, true);
  assert.equal(drifted.kind, "drift");
  const noVersion = checkServerIdentity("anvil-serving", undefined, "1.0.0", "any");
  assert.equal(noVersion.ok, true);
  const foreign = checkServerIdentity("evil-proxy", "9.9.9", "1.0.0", "any");
  assert.equal(foreign.ok, false);
  const absent = checkServerIdentity(undefined, undefined, "1.0.0", "any");
  assert.equal(absent.ok, false);
});

test("identity diagnostics are bounded, redacted, and control-safe", async () => {
  const { checkServerIdentity, safeDiagnosticText } = await importBridge();
  assert.equal(safeDiagnosticText(undefined, ""), "not advertised");
  assert.equal(safeDiagnosticText("", ""), "empty");
  const adversarial = `evil\n\u001b[31m token=${TOKEN} ${"x".repeat(200)}`;
  const decision = checkServerIdentity("anvil-serving", adversarial, "1.0.0", "any", TOKEN);
  assert.equal(decision.ok, true);
  assert.doesNotMatch(decision.detail, new RegExp(TOKEN));
  assert.match(decision.detail, /<redacted>/);
  // No raw control characters survive: newline/ESC become literal \uXXXX text.
  assert.doesNotMatch(decision.detail, /[\u0000-\u001f\u007f-\u009f]/);
  assert.match(decision.detail, /\\u000a/);
  assert.match(decision.detail, /\\u001b/);
  // Individual fields stay strictly within maxLen.
  const bounded = safeDiagnosticText("x".repeat(500), "", 64);
  assert.equal(bounded.length, 64);
  assert.match(bounded, /\u2026$/);
  // The tool-error sink uses the same redaction + control escaping.
  const { safeErrorText } = await importBridge();
  const hostile = new Error(`upstream\nfailed \u001b[31m bearer ${TOKEN} ${"y".repeat(5000)}`);
  const errorText = safeErrorText(hostile, TOKEN);
  assert.doesNotMatch(errorText, new RegExp(TOKEN));
  assert.match(errorText, /<redacted>/);
  assert.doesNotMatch(errorText, /[\u0000-\u001f\u007f-\u009f]/);
  assert.match(errorText, /\\u000a/);
  assert.ok(errorText.length <= 4096);
});

test("hostile controller errors are sanitized in tool results", async () => {
  const controller = await startController();
  const client = new LegacyClient({ name: "hostile-error-test", version: "1.0.0" });
  try {
    await client.connect(
      bridgeTransport(LegacyStdioClientTransport, controller.url),
    );
    const result = await client.callTool({
      name: "echo",
      arguments: { value: "hostile-error" },
    });
    assert.equal(result.isError, true);
    const errText = result.content[0].text;
    assert.doesNotMatch(errText, new RegExp(TOKEN));
    assert.match(errText, /<redacted>/);
    assert.ok(
      !/[\u0000-\u001f\u007f-\u009f]/.test(errText),
      "raw control characters must not survive",
    );
    assert.match(errText, /\\u000a/);
    assert.match(errText, /\\u001b/);
    assert.ok(errText.length <= 4096);
  } finally {
    await client.close();
    await controller.close();
  }
});

test("the bridge enforces the configured identity policy at startup", async () => {
    const strict = await startController({ serverVersion: "9.9.9" });
    const drifted = await startController({ serverVersion: "3.2.1" });
    const newerServer = await startController({ serverVersion: "3.3.0" });
    const foreign = await startController({ serverName: "evil-proxy" });
    const anonymous = await startController({ serverName: null });
    const noProtocol = await startController({ rejectDiscover: true });
    try {
      const spawnAndCollect = async (controllerUrl, extraArgs, feedInitialize = true, clientVersion = "3.3.0") => {
        const child = spawn(
          process.execPath,
          [
            BRIDGE,
            "--controller-url",
            controllerUrl,
            "--auth-env",
            "ANVIL_CONTROLLER_TOKEN",
            "--server-version",
            clientVersion,
            ...extraArgs,
          ],
        {
          env: { PATH: process.env.PATH, ANVIL_CONTROLLER_TOKEN: TOKEN },
          stdio: ["pipe", "pipe", "pipe"],
        },
      );
      let stderr = "";
      child.stderr.setEncoding("utf8");
      child.stderr.on("data", (chunk) => {
        stderr += chunk;
      });
      let stdout = "";
      child.stdout.setEncoding("utf8");
      child.stdout.on("data", (chunk) => {
        stdout += chunk;
      });
      child.stdin.resume();
      if (feedInitialize) {
        // The downstream factory runs when the stdio session starts; one
        // initialize request is enough to trigger connect + identity check.
        child.stdin.write(
          `${JSON.stringify({
            jsonrpc: "2.0",
            id: 1,
            method: "initialize",
            params: {
              protocolVersion: "2025-11-25",
              capabilities: {},
              clientInfo: { name: "policy-probe", version: "1" },
            },
          })}\n`,
        );
      }
      return {
        child,
        stderr: () => stderr,
        stdout: () => stdout,
      };
    };
    const untilSignal = async (run, pattern, timeoutMs = 8000) => {
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        if (run.child.exitCode !== null) {
          return { exited: true, stderr: run.stderr(), stdout: run.stdout(), timedOut: false };
        }
        if (pattern.test(run.stderr()) || pattern.test(run.stdout())) {
          return { exited: false, stderr: run.stderr(), stdout: run.stdout(), timedOut: false };
        }
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      return { exited: false, stderr: run.stderr(), stdout: run.stdout(), timedOut: true };
    };

    // strict policy: exact mismatch fails the session with both identities.
    const strictRun = await spawnAndCollect(strict.url, ["--server-version-policy", "strict"]);
    const strictOutcome = await untilSignal(strictRun, /controller identity mismatch/);
    strictRun.child.kill();
    assert.equal(strictOutcome.timedOut, false);
    assert.match(strictOutcome.stderr, /client anvil-serving 3\.3\.0; endpoint anvil-serving 9\.9\.9/);
    assert.match(strictOutcome.stderr, /protocol: 2026-07-28; policy: strict/);
    assert.doesNotMatch(strictOutcome.stderr, new RegExp(TOKEN));

    // default same-major: major drift fails the session.
    const majorRun = await spawnAndCollect(strict.url, []);
    const majorOutcome = await untilSignal(majorRun, /controller identity mismatch/);
    majorRun.child.kill();
    assert.equal(majorOutcome.timedOut, false);
    assert.match(majorOutcome.stderr, /protocol: 2026-07-28; policy: same-major/);

    // default same-major: minor drift is accepted with a bounded notice (client ahead).
    const driftRun = await spawnAndCollect(drifted.url, []);
    const driftOutcome = await untilSignal(driftRun, /^notice:/m);
    assert.equal(driftOutcome.timedOut, false);
    assert.match(driftOutcome.stderr, /endpoint anvil-serving 3\.2\.1 differs from client anvil-serving 3\.3\.0/);
    assert.match(driftOutcome.stderr, /protocol: 2026-07-28; policy: same-major/);
    driftRun.child.kill();

    // default same-major: older 3.x client against rebuilt 3.3.0 server (#865 incident).
    const olderClientRun = await spawnAndCollect(newerServer.url, [], true, "3.1.0");
    const olderClientOutcome = await untilSignal(olderClientRun, /^notice:/m);
    assert.equal(olderClientOutcome.timedOut, false);
    assert.match(olderClientOutcome.stderr, /endpoint anvil-serving 3\.3\.0 differs from client anvil-serving 3\.1\.0/);
    assert.match(olderClientOutcome.stderr, /protocol: 2026-07-28; policy: same-major/);
    olderClientRun.child.kill();

    // any policy: arbitrary versions accepted with a notice.
    const anyRun = await spawnAndCollect(strict.url, ["--server-version-policy", "any"]);
    const anyOutcome = await untilSignal(anyRun, /^notice:/m);
    assert.equal(anyOutcome.timedOut, false);
    assert.match(anyOutcome.stderr, /protocol: 2026-07-28; policy: any/);
    anyRun.child.kill();

    // a foreign endpoint name is rejected under every policy.
    const foreignRun = await spawnAndCollect(foreign.url, ["--server-version-policy", "any"]);
    const foreignOutcome = await untilSignal(foreignRun, /controller identity mismatch/);
    foreignRun.child.kill();
    assert.equal(foreignOutcome.timedOut, false);
    assert.match(foreignOutcome.stderr, /endpoint identified as "evil-proxy"/);
    assert.match(foreignOutcome.stderr, /endpoint evil-proxy 0\.17\.0/);

    // a genuinely missing serverInfo is rejected under every policy.
    const anonymousRun = await spawnAndCollect(anonymous.url, ["--server-version-policy", "any"]);
    const anonymousOutcome = await untilSignal(anonymousRun, /controller identity mismatch/);
    anonymousRun.child.kill();
    assert.equal(anonymousOutcome.timedOut, false);
    assert.match(anonymousOutcome.stderr, /endpoint did not advertise serverInfo/);
    assert.match(anonymousOutcome.stderr, /endpoint not advertised/);

    // an unsupported protocol fails closed before any identity policy applies.
    for (const policy of ["strict", "same-major", "any"]) {
      const protocolRun = await spawnAndCollect(noProtocol.url, ["--server-version-policy", policy]);
      const protocolOutcome = await untilSignal(protocolRun, /Internal server error/);
      protocolRun.child.kill();
      assert.equal(protocolOutcome.timedOut, false, policy);
      assert.match(protocolOutcome.stdout, /"error"/, policy);
      assert.doesNotMatch(protocolOutcome.stderr, /^notice:/m, policy);
      assert.doesNotMatch(protocolOutcome.stderr, /controller identity mismatch/, policy);
    }
    assert.equal(noProtocol.toolCalls.length, 0);

    // an unknown policy is rejected before connecting (parse-time, exit 2).
    const badPolicy = await spawnAndCollect(strict.url, ["--server-version-policy", "loose"], false);
    const [badPolicyCode] = await once(badPolicy.child, "exit");
    assert.equal(badPolicyCode, 2);
    assert.match(badPolicy.stderr(), /--server-version-policy must be one of/);
    assert.equal(badPolicy.stderr().includes(TOKEN), false);
  } finally {
    await strict.close();
    await drifted.close();
    await newerServer.close();
    await foreign.close();
    await anonymous.close();
    await noProtocol.close();
  }
});

test("same-major policy bridges a drifted controller end to end", async () => {
  // 0.x pins major.minor: 0.17.0 client vs 0.17.3 endpoint is drift-accepted.
  const controller = await startController({ serverVersion: "0.17.3" });
  const client = new LegacyClient({ name: "drift-interop-test", version: "1.0.0" });
  try {
    await client.connect(
      bridgeTransport(LegacyStdioClientTransport, controller.url, [
        "--server-version-policy",
        "same-major",
      ]),
    );
    assert.equal(client.getServerVersion().name, "anvil-serving");
    assert.deepEqual(
      (await client.listTools()).tools.map((tool) => tool.name),
      ["echo", "media_workflow_run"],
    );
    const result = await client.callTool({ name: "echo", arguments: { value: "drift" } });
    assert.equal(result.isError, false);
    assert.equal(result.structuredContent.value, "drift");
    // Confirmation, dry-run, and idempotency semantics survive the drift.
    const confirmed = await client.callTool({
      name: "echo",
      arguments: { value: "confirmed", confirm: true },
    });
    assert.equal(confirmed.isError, false);
    const preview = await client.callTool({
      name: "echo",
      arguments: { value: "preview", confirm: true, dry_run: true },
    });
    assert.equal(preview.isError, false);
    const callEntries = controller.requests.filter(
      (entry) => entry.body.method === "tools/call",
    );
    assert.equal(callEntries.length, 3);
    const plain = callEntries[0];
    const confirm = callEntries[1];
    const dryRun = callEntries[2];
    assert.equal(plain.headers["x-anvil-idempotency-key"], undefined);
    assert.equal(plain.body.params.context, undefined);
    assert.match(
      confirm.headers["x-anvil-idempotency-key"] ?? "",
      /^[0-9a-f-]{36}$/,
    );
    assert.deepEqual(confirm.body.params.context, EXECUTION_CONTEXT);
    assert.equal(dryRun.headers["x-anvil-idempotency-key"], undefined);
    assert.equal(dryRun.body.params.context, undefined);
  } finally {
    await client.close();
    await controller.close();
  }
});

test("the modern client era also bridges a drifted controller", async () => {
  const controller = await startController({ serverVersion: "3.2.1" });
  const modern = new ModernClient(
    { name: "drift-modern-test", version: "1.0.0" },
    {
      supportedProtocolVersions: ["2026-07-28"],
      versionNegotiation: { mode: { pin: "2026-07-28" } },
    },
  );
  try {
    await modern.connect(
      bridgeTransport(ModernStdioClientTransport, controller.url, [
        "--server-version",
        "3.3.0",
        "--server-version-policy",
        "same-major",
      ]),
    );
    assert.equal(modern.getProtocolEra(), "modern");
    assert.deepEqual(
      (await modern.listTools()).tools.map((tool) => tool.name),
      ["echo", "media_workflow_run"],
    );
    const result = await modern.callTool({
      name: "echo",
      arguments: { value: "modern-drift" },
    });
    assert.equal(result.isError, false);
    assert.equal(result.structuredContent.value, "modern-drift");
  } finally {
    await modern.close();
    await controller.close();
  }
});

test("strict policy refuses a drifted controller for a live client", async () => {
  const controller = await startController({ serverVersion: "0.17.3" });
  const client = new LegacyClient({ name: "strict-refusal-test", version: "1.0.0" });
  try {
    await assert.rejects(
      client.connect(
        bridgeTransport(LegacyStdioClientTransport, controller.url, [
          "--server-version-policy",
          "strict",
        ]),
      ),
    );
    // The refusal reached the identity stage, not a transport artifact:
    // discovery happened and no tool was ever dispatched downstream.
    assert.ok(
      controller.requests.some((entry) => entry.body.method === "server/discover"),
    );
    assert.equal(controller.toolCalls.length, 0);
  } finally {
    await client.close();
    await controller.close();
  }
});

async function getUnusedPort() {
  const server = createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  const port = typeof address === "object" && address !== null ? address.port : 0;
  await new Promise((resolve) => server.close(resolve));
  return port;
}

async function startMemoryController(options = {}) {
  const port = options.port ?? 0;
  const serverVersion = options.serverVersion ?? VERSION;
  const meta = {
    [SERVER_INFO_KEY]: {
      name: "anvil-serving",
      version: serverVersion,
    },
  };
  let recallCalls = 0;
  let retainCalls = 0;
  const server = createServer(async (request, response) => {
    if (request.method === "GET") {
      response.writeHead(405, { Allow: "POST" });
      response.end();
      return;
    }
    if (options.rejectUnauthorized || request.headers.authorization !== `Bearer ${TOKEN}`) {
      response.writeHead(401, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ error: { type: "authentication_error", message: "invalid or missing API key" } }));
      return;
    }
    let raw = "";
    for await (const chunk of request) {
      raw += chunk;
    }
    const body = JSON.parse(raw);
    let payload;
    if (body.method === "server/discover") {
      payload = controllerResult(body.id, {
        supportedVersions: ["2026-07-28"],
        capabilities: { tools: {} },
        instructions: "Memory controller.",
        ttlMs: 30_000,
        cacheScope: "private",
      }, meta);
    } else if (body.method === "tools/list") {
      payload = controllerResult(body.id, {
        tools: [
          {
            name: "memory_recall",
            description: "Recall memories.",
            inputSchema: {
              type: "object",
              properties: { query: { type: "string" } },
              required: ["query"],
            },
          },
          {
            name: "memory_retain",
            description: "Retain memory.",
            inputSchema: {
              type: "object",
              properties: { content: { type: "string" } },
              required: ["content"],
            },
          },
        ],
        ttlMs: 30_000,
        cacheScope: "private",
      }, meta);
    } else if (body.method === "tools/call") {
      if (body.params.name === "memory_recall") {
        recallCalls += 1;
        if (options.failFirstRecall && recallCalls === 1) {
          request.socket.destroy();
          return;
        }
        payload = controllerResult(body.id, {
          content: [{ type: "text", text: `recall-ok:${body.params.arguments.query}` }],
          isError: false,
        }, meta);
      } else if (body.params.name === "memory_retain") {
        retainCalls += 1;
        if (options.failFirstRetain && retainCalls === 1) {
          request.socket.destroy();
          return;
        }
        payload = controllerResult(body.id, {
          content: [{ type: "text", text: `retain-ok:${body.params.arguments.content}` }],
          isError: false,
        }, meta);
      } else {
        payload = { jsonrpc: "2.0", id: body.id, error: { code: -32601, message: "unknown tool" } };
      }
    } else {
      payload = { jsonrpc: "2.0", id: body.id, error: { code: -32601, message: "method not found" } };
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify(payload));
  });
  server.listen(port, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  const actualPort = typeof address === "object" && address !== null ? address.port : 0;
  return {
    port: actualPort,
    url: `http://127.0.0.1:${actualPort}/v1/memory/mcp`,
    get recallCalls() { return recallCalls; },
    get retainCalls() { return retainCalls; },
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

function bridgeTransportWithEnv(Transport, controllerUrl, extraArgs = [], extraEnv = {}) {
  return new Transport({
    command: process.execPath,
    args: [
      BRIDGE,
      "--controller-url",
      controllerUrl,
      "--auth-env",
      "ANVIL_CONTROLLER_TOKEN",
      "--server-version",
      VERSION,
      ...extraArgs,
    ],
    env: {
      ...process.env,
      ANVIL_CONTROLLER_TOKEN: TOKEN,
      ...extraEnv,
    },
  });
}

test("transient startup error classification keeps auth/identity/protocol fail-closed", async () => {
  const { isTransientConnectError } = await import(pathToFileURL(BRIDGE).href);
  assert.equal(isTransientConnectError(new Error("connect ECONNREFUSED 127.0.0.1:8000")), true);
  assert.equal(isTransientConnectError(new Error("fetch failed", { cause: Object.assign(new Error("refused"), { code: "ECONNREFUSED" }) })), true);
  assert.equal(isTransientConnectError(new Error("HTTP 503 Service Unavailable")), true);
  assert.equal(isTransientConnectError(Object.assign(new Error("bad gateway"), { status: 502 })), true);
  assert.equal(isTransientConnectError(new Error("Connection closed")), true);
  assert.equal(isTransientConnectError(new Error("Not connected")), true);
  // Generic timeout/abort/fetch-failed without transport code are startup-only
  assert.equal(isTransientConnectError(new Error("Request timed out")), false);
  assert.equal(isTransientConnectError(new Error("Request timed out"), { allowGenericTimeout: true }), true);
  assert.equal(isTransientConnectError(new Error("This operation was aborted")), false);
  // TLS certificate errors must fail closed even on startup fetch failed
  assert.equal(
    isTransientConnectError(
      new Error("fetch failed", { cause: Object.assign(new Error("unable to verify the first certificate"), { code: "UNABLE_TO_VERIFY_LEAF_SIGNATURE" }) }),
      { allowGenericTimeout: true },
    ),
    false,
  );
  assert.equal(isTransientConnectError(new Error("controller identity mismatch: wrong version")), false);
  assert.equal(isTransientConnectError(new Error("HTTP 401 Unauthorized")), false);
  assert.equal(isTransientConnectError(Object.assign(new Error("denied"), { status: 403 })), false);
  assert.equal(isTransientConnectError(new Error("unsupported MCP protocol version (-32022)")), false);
  assert.equal(isTransientConnectError(new Error("controller advertised no MCP tools")), false);
});

test("bridge retries a transient startup outage until the controller listens", async () => {
  const port = await getUnusedPort();
  const controllerUrl = `http://127.0.0.1:${port}/v1/memory/mcp`;
  let controller = null;
  const starter = setTimeout(async () => {
    controller = await startMemoryController({ port });
  }, 500);
  const client = new LegacyClient({ name: "startup-retry-test", version: "1.0.0" });
  try {
    await client.connect(
      bridgeTransportWithEnv(LegacyStdioClientTransport, controllerUrl, [], {
        ANVIL_MCP_STARTUP_RETRY_MS: "5000",
        ANVIL_MCP_TOOL_CACHE_DIR: "",
      }),
    );
    const res = await client.callTool({ name: "memory_recall", arguments: { query: "boot-recovery" } });
    assert.equal(res.isError, false);
    assert.equal(res.content[0].text, "recall-ok:boot-recovery");
  } finally {
    clearTimeout(starter);
    await client.close();
    if (controller) await controller.close();
  }
});

test("extended outage serves 0600 cached catalog and reconnects live on tool call", async () => {
  const cacheDir = await mkdtemp(join(tmpdir(), "anvil-mcp-cache-"));
  const port = await getUnusedPort();
  let controller = await startMemoryController({ port });
  const controllerUrl = controller.url;
  const client1 = new LegacyClient({ name: "cache-populate-test", version: "1.0.0" });
  try {
    // Run 1: populate verified tool cache
    await client1.connect(
      bridgeTransportWithEnv(LegacyStdioClientTransport, controllerUrl, [], {
        ANVIL_MCP_STARTUP_RETRY_MS: "0",
        ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
      }),
    );
    const entries = await readdir(cacheDir);
    assert.equal(entries.length, 1);
    const cacheFile = join(cacheDir, entries[0]);
    const fileMode = (await stat(cacheFile)).mode & 0o777;
    assert.equal(fileMode, 0o600);
    const rawCache = await readFile(cacheFile, "utf8");
    assert.ok(!rawCache.includes(TOKEN), "cache file must never contain bearer token");
    await client1.close();
    await controller.close();
    controller = null;

    // Run 2: controller completely offline during initialize + tools/list
    const client2 = new LegacyClient({ name: "cache-offline-test", version: "1.0.0" });
    try {
      await client2.connect(
        bridgeTransportWithEnv(LegacyStdioClientTransport, controllerUrl, [], {
          ANVIL_MCP_STARTUP_RETRY_MS: "0",
          ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
        }),
      );
      const listed = await client2.listTools();
      assert.deepEqual(listed.tools.map((t) => t.name).sort(), ["memory_recall", "memory_retain"]);

      // While still offline, callTool returns isError: true without crashing the bridge
      const offlineCall = await client2.callTool({ name: "memory_recall", arguments: { query: "offline" } });
      assert.equal(offlineCall.isError, true);

      // Controller returns: next callTool connects live and succeeds
      controller = await startMemoryController({ port });
      const liveCall = await client2.callTool({ name: "memory_retain", arguments: { content: "after-boot" } });
      assert.equal(liveCall.isError, false);
      assert.equal(liveCall.content[0].text, "retain-ok:after-boot");
      assert.equal(controller.retainCalls, 1);
    } finally {
      await client2.close();
    }
  } finally {
    if (controller) await controller.close();
    await rm(cacheDir, { recursive: true, force: true });
  }
});

test("non-transient startup 401 fails closed even with a valid cached catalog", async () => {
  const cacheDir = await mkdtemp(join(tmpdir(), "anvil-mcp-authfail-"));
  const port = await getUnusedPort();
  let controller = await startMemoryController({ port });
  const controllerUrl = controller.url;
  const client1 = new LegacyClient({ name: "cache-seed", version: "1.0.0" });
  try {
    await client1.connect(
      bridgeTransportWithEnv(LegacyStdioClientTransport, controllerUrl, [], {
        ANVIL_MCP_STARTUP_RETRY_MS: "0",
        ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
      }),
    );
    await client1.close();
    await controller.close();

    controller = await startMemoryController({ port, rejectUnauthorized: true });
    const client2 = new LegacyClient({ name: "auth-fail-test", version: "1.0.0" });
    try {
      await assert.rejects(
        client2.connect(
          bridgeTransportWithEnv(LegacyStdioClientTransport, controllerUrl, [], {
            ANVIL_MCP_STARTUP_RETRY_MS: "3000",
            ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
          }),
        ),
      );
    } finally {
      await client2.close();
    }
  } finally {
    if (controller) await controller.close();
    await rm(cacheDir, { recursive: true, force: true });
  }
});

test("cached startup enforces live strict identity before dispatching tool calls", async () => {
  const cacheDir = await mkdtemp(join(tmpdir(), "anvil-mcp-strict-defer-"));
  const port = await getUnusedPort();
  let controller = await startMemoryController({ port, serverVersion: VERSION });
  const controllerUrl = controller.url;
  const client1 = new LegacyClient({ name: "strict-seed", version: "1.0.0" });
  try {
    await client1.connect(
      bridgeTransportWithEnv(LegacyStdioClientTransport, controllerUrl, ["--server-version-policy", "strict"], {
        ANVIL_MCP_STARTUP_RETRY_MS: "0",
        ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
      }),
    );
    await client1.close();
    await controller.close();
    controller = null;

    const client2 = new LegacyClient({ name: "strict-defer-test", version: "1.0.0" });
    try {
      await client2.connect(
        bridgeTransportWithEnv(LegacyStdioClientTransport, controllerUrl, ["--server-version-policy", "strict"], {
          ANVIL_MCP_STARTUP_RETRY_MS: "0",
          ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
        }),
      );
      controller = await startMemoryController({ port, serverVersion: "9.9.9" });
      const res = await client2.callTool({ name: "memory_recall", arguments: { query: "blocked" } });
      assert.equal(res.isError, true);
      assert.match(res.content[0].text, /controller identity mismatch/i);
      assert.equal(controller.recallCalls, 0);
    } finally {
      await client2.close();
    }
  } finally {
    if (controller) await controller.close();
    await rm(cacheDir, { recursive: true, force: true });
  }
});

test("mid-session drop retries read-only recall once and never replays mutating retain", async () => {
  const controller = await startMemoryController({
    failFirstRecall: true,
    failFirstRetain: true,
  });
  const client = new LegacyClient({ name: "mid-session-test", version: "1.0.0" });
  try {
    await client.connect(
      bridgeTransportWithEnv(LegacyStdioClientTransport, controller.url, [], {
        ANVIL_MCP_STARTUP_RETRY_MS: "0",
        ANVIL_MCP_TOOL_CACHE_DIR: "",
      }),
    );
    // Read-only recall retries once and succeeds
    const recallRes = await client.callTool({ name: "memory_recall", arguments: { query: "drop-ok" } });
    assert.equal(recallRes.isError, false);
    assert.equal(recallRes.content[0].text, "recall-ok:drop-ok");
    assert.equal(controller.recallCalls, 2);

    // Mutating retain drops the session and returns isError: true WITHOUT auto-replay
    const retainFail = await client.callTool({ name: "memory_retain", arguments: { content: "once" } });
    assert.equal(retainFail.isError, true);
    assert.equal(controller.retainCalls, 1);

    // Next retain establishes a fresh connection and succeeds
    const retainOk = await client.callTool({ name: "memory_retain", arguments: { content: "second" } });
    assert.equal(retainOk.isError, false);
    assert.equal(retainOk.content[0].text, "retain-ok:second");
    assert.equal(controller.retainCalls, 2);
  } finally {
    await client.close();
    await controller.close();
  }
});

test("read 503 does not abort an unrelated in-flight retain on the shared session", async () => {
  let retainCalls = 0;
  let recallCalls = 0;
  let releaseRetain;
  const retainStarted = new Promise((resolve) => {
    releaseRetain = resolve;
  });
  let finishRetain;
  const retainGate = new Promise((resolve) => {
    finishRetain = resolve;
  });
  const meta = { [SERVER_INFO_KEY]: { name: "anvil-serving", version: VERSION } };
  const server = createServer(async (request, response) => {
    if (request.method === "GET") {
      response.writeHead(405, { Allow: "POST" });
      response.end();
      return;
    }
    let raw = "";
    for await (const chunk of request) raw += chunk;
    const body = JSON.parse(raw);
    if (body.method === "server/discover") {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify(controllerResult(body.id, {
        supportedVersions: ["2026-07-28"],
        capabilities: { tools: {} },
        ttlMs: 30_000,
        cacheScope: "private",
      }, meta)));
    } else if (body.method === "tools/list") {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify(controllerResult(body.id, {
        tools: [
          { name: "memory_recall", inputSchema: { type: "object", properties: { query: { type: "string" } }, required: ["query"] } },
          { name: "memory_retain", inputSchema: { type: "object", properties: { content: { type: "string" } }, required: ["content"] } },
        ],
        ttlMs: 30_000,
        cacheScope: "private",
      }, meta)));
    } else if (body.method === "tools/call" && body.params.name === "memory_retain") {
      retainCalls += 1;
      releaseRetain();
      await retainGate;
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify(controllerResult(body.id, {
        content: [{ type: "text", text: "retain-survived" }],
        isError: false,
      }, meta)));
    } else if (body.method === "tools/call" && body.params.name === "memory_recall") {
      recallCalls += 1;
      if (recallCalls === 1) {
        response.writeHead(503, { "Content-Type": "application/json" });
        response.end(JSON.stringify({ error: { message: "503 Service Unavailable" } }));
        return;
      }
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify(controllerResult(body.id, {
        content: [{ type: "text", text: "recall-recovered" }],
        isError: false,
      }, meta)));
    }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const addr = server.address();
  const url = `http://127.0.0.1:${addr.port}/v1/memory/mcp`;
  const client = new LegacyClient({ name: "concurrent-drop-test", version: "1.0.0" });
  try {
    await client.connect(
      bridgeTransportWithEnv(LegacyStdioClientTransport, url, [], {
        ANVIL_MCP_STARTUP_RETRY_MS: "0",
        ANVIL_MCP_TOOL_CACHE_DIR: "",
      }),
    );
    const retainPromise = client.callTool({ name: "memory_retain", arguments: { content: "keep-alive" } });
    await retainStarted;
    const recallRes = await client.callTool({ name: "memory_recall", arguments: { query: "trigger-503" } });
    assert.equal(recallRes.isError, false);
    assert.equal(recallRes.content[0].text, "recall-recovered");
    finishRetain();
    const retainRes = await retainPromise;
    assert.equal(retainRes.isError, false);
    assert.equal(retainRes.content[0].text, "retain-survived");
    assert.equal(retainCalls, 1);
  } finally {
    await client.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("cached startup refreshes registered tools when live controller adds a tool", async () => {
  const cacheDir = await mkdtemp(join(tmpdir(), "anvil-mcp-refresh-"));
  const port = await getUnusedPort();
  let extraTool = false;
  const meta = { [SERVER_INFO_KEY]: { name: "anvil-serving", version: VERSION } };
  const startCustom = async () => {
    const server = createServer(async (request, response) => {
      if (request.method === "GET") {
        response.writeHead(405, { Allow: "POST" });
        response.end();
        return;
      }
      let raw = "";
      for await (const chunk of request) raw += chunk;
      const body = JSON.parse(raw);
      if (body.method === "server/discover") {
        response.writeHead(200, { "Content-Type": "application/json" });
        response.end(JSON.stringify(controllerResult(body.id, {
          supportedVersions: ["2026-07-28"],
          capabilities: { tools: {} },
          ttlMs: 30_000,
          cacheScope: "private",
        }, meta)));
      } else if (body.method === "tools/list") {
        const tools = [
          { name: "memory_recall", inputSchema: { type: "object", properties: { query: { type: "string" } }, required: ["query"] } },
        ];
        if (extraTool) {
          tools.push({ name: "memory_banks", inputSchema: { type: "object", properties: {} } });
        }
        response.writeHead(200, { "Content-Type": "application/json" });
        response.end(JSON.stringify(controllerResult(body.id, {
          tools,
          ttlMs: 30_000,
          cacheScope: "private",
        }, meta)));
      } else if (body.method === "tools/call") {
        response.writeHead(200, { "Content-Type": "application/json" });
        response.end(JSON.stringify(controllerResult(body.id, {
          content: [{ type: "text", text: `ok:${body.params.name}` }],
          isError: false,
        }, meta)));
      }
    });
    server.listen(port, "127.0.0.1");
    await once(server, "listening");
    return () => new Promise((resolve) => server.close(resolve));
  };

  let closeServer = await startCustom();
  const url = `http://127.0.0.1:${port}/v1/memory/mcp`;
  const client1 = new LegacyClient({ name: "refresh-seed", version: "1.0.0" });
  try {
    await client1.connect(
      bridgeTransportWithEnv(LegacyStdioClientTransport, url, [], {
        ANVIL_MCP_STARTUP_RETRY_MS: "0",
        ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
      }),
    );
    await client1.close();
    await closeServer();
    closeServer = null;

    const client2 = new LegacyClient({ name: "refresh-live", version: "1.0.0" });
    try {
      await client2.connect(
        bridgeTransportWithEnv(LegacyStdioClientTransport, url, [], {
          ANVIL_MCP_STARTUP_RETRY_MS: "0",
          ANVIL_MCP_TOOL_CACHE_DIR: cacheDir,
        }),
      );
      assert.deepEqual((await client2.listTools()).tools.map((t) => t.name), ["memory_recall"]);

      extraTool = true;
      closeServer = await startCustom();
      const first = await client2.callTool({ name: "memory_recall", arguments: { query: "hi" } });
      assert.equal(first.isError, false);
      assert.deepEqual((await client2.listTools()).tools.map((t) => t.name).sort(), ["memory_banks", "memory_recall"]);
      const second = await client2.callTool({ name: "memory_banks", arguments: {} });
      assert.equal(second.isError, false);
      assert.equal(second.content[0].text, "ok:memory_banks");
    } finally {
      await client2.close();
    }
  } finally {
    if (closeServer) await closeServer();
    await rm(cacheDir, { recursive: true, force: true });
  }
});

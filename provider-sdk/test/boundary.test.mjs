import assert from "node:assert/strict";
import { createHmac, generateKeyPairSync } from "node:crypto";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { request } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { startSDKServer } from "../dist/server.js";

const json = (value, status = 200, headers = {}) => new Response(JSON.stringify(value), {
  status, headers: { "Content-Type": "application/json", ...headers },
});

async function companion(t, upstream) {
  const directory = mkdtempSync(join(tmpdir(), "sdk-boundary-"));
  const socket = join(directory, "sdk.sock");
  const server = await startSDKServer(socket, upstream);
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
    rmSync(directory, { recursive: true });
  });
  const call = payload => new Promise((resolve, reject) => {
    const req = request({ socketPath: socket, path: "/call", method: "POST" }, response => {
      let body = "";
      response.setEncoding("utf8");
      response.on("data", block => { body += block; });
      response.on("end", () => resolve({ status: response.statusCode, body: body ? JSON.parse(body) : null }));
      response.on("error", reject);
    });
    req.on("error", reject);
    req.end(JSON.stringify(payload));
  });
  return { directory, call };
}

test("Linear activity is sent to the assigned native session and projected without extra reads", async t => {
  const inputs = [];
  const { call } = await companion(t, async (_url, init) => {
    const input = JSON.parse(init.body).variables.input;
    inputs.push(input);
    return json({ data: { agentActivityCreate: {
      success: true, lastSyncId: 1, agentActivity: { id: "created-activity" },
    } } });
  });
  const result = await call({
    operation: "linear.create_activity", accessToken: "synthetic-token",
    input: { agentSessionId: "assigned-session", content: { type: "response", body: "Done" } },
  });
  assert.equal(result.status, 200);
  assert.deepEqual(result.body.result, { success: true, activityId: "created-activity" });
  assert.deepEqual(inputs, [{ agentSessionId: "assigned-session", content: { type: "response", body: "Done" } }]);
});

test("an expired delivery authorization prevents any provider write", async t => {
  const calls = [];
  const { call } = await companion(t, async (...args) => {
    calls.push(args);
    throw new Error("No provider request is authorized");
  });
  const result = await call({
    operation: "linear.create_activity", accessToken: "synthetic-token",
    notAfter: Date.now() / 1000 - 1,
    input: { agentSessionId: "assigned-session", content: { type: "response", body: "Done" } },
  });
  assert.equal(result.body.error.kind, "superseded");
  assert.equal(calls.length, 0);
});

test("transport failure is recoverable but an invalid internal operation faults the component", async t => {
  const { call } = await companion(t, async () => { throw new TypeError("synthetic network failure"); });
  const payload = {
    operation: "linear.create_activity", accessToken: "synthetic-token",
    input: { agentSessionId: "assigned-session", content: { type: "response", body: "Done" } },
  };
  assert.equal((await call(payload)).body.error.kind, "uncertain");
  assert.equal((await call(payload)).status, 200);
  assert.equal((await call({ operation: "invalid-internal-operation" })).status, 500);
  assert.equal((await call(payload)).status, 503);
});

test("GitHub jobs get separate credentials restricted to the configured repository and permissions", async t => {
  const inputs = [];
  const { directory, call } = await companion(t, async (_url, init) => {
    inputs.push(JSON.parse(init.body));
    return json({
      token: `synthetic-job-token-${inputs.length}`, expires_at: new Date(Date.now() + 3600000).toISOString(),
      permissions: { contents: "write", pull_requests: "write", actions: "read", checks: "read" },
      repositories: [{ id: 1, name: "target", full_name: "configured-owner/target" }],
    }, 201);
  });
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const keyPath = join(directory, "app-key.pem");
  writeFileSync(keyPath, privateKey.export({ type: "pkcs8", format: "pem" }), { mode: 0o600 });
  const config = { appId: "1", installationId: 2, keyPath, owner: "configured-owner", repo: "target", baseBranch: "main" };
  const first = await call({ operation: "github.agent_token", config });
  const second = await call({ operation: "github.agent_token", config });
  assert.equal(first.status, 200);
  assert.notEqual(first.body.result.token, second.body.result.token);
  for (const input of inputs) {
    assert.deepEqual(input.repositories, ["target"]);
    assert.deepEqual(input.permissions, { contents: "write", pull_requests: "write", actions: "read", checks: "read" });
  }
});

test("GitHub quota evidence reaches the coordinator protocol", async t => {
  const { directory, call } = await companion(t, async () => json({ message: "API rate limit exceeded" }, 429, {
    "retry-after": "120", "x-ratelimit-remaining": "0",
    "x-ratelimit-reset": String(Math.ceil(Date.now() / 1000 + 120)),
  }));
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const keyPath = join(directory, "app-key.pem");
  writeFileSync(keyPath, privateKey.export({ type: "pkcs8", format: "pem" }), { mode: 0o600 });
  const before = Date.now() / 1000;
  const result = await call({ operation: "github.read_token", config: {
    appId: "1", installationId: 2, keyPath, owner: "configured-owner", repo: "target", baseBranch: "main",
  } });
  assert.equal(result.body.error.kind, "rate_limited");
  assert.ok(result.body.error.retry_at >= before + 120);
});

test("GitHub authentication tolerates propagation delay for a new scoped token", async t => {
  let permissionCalls = 0;
  const grants = [];
  const { directory, call } = await companion(t, async (url, init) => {
    if (new URL(url).pathname.endsWith("/access_tokens")) {
      grants.push(JSON.parse(init.body));
      return json({
        token: "coordinator-token", expires_at: new Date(Date.now() + 3600000).toISOString(),
        permissions: grants.at(-1).permissions,
      }, 201);
    }
    permissionCalls++;
    return permissionCalls === 1
      ? json({ message: "Bad credentials" }, 401)
      : json({ permission: "write" });
  });
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const keyPath = join(directory, "app-key.pem");
  writeFileSync(keyPath, privateKey.export({ type: "pkcs8", format: "pem" }));
  const result = await call({ operation: "github.permission", username: "collaborator", config: {
    appId: "1", installationId: 2, keyPath, owner: "configured-owner", repo: "target", baseBranch: "main",
  } });
  assert.deepEqual(result.body, { result: { permission: "write" } });
  assert.ok(permissionCalls > 1);
  assert.ok(grants.length > 0);
  for (const grant of grants) {
    assert.deepEqual(grant, { repositories: ["target"], permissions: { contents: "read", pull_requests: "write" } });
  }
});

test("GitHub revocation uses only the supplied job token", async t => {
  const calls = [];
  const { directory, call } = await companion(t, async (url, init) => {
    calls.push([init.method, new URL(url).pathname, new Headers(init.headers).get("authorization")]);
    return new Response(null, { status: 204 });
  });
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const keyPath = join(directory, "app-key.pem");
  writeFileSync(keyPath, privateKey.export({ type: "pkcs8", format: "pem" }));
  const result = await call({ operation: "github.revoke", token: "job-token", config: {
    appId: "1", installationId: 2, keyPath, owner: "configured-owner", repo: "target", baseBranch: "main",
  } });
  assert.deepEqual(result.body, { result: null });
  assert.deepEqual(calls, [["DELETE", "/installation/token", "Bearer job-token"]]);
});


test("private PR operations have coordinator permissions while clone credentials stay read-only", async t => {
  const grants = new Map();
  const { directory, call } = await companion(t, async (url, init) => {
    const path = new URL(url).pathname;
    if (path.endsWith("/access_tokens")) {
      const input = JSON.parse(init.body);
      assert.deepEqual(input.repositories, ["target"]);
      const token = `credential-${grants.size}`;
      grants.set(token, input.permissions);
      return json({ token, expires_at: new Date(Date.now() + 3600000).toISOString(), permissions: input.permissions }, 201);
    }
    const permissions = grants.get(new Headers(init.headers).get("authorization").replace(/^(Bearer|token) /i, ""));
    if (!["read", "write"].includes(permissions.pull_requests)) {
      return json({ message: "Resource not accessible by integration" }, 403);
    }
    return json(path.endsWith("/pulls") ? [{ number: 42 }] : path.includes("/comments/") ? { id: 7 } : { number: 42 });
  });
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const keyPath = join(directory, "app-key.pem");
  writeFileSync(keyPath, privateKey.export({ type: "pkcs1", format: "pem" }));
  const config = { appId: "1", installationId: 2, keyPath, owner: "configured-owner", repo: "target", baseBranch: "main" };
  const clone = await call({ operation: "github.read_token", config });
  assert.deepEqual(grants.get(clone.body.result.token), { contents: "read" });
  for (const operation of [
    { operation: "github.pull_request", number: 42 },
    { operation: "github.branch_pull_requests", branch: "bot/session" },
    { operation: "github.review_comment", id: 7 },
  ]) {
    const result = await call({ ...operation, config });
    assert.equal(result.status, 200);
    assert.ok(result.body.result, JSON.stringify(result.body));
  }
});

test("credential files can be repaired without poisoning either SDK integration", async t => {
  const { directory, call } = await companion(t, async (_url, init) => {
    if (JSON.parse(init.body).query) {
      return json({ data: { agentActivityCreate: {
        success: true, lastSyncId: 1, agentActivity: { id: "activity" },
      } } });
    }
    return json({ token: "repaired-key-token", expires_at: new Date(Date.now() + 3600000).toISOString() }, 201);
  });
  const secretPath = join(directory, "webhook-secret");
  writeFileSync(secretPath, "");
  const body = JSON.stringify({ webhookTimestamp: Date.now() });
  for (const provider of ["github", "linear"]) {
    const result = await call({ operation: `${provider}.verify`, secretPath, body: Buffer.from(body).toString("base64"), signature: "invalid" });
    assert.equal(result.status, 200);
    assert.equal(result.body.error.kind, "credential_unavailable");
  }
  writeFileSync(secretPath, "synthetic-signing-secret");
  const signature = createHmac("sha256", "synthetic-signing-secret").update(body).digest("hex");
  for (const provider of ["github", "linear"]) {
    const result = await call({ operation: `${provider}.verify`, secretPath, body: Buffer.from(body).toString("base64"), signature: provider === "github" ? "sha256=" + signature : signature });
    assert.deepEqual(result.body, { result: true });
  }
  const keyPath = join(directory, "app-key.pem");
  const config = { appId: "1", installationId: 2, keyPath, owner: "configured-owner", repo: "target", baseBranch: "main" };
  for (const value of ["", "invalid-pem"]) {
    writeFileSync(keyPath, value);
    const result = await call({ operation: "github.read_token", config });
    assert.equal(result.status, 200);
    assert.equal(result.body.error.kind, "credential_unavailable");
    const unrelated = await call({ operation: "linear.create_activity", accessToken: "synthetic-token", input: { agentSessionId: "session", content: { type: "response", body: "Done" } } });
    assert.deepEqual(unrelated.body.result, { success: true, activityId: "activity" });
  }
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  writeFileSync(keyPath, privateKey.export({ type: "pkcs1", format: "pem" }));
  const repaired = await call({ operation: "github.read_token", config });
  assert.equal(repaired.body.result.token, "repaired-key-token");
  assert.equal((await call({ operation: "github.verify", secretPath: 1 })).status, 500);
  assert.equal((await call({ operation: "github.read_token", config })).status, 503);
});

// These are synthetic diagnostic fixtures exercising the official SDK's error parser.
// They do not assert that Linear guarantees this exact overflow wording.
test("Linear only classifies explicit content validation as a summary fallback", async t => {
  for (const [message, type, expected] of [
    ["Activity body is too long", "invalid input", "content_rejected"],
    ["Activity content is invalid", "invalid input", "content_rejected"],
    ["Agent session not found", "invalid input", "uncertain"],
    ["Could not process body", "internal error", "uncertain"],
  ]) {
    await t.test(message, async t => {
      const { call } = await companion(t, async () => json({ errors: [{
        message, extensions: { type, userError: type === "invalid input" },
      }] }));
      const result = await call({
        operation: "linear.create_activity", accessToken: "synthetic-token",
        input: { agentSessionId: "assigned-session", content: { type: "response", body: "Answer" } },
      });
      assert.equal(result.body.error.kind, expected);
      assert.equal(JSON.stringify(result.body).includes(message), false);
    });
  }
});

test("GitHub size fallback requires a body-length diagnostic, not just HTTP 422", async t => {
  for (const [message, expected] of [
    ["Body is too long (maximum is 65536 characters)", "content_rejected"],
    ["Body is too long (maximum is 999999 characters)", "content_rejected"],
    ["Commenting is not allowed", "rejected"],
  ]) {
    await t.test(message, async t => {
      const { directory, call } = await companion(t, async url => {
        if (String(url).endsWith("/access_tokens")) return json({
          token: "synthetic-token", expires_at: new Date(Date.now() + 3600000).toISOString(),
          permissions: { contents: "read", pull_requests: "write" },
          repositories: [{ id: 1, name: "target", full_name: "configured-owner/target" }],
        }, 201);
        return json({ message: "Validation Failed", errors: [{
          resource: "IssueComment", field: "data", code: "unprocessable", message,
        }] }, 422);
      });
      const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
      const keyPath = join(directory, "app-key.pem");
      writeFileSync(keyPath, privateKey.export({ type: "pkcs8", format: "pem" }), { mode: 0o600 });
      const result = await call({
        operation: "github.create_comment", number: 42, thread: 0, body: "Answer",
        config: { appId: "1", installationId: 2, keyPath, owner: "configured-owner", repo: "target", baseBranch: "main" },
      });
      assert.equal(result.body.error.kind, expected);
      assert.equal(result.body.error.status, 422);
      assert.equal(JSON.stringify(result.body).includes(message), false);
    });
  }
});

test("Linear requester profile is resolved by the supplied author ID", async t => {
  const { call } = await companion(t, async (_url, init) => {
    assert.equal(new Headers(init.headers).get("authorization"), "Bearer synthetic-token");
    const request = JSON.parse(init.body);
    assert.equal(request.variables.id, "request-author");
    return json({ data: { user: {
      id: "request-author", name: "Alex Example", displayName: "Alex",
    } } });
  });
  const result = await call({ operation: "linear.user", accessToken: "synthetic-token", id: "request-author" });
  assert.deepEqual(result.body.result, { id: "request-author", name: "Alex Example", displayName: "Alex" });
});

test("GitHub requester profiles use the stable author ID and authenticated SDK", async t => {
  const { directory, call } = await companion(t, async (url, init) => {
    if (new URL(url).pathname.endsWith("/access_tokens")) {
      return json({ token: "ghs_profile", expires_at: "2099-01-01T00:00:00Z", permissions: { contents: "read", pull_requests: "write" } });
    }
    assert.equal(new URL(url).pathname, "/user/123");
    assert.equal(new Headers(init.headers).get("authorization"), "token ghs_profile");
    return json({ id: 123, login: "alice", name: "Alice Example" });
  });
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const keyPath = join(directory, "profile-key.pem");
  writeFileSync(keyPath, privateKey.export({ type: "pkcs8", format: "pem" }), { mode: 0o600 });
  const result = await call({ operation: "github.user", id: 123, config: {
    appId: "1", installationId: 2, keyPath, owner: "example", repo: "mobile-app", baseBranch: "main",
  } });
  assert.deepEqual(result.body.result, { id: 123, login: "alice", name: "Alice Example" });
});

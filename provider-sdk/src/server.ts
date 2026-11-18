import { createHash } from "node:crypto";
import { AsyncLocalStorage } from "node:async_hooks";
import { chmodSync } from "node:fs";
import { createServer, type IncomingMessage } from "node:http";
import {
  LinearClient, LinearError, LinearErrorType, InvalidInputLinearError, RatelimitedLinearError,
} from "@linear/sdk";
import { RequestError } from "octokit";

import { GitHubOperations, verifyGitHubWebhook, type Configuration } from "./github.js";
import { LinearOperations, verifyLinearWebhook } from "./linear.js";
import { CredentialUnavailable, readCredential, validateGitHubKey } from "./credentials.js";

type LinearAuth = { accessToken: string };
type GitHubAuth = { config: Configuration };
interface Arguments {
  "linear.identity": LinearAuth;
  "linear.create_activity": LinearAuth & {
    input: Parameters<LinearClient["createAgentActivity"]>[0];
  };
  "linear.update_session": LinearAuth & {
    id: string; input: Parameters<LinearClient["updateAgentSession"]>[1];
  };
  "linear.issue": LinearAuth & { id: string };
  "linear.user": LinearAuth & { id: string };
  "linear.verify": { secretPath: string; body: string; signature: string };
  "github.verify": { secretPath: string; body: string; signature: string };
  "github.read_token": GitHubAuth;
  "github.agent_token": GitHubAuth;
  "github.source": GitHubAuth & { branch: string };
  "github.pull_request": GitHubAuth & { number: number };
  "github.branch_pull_requests": GitHubAuth & { branch: string };
  "github.permission": GitHubAuth & { username: string };
  "github.review_comment": GitHubAuth & { id: number };
  "github.user": GitHubAuth & { id: number };
  "github.update_description": GitHubAuth & { number: number; body: string };
  "github.create_comment": GitHubAuth & { number: number; body: string; thread: number };
  "github.update_comment": GitHubAuth & { id: number; body: string; inline: boolean };
  "github.revoke": GitHubAuth & { token: string };
}
type Call = { [K in keyof Arguments]: { operation: K; notAfter?: number } & Arguments[K] }[keyof Arguments];
const mutations = new Set<keyof Arguments>([
  "linear.create_activity", "linear.update_session", "github.update_description",
  "github.create_comment", "github.update_comment", "github.revoke",
]);

export async function startSDKServer(
  socket: string, upstream: typeof globalThis.fetch = globalThis.fetch,
) {
  class TransportError extends Error {}
  class Superseded extends Error {
    // Octokit propagates aborts without retrying them.
    override name = "AbortError";
  }
  const authorization = new AsyncLocalStorage<number | undefined>();
  const transport: typeof globalThis.fetch = async (input, init) => {
    const notAfter = authorization.getStore();
    if (notAfter !== undefined && Date.now() / 1000 >= notAfter) {
      throw new Superseded("Delivery authorization expired before the SDK sent its request");
    }
    try {
      // These SDKs use native fetch without a request deadline. Bound that
      // transport only; SDK retry/backoff owns the complete operation.
      const signal = AbortSignal.timeout(30_000);
      return await upstream(input, {
        ...init, redirect: "error",
        signal: init?.signal ? AbortSignal.any([init.signal, signal]) : signal,
      });
    } catch (cause) {
      throw new TransportError("Provider transport unavailable", { cause });
    }
  };

  const githubClients = new Map<string, GitHubOperations>();
  function github(config: Configuration) {
    const privateKey = readCredential(config.keyPath);
    const digest = createHash("sha256").update(privateKey).digest("hex");
    const key = JSON.stringify([config, digest]);
    let client = githubClients.get(key);
    if (!client) {
      // There is one configured installation. Discard the old key's token cache on rotation.
      validateGitHubKey(privateKey);
      githubClients.clear();
      client = new GitHubOperations(config, privateKey, transport);
      githubClients.set(key, client);
    }
    return client;
  }

  async function dispatch(call: Call) {
    switch (call.operation) {
      case "linear.verify":
      case "github.verify": {
        const secret = readCredential(call.secretPath);
        try {
          const body = Buffer.from(call.body, "base64");
          return call.operation === "linear.verify"
            ? verifyLinearWebhook(secret, body, call.signature)
            : await verifyGitHubWebhook(secret, body.toString("utf8"), call.signature);
        } catch {
          return false;
        }
      }
      case "linear.identity":
      case "linear.issue":
      case "linear.user":
      case "linear.create_activity":
      case "linear.update_session": {
        // SDK 102's custom fetch replaces its authorization fetch wrapper. Preserve
        // the OAuth header while retaining our timeout and delivery-expiry transport.
        const options = {
          accessToken: call.accessToken,
          headers: { Authorization: `Bearer ${call.accessToken}` },
          fetch: transport, redirect: "error" as const,
        };
        const client = new LinearOperations(new LinearClient(options));
        switch (call.operation) {
          case "linear.identity": return client.identity();
          case "linear.issue": return client.issue(call.id);
          case "linear.user": return client.user(call.id);
          case "linear.create_activity": return client.createActivity(call.input);
          case "linear.update_session": return client.updateSession(call.id, call.input);
        }
        break;
      }
      case "github.read_token": return github(call.config).readToken();
      case "github.agent_token": return github(call.config).agentToken();
      case "github.source": return github(call.config).source(call.branch);
      case "github.pull_request": return github(call.config).pullRequest(call.number);
      case "github.branch_pull_requests": return github(call.config).branchPullRequests(call.branch);
      case "github.permission": return github(call.config).permission(call.username);
      case "github.review_comment": return github(call.config).reviewComment(call.id);
      case "github.user": return github(call.config).user(call.id);
      case "github.update_description": return github(call.config).updateDescription(call.number, call.body);
      case "github.create_comment": return github(call.config).createComment(call.number, call.body, call.thread);
      case "github.update_comment": return github(call.config).updateComment(call.id, call.body, call.inline);
      case "github.revoke": await github(call.config).revoke(call.token); return null;
    }
    throw new Error("Unknown SDK operation");
  }

  function expectedError(error: unknown, call: Call) {
    const provider = call.operation.split(".")[0];
    const mutation = mutations.has(call.operation);
    const cause = error instanceof LinearError ? error.raw : error;
    const githubDetails = error instanceof RequestError ? error.response?.data as {
      message?: unknown; errors?: { message?: unknown }[];
    } | undefined : undefined;
    let kind: string, status = 0, retry_at = 0;
    const quota = error instanceof RequestError
      ? githubClients.values().next().value?.quotaUntil ?? 0 : 0;
    if (cause instanceof CredentialUnavailable) {
      kind = "credential_unavailable";
    } else if (cause instanceof Superseded) {
      kind = "superseded";
    } else if (cause instanceof TransportError || cause instanceof SyntaxError) {
      kind = mutation ? "uncertain" : "unavailable";
    } else if (error instanceof LinearError && cause instanceof Error && !("response" in cause)) {
      return null;
    } else if (quota > Date.now() / 1000) {
      kind = "rate_limited";
      retry_at = quota;
    } else if (error instanceof RatelimitedLinearError) {
      // Linear's SDK already parses quota headers; do not duplicate that parser.
      retry_at = Math.max(
        Date.now() / 1000 + (error.retryAfter ?? 60),
        error.requestsRemaining === 0 && error.requestsResetAt ? error.requestsResetAt / 1000 : 0,
        error.complexityRemaining === 0 && error.complexityResetAt ? error.complexityResetAt / 1000 : 0,
      );
      kind = mutation && error.status === 200 ? "uncertain" : "rate_limited";
    } else if (
      (call.operation === "github.create_comment" || call.operation === "github.update_comment") &&
      error instanceof RequestError && error.status === 422 &&
      [githubDetails?.message, ...(Array.isArray(githubDetails?.errors)
        ? githubDetails.errors.map(detail => detail?.message) : [])]
        .some(message => typeof message === "string" && /\bbody is too long\b/i.test(message))
    ) {
      kind = "content_rejected";
      status = error.status;
    } else if (
      call.operation === "linear.create_activity" && error instanceof InvalidInputLinearError &&
      error.errors?.length && error.errors.every(detail =>
        detail.type === LinearErrorType.InvalidInput && /\b(?:content|body)\b/i.test(detail.message))
    ) {
      // Linear has no dedicated size-error type. Only a definitive input rejection
      // naming the activity content qualifies; generic validation errors do not.
      kind = "content_rejected";
      status = error.status ?? 0;
    } else if (error instanceof RequestError || error instanceof LinearError) {
      status = error.status ?? 0;
      kind = status === 401 ? "unauthorized"
        : status === 403 ? "credential_rejected"
        : status === 404 ? "not_found"
        : status >= 500 || status === 408 || mutation && status === 200
          ? mutation ? "uncertain" : "unavailable"
          : "rejected";
    } else {
      return null;
    }
    return { provider, kind, status, retry_at };
  }

  async function readCall(request: IncomingMessage): Promise<Call> {
    const blocks: Buffer[] = [];
    let size = 0;
    for await (const block of request) {
      size += block.length;
      if (size > 16 * 1024 * 1024) throw new Error("SDK call exceeds its input bound");
      blocks.push(block);
    }
    return JSON.parse(Buffer.concat(blocks).toString("utf8")) as Call;
  }

  let failed = false;
  const server = createServer(async (request, response) => {
    if (request.method !== "POST" || request.url !== "/call" || failed) {
      response.writeHead(failed ? 503 : 404).end();
      return;
    }
    try {
      const call = await readCall(request);
      if (call.notAfter !== undefined && (!Number.isFinite(call.notAfter) || call.notAfter <= 0)) {
        throw new Error("Invalid delivery authorization");
      }
      let payload;
      try {
        payload = { result: await authorization.run(call.notAfter, () => dispatch(call)) };
      } catch (error) {
        const evidence = expectedError(error, call);
        if (evidence === null) throw error;
        payload = { error: evidence };
      }
      response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(payload));
    } catch (error) {
      failed = true;
      process.stderr.write(JSON.stringify({
        event: "provider_sdk_invariant_failed", error_type: error instanceof Error ? error.name : typeof error,
      }) + "\n");
      response.writeHead(500).end();
    }
  });
  await new Promise<void>((resolve, reject) => {
    const failure = (error: Error) => reject(error);
    server.once("error", failure);
    server.listen(socket, () => {
      server.off("error", failure);
      chmodSync(socket, 0o600);
      resolve();
    });
  });
  return server;
}

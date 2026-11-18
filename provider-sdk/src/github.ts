import { createAppAuth } from "@octokit/auth-app";
import { Webhooks } from "@octokit/webhooks";
import { Octokit } from "octokit";

export interface Configuration {
  appId: string;
  installationId: number;
  keyPath: string;
  owner: string;
  repo: string;
  baseBranch: string;
}

const SOURCE_READ = { contents: "read" } as const;
const COORDINATOR = { contents: "read", pull_requests: "write" } as const;
const AGENT = {
  contents: "write",
  pull_requests: "write",
  actions: "read",
  checks: "read",
} as const;
const QUIET = { debug() {}, info() {}, warn() {}, error() {} };

export class GitHubOperations {
  readonly api: Octokit;
  private readonly tokenApi: Octokit;
  readonly authenticate: ReturnType<typeof createAppAuth>;
  quotaUntil = 0;

  constructor(
    private readonly config: Configuration,
    privateKey: string,
    fetch: typeof globalThis.fetch = globalThis.fetch,
  ) {
    const limited = (seconds: number) => {
      this.quotaUntil = Math.max(this.quotaUntil, Date.now() / 1000 + seconds);
      // Report the SDK's quota evidence to the durable coordinator scheduler.
      return false;
    };
    const options = {
      request: { fetch },
      log: QUIET,
      // Keep SDK retries for transient errors. Quota waits belong to the durable
      // scheduler, so 429 joins the SDK's normal non-retryable HTTP statuses.
      retry: { doNotRetry: [400, 401, 403, 404, 410, 422, 429, 451] },
      throttle: {
        id: config.installationId.toString(),
        onRateLimit: limited,
        onSecondaryRateLimit: limited,
      },
    };
    this.tokenApi = new Octokit(options);
    this.api = new Octokit({
      ...options,
      authStrategy: createAppAuth,
      auth: { appId: config.appId, installationId: config.installationId, privateKey },
    });
    // auth-app's automatic installation grant has no scope options. Apply our
    // repository policy at issuance, leaving authentication and recovery to it.
    this.api.hook.before("request", request => {
      if (request.method === "POST" && request.url.endsWith("/access_tokens")) {
        request.repositories ??= [config.repo];
        request.permissions ??= COORDINATOR;
      }
    });
    this.authenticate = this.api.auth as ReturnType<typeof createAppAuth>;
  }

  private destination() {
    return { owner: this.config.owner, repo: this.config.repo };
  }

  async readToken() {
    return this.authenticate({
      type: "installation",
      repositoryNames: [this.config.repo],
      permissions: SOURCE_READ,
    });
  }

  async source(branch: string) {
    return (await this.api.rest.git.getRef({
      ...this.destination(), ref: `heads/${branch}`,
    })).data;
  }

  async agentToken() {
    // Each job needs its own token: revoking one job must not revoke another's.
    // Use the SDK endpoint directly rather than its shared installation-token cache.
    return (await this.api.rest.apps.createInstallationAccessToken({
      installation_id: this.config.installationId,
      repositories: [this.config.repo],
      permissions: AGENT,
    })).data;
  }

  async pullRequest(number: number) {
    return (await this.api.rest.pulls.get({
      ...this.destination(), pull_number: number,
    })).data;
  }

  async branchPullRequests(branch: string) {
    return (await this.api.rest.pulls.list({
      ...this.destination(), state: "all", head: `${this.config.owner}:${branch}`,
      base: this.config.baseBranch, per_page: 2,
    })).data;
  }

  async permission(username: string) {
    return (await this.api.rest.repos.getCollaboratorPermissionLevel({
      ...this.destination(), username,
      request: { retries: 0 },
    })).data;
  }

  async reviewComment(id: number) {
    return (await this.api.rest.pulls.getReviewComment({
      ...this.destination(), comment_id: id,
    })).data;
  }

  async user(id: number) {
    const user = (await this.api.rest.users.getById({ account_id: id })).data;
    return { id: user.id, login: user.login, name: user.name };
  }

  async updateDescription(number: number, body: string) {
    return (await this.api.rest.pulls.update({
      ...this.destination(), pull_number: number, body,
    })).data;
  }

  async createComment(number: number, body: string, thread: number) {
    const common = {
      ...this.destination(), body,
    };
    return (await (thread
      ? this.api.rest.pulls.createReplyForReviewComment({
        ...common, pull_number: number, comment_id: thread,
      })
      : this.api.rest.issues.createComment({ ...common, issue_number: number }))).data;
  }

  async updateComment(id: number, body: string, inline: boolean) {
    const args = {
      ...this.destination(), comment_id: id, body,
    };
    return (await (inline
      ? this.api.rest.pulls.updateReviewComment(args)
      : this.api.rest.issues.updateComment(args))).data;
  }

  async revoke(token: string) {
    // Revocation authenticates with the job's token, never the coordinator grant.
    await this.tokenApi.rest.apps.revokeInstallationAccessToken({
      headers: { authorization: `Bearer ${token}` },
    });
  }
}

export function verifyGitHubWebhook(secret: string, body: string, signature: string) {
  return new Webhooks({ secret }).verify(body, signature);
}

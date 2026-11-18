import { LinearClient } from "@linear/sdk";
import { LinearWebhookClient } from "@linear/sdk/webhooks";

export class LinearOperations {
  constructor(private readonly client: LinearClient) {}

  async identity() {
    const viewer = await this.client.viewer;
    const organization = await viewer.organization;
    return {
      id: viewer.id,
      app: viewer.app,
      active: viewer.active,
      organization: { id: organization.id },
    };
  }

  async createActivity(input: Parameters<LinearClient["createAgentActivity"]>[0]) {
    const result = await this.client.createAgentActivity(input);
    return {
      success: result.success,
      activityId: result.agentActivityId,
    };
  }

  async updateSession(id: string, input: Parameters<LinearClient["updateAgentSession"]>[1]) {
    const result = await this.client.updateAgentSession(id, input);
    return { success: result.success, sessionId: result.agentSessionId };
  }

  async issue(id: string) {
    const issue = await this.client.issue(id);
    return { id: issue.id, url: issue.url };
  }

  async user(id: string) {
    const user = await this.client.user(id);
    return { id: user.id, name: user.name, displayName: user.displayName };
  }
}

export function verifyLinearWebhook(secret: string, body: Buffer, signature: string) {
  // The current SDK verifies the timestamp in the signed body itself.
  return new LinearWebhookClient(secret).verify(body, signature);
}

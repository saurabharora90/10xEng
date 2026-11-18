import { createPrivateKey } from "node:crypto";
import { readFileSync } from "node:fs";

export class CredentialUnavailable extends Error {}

export function readCredential(path: string): string {
  if (typeof path !== "string") throw new TypeError("Credential path must be a string");
  let value: string;
  try {
    value = readFileSync(path, "utf8").trim();
  } catch (error) {
    if (error instanceof Error && "syscall" in error) {
      throw new CredentialUnavailable("Provider credential file is unavailable");
    }
    throw error;
  }
  if (!value) throw new CredentialUnavailable("Provider credential file is empty");
  return value;
}

export function validateGitHubKey(value: string): void {
  // Validate external credential content separately from SDK operations. A broken
  // key can be replaced without treating an SDK programming fault as recoverable.
  try {
    if (createPrivateKey(value).asymmetricKeyType !== "rsa") {
      throw new CredentialUnavailable("GitHub requires an RSA private key");
    }
  } catch {
    throw new CredentialUnavailable("GitHub private key is invalid");
  }
}

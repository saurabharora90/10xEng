# 10xEng

A background coding agent for mobile development. Start tasks in Slack or Linear, follow up on
GitHub PRs, and review results, recordings, and live simulator previews in your browser.
The current worker runs Claude on Macs with iOS simulators.

## Install

Use a [published release](https://github.com/saurabharora90/10xEng/releases).
You do not need to clone this repository or build the coordinator yourself.

You need a Mac with Xcode, a coordinator host, PostgreSQL, Google Pub/Sub, a Google Workspace
account for dashboard sign-in, and credentials for Claude and your chosen provider integrations.

1. Download the worker archive, setup archive, `release.json`, and `SHA256SUMS` for the same version.
   Verify the downloads with `shasum -a 256 -c SHA256SUMS` and extract the two archives separately.
2. Deploy the prebuilt coordinator image from `release.json`. Configure your target repository,
   Google sign-in, GitHub App, Claude credential, and Slack or Linear integration using the
   [setup guide](docs/SETUP.md).
3. In the extracted worker directory, edit `repository-config.json`. Copy
   `bootstrap-defaults.example.json` to `bootstrap-defaults.json` and set your coordinator URL.
4. Install Xcode and complete its first-launch setup. As the logged-in Mac user, run:

   ```bash
   ./bootstrap-mac.sh install
   ```

5. Open the printed administrator link, verify the pairing code, and approve the worker. Follow
   the Mac's permission prompts and wait for **Ready**.

The setup archive includes the full guide and configuration examples. The installer downloads
its dependencies and builds native helpers; it does not replace Xcode or macOS permission approval.

## Use

- **Slack:** invite the bot to a channel and mention it with a task. Mention it again for follow-ups
  in that thread. Direct messages work without mentions.
- **Linear:** assign a task to the configured agent integration.
- **GitHub:** mention `@10xEng` on an open PR created by an existing session to continue its work.
- **Dashboard:** open the session link to read results, inspect logs and recordings, or use the simulator.

Put build commands, test accounts, and app-specific instructions in your target repository's
`AGENTS.md`.

## Guides

- [Setup and configuration](docs/SETUP.md)
- [Updates, troubleshooting, and recovery](RUNBOOK.md)
- [Development, validation, and publishing releases](docs/DEVELOPMENT.md)
- [Runtime architecture](docs/ARCHITECTURE.md)

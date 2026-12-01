# Setup guide

Configure your own coordinator, provider apps, and workers using a published release.

## Access and credentials

Keep provider secrets, the GitHub App key and long-lived Google credentials on the coordinator.
Enroll Macs with individual protected credentials. Agents use job-scoped GitHub authentication
and, when enabled, short-lived Google read tokens; personal Mac logins and service-account keys
are unnecessary. Claude's shared credential is not independently revocable per job.

Any admitted work-domain account with a session link can read its inputs, results, activity and
recordings, and collaborate on its simulator. Provider issue/channel permissions do not restrict
that access. Cancellation and session management retain their authenticated write permissions.

Open the simulator from a session to use a dedicated view in the same tab. Its toolbar offers
audio, app restart, supported-browser fullscreen, and a link back to the session.

## Coordinator

Provision PostgreSQL, one Pub/Sub job topic and one unfiltered coordinator subscription.
Keep the deployment manifest outside the checkout. Deploy the coordinator image named in the
release's `release.json` as one API container. For GCP, copy it into your Artifact Registry;
no source build is needed.
Configuration is defined by [server.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/server.py),
[runtime_config.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/runtime_config.py) and [pubsub_config.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/pubsub_config.py).
Set `MOBILE_DEV_PUBSUB_PROJECT`, `MOBILE_DEV_PUBSUB_REGION`, `MOBILE_DEV_PUBSUB_TOPIC` and
`MOBILE_DEV_PUBSUB_SUBSCRIPTION`. The coordinator identity needs publication access to the topic
and consume/read access to the subscription. Macs need only their enrolled HTTPS credential;
adding a Mac requires no Pub/Sub resource or route file.

Use a direct or session-pooled PostgreSQL connection supporting `LISTEN`; transaction pooling is
unsupported.

For Cloud Run, use one serving revision, one warm instance, one API process and instance-based CPU.
The preview relay is process-local, so additional instances require a shared transport first.
Revision updates can overlap even with maximum scale one; follow the runbook rollout procedure.
Disable the platform invoker check so webhooks and device requests reach application authentication.
Trust forwarded HTTPS headers only behind the managed proxy.

Grant the runtime identity access to the deployment's database, secrets and Pub/Sub resources.
Subscription inspection needs Viewer as well as Subscriber permission. Keep database administrator
credentials separate from the application login.

For browser sign-in, create a Google OAuth **Web application** client with the exact coordinator
origin as an authorized JavaScript origin and the intended work accounts permitted by its audience.
Sign-in uses a secure persistent application cookie.
Configure client ID, public origin, work domain and administrators. This callback flow needs no
OAuth client secret or redirect URI. See [Google's setup guide](https://developers.google.com/identity/gsi/web/guides/get-google-api-clientid).

Optional cloud access:

- **Recording storage:** configure `MOBILE_DEV_RECORDINGS_BUCKET` and `MOBILE_DEV_PUBLIC_URL`.
  Grant the runtime identity Object Creator and Object Viewer on a private bucket with uniform
  access and public access prevention. Playback uses authenticated coordinator routes. Choose
  bucket/session retention together; deleting either can break playback.
- **Agent investigations:** set `MOBILE_DEV_GOOGLE_AGENT_SERVICE_ACCOUNT`. Enable IAM Credentials
  API, grant the coordinator `iam.serviceAccounts.getAccessToken` on that identity, and grant that
  identity the required read roles for the services and resources agents need. Service-account
  IAM grants control access, including any write access. It may be the coordinator's own account.
  Workers obtain short-lived tokens each turn and automatically refresh them during longer turns.
  IAM grant changes do not require redeployment or a new session; allow for IAM propagation.
  Issued tokens remain valid until expiry. Missing cloud access can block evidence gathering
  without preventing other task work.
- **Build artifacts:** configure approved bucket/prefix access through
  [cloud_reads.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/cloud_reads.py); sample-media access is a separate grant.

## Provider apps

The coordinator image includes the provider SDK companion. For Linear discovery and configuration
checks, run the commands below inside your configured coordinator container.

**Slack:** install the app in your workspace; enable event subscriptions and interactivity at
`/integrations/slack/events`. Configure installed workspace/app/bot IDs and the bot/signing secrets.
Subscribe to `app_mention` and `message.im`; grant `app_mentions:read`, `im:history`, `chat:write` and `users:read`.
Enable the Agents feature (`agent_view`, which adds `assistant:write`) and subscribe to
`agent_session_stopped` for Slack's native loading indicator and Stop control. Enable these app
settings and reinstall before deploying this integration. One response card per task is updated
with progress and the final response; no text streaming is used.
Enable App Home’s Messages tab and allow users to send messages there. Thread context and Slack file
attachments also need `channels:history`, `groups:history` and `files:read`; reinstall after changing
scopes. Invite the bot to its channels and mention it for every turn, including follow-ups.
DMs do not require a mention: each top-level DM starts a session; thread replies continue it.
External links remain in task context; an agent can fetch permitted GCS objects on demand.
Expiring bot tokens need external refresh.

**GitHub:** reuse the repository's publishing App. Set its webhook URL to
`https://COORDINATOR/integrations/github/events`, enable `issue_comment` and
`pull_request_review_comment`, and mount the webhook secret at
`MOBILE_DEV_GITHUB_WEBHOOK_SECRET_PATH`. Normal PR-comment events require Issues read access;
existing Pull requests read/write access permits replies on PRs. Configure
`MOBILE_DEV_PUBLIC_URL` for session links. The trigger is `@10xEng` (case-insensitive) and cannot be renamed.
Only repository writers can trigger work, and only on open PRs belonging to an existing harness
session, whether draft or ready for review. Follow-ups preserve its worker, branch and PR.

**Linear:** configure the native agent webhook, installed organization/app/webhook identities and
protected signing/client secret paths. Outgoing activities use the private app's client-credentials
grant. With client credentials and expected organization configured, run
`uv run python -m mobile_dev.linear_client discover` for its app-user identity, then `check` to
validate the complete configuration. These commands contact Linear.

## Repository and Mac setup

The checked-in [repository-config.json](https://github.com/saurabharora90/10xEng/blob/main/repository-config.json) contains example values.
Copy it to a deployment-owned file outside the checkout and configure the target repository and
publishing bot. Mount that file in the coordinator and set `MOBILE_DEV_REPOSITORY_CONFIG` to its
container path; the same image can serve different deployments without rebuilding. For local
Compose, add a read-only volume mount in a private Compose override. Configure the downloaded
worker archive's `repository-config.json` with the same values.
Without an override, the loader uses the release's `repository-config.json`.
Install the GitHub App for that repository and configure its
key and the Claude OAuth credential on the coordinator. Put app commands, test accounts and media
instructions in the target repository's `AGENTS.md`.

Grant the GitHub App repository permissions for Contents and Pull requests (read/write), and
Actions and Checks (read-only), so agents can publish changes and inspect CI results and logs.
Approve updated permissions on existing installations when GitHub requests it.

Deploy the coordinator before distributing bundles that use its setup API.

1. Download the versioned worker and setup archives plus `SHA256SUMS` and `release.json` from
   [GitHub Releases](https://github.com/saurabharora90/10xEng/releases). Keep the downloaded files
   together and run `shasum -a 256 -c SHA256SUMS` before extracting them into separate directories.
   In the worker directory, configure `repository-config.json`, copy
   `bootstrap-defaults.example.json` to `bootstrap-defaults.json`, and set your coordinator URL.
   The coordinator must mount the same repository configuration.
2. On the Mac, download and install a compatible Xcode from Apple. Open Xcode and complete its
   license and first-launch setup. The installer reuses the saved Xcode when available, otherwise
   tries the system selection and `/Applications/Xcode.app`. It sets `DEVELOPER_DIR` for the worker;
   changing the global selection is unnecessary. For another location, configure `developer_dir`.
   Discovery fills automatic settings; updates preserve the saved toolchain and simulator settings.
3. Choose an operational worker name during pairing and approve it in the administrator page.
   No broker provisioning or route file is needed for an additional Mac.
4. As the logged-in Mac user, open Terminal in the extracted directory and run:

   ```bash
   ./bootstrap-mac.sh install
   ```

5. Open the printed `/admin` link, find the pending Mac in **Workers**, confirm its pairing code,
   enter the provisioned worker name and approve it. The installer checks cloud access and continues
   setup. If pairing is cancelled or fails, rerun the same install command.

   Follow the installer prompts for administrator authorization and native input/audio permissions.
   It installs host and worker tools, the simulator runtime and Metal tools. Terminal and
   **Workers** show progress. Successful setup marks
   the worker **Ready** and enables tasks. A failure leaves it paused and reports the failing
   step; rerun the same command after resolving the error.

Workers install under `~/10XEng`. The target repository is cloned to
`<installation-root>/<owner>/<repository>`: for example, `example/mobile-app` uses
`~/10XEng/example/mobile-app`. Bootstrap, repository setup, and worker startup derive this path
from `repository-config.json`.

`profile.json` in that installation is the saved configuration for subsequent installs. Every
successful install saves its complete profile there, including repository setup and environment
settings. Keep approved media outside the checkout and configure its path explicitly in
`repository_environment`, for example `TEST_MEDIA_DIR: "{root}/test-media"` when the target
repository documents that setting. Verify that directory is populated before running app tests.
Keep the worker’s Mac user logged in so its managed service can run, including after a reboot.

Bundled `build-and-audit` and `xcodebuildmcp-cli` skills are updated on every install;
additional `required_skills` must exist in the user's configured skills library.

Rendering coordination is optional: leave `render_admission.activity_file` null unless a compatible
reporter is deployed and validated. A liveness report alone does not establish idle capacity.

PostgreSQL and Google Pub/Sub are required; recording storage and agent cloud-read access are
optional. Production Google sign-in requires a Google Workspace domain.

## Running the released image with Compose

The setup archive includes Compose files and configuration examples. Create `.env` with your
coordinator settings, then add the provider overlays and external secret mounts you need.
Set `TENXENG_IMAGE` to the immutable `coordinator_image` value in `release.json`:

```bash
export TENXENG_IMAGE='ghcr.io/OWNER/10xeng@sha256:RELEASE_DIGEST'
docker compose -f compose.yaml -f compose.release.yaml pull
docker compose -f compose.yaml -f compose.release.yaml up -d --no-build
```

The bundled PostgreSQL service is for local evaluation. Production operators should use their own
protected database configuration, public HTTPS endpoint, and deployment manifest. Configure real
Pub/Sub resources; the release does not provision cloud infrastructure or provider apps.

For a deployment-specific worker archive built from source, see
[development](DEVELOPMENT.md#custom-worker-archives). For updates and recovery, see the
[runbook](../RUNBOOK.md).

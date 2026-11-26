# 10XEng

## Overview

Run coding tasks from Slack, Linear or GitHub on enrolled Macs, then review results and simulator
previews through a Google-authenticated session page. This guide covers installation;
[RUNBOOK.md](RUNBOOK.md) covers maintenance and recovery. The current worker targets Claude and
iOS simulators.

The session page shows requests, results, logs, PRs and recordings, with a live simulator view.
Uploaded recordings also appear as **View recording** links in Slack, Linear and the PR description;
playback requires dashboard sign-in. PRs without an uploaded recording show only **View session**.
Slack, Linear and GitHub requests show their author’s display name when profile access is available.
Each turn retains its own author, including follow-ups from other participants. Names are cached;
unavailable profiles or historical requests without a verified author fall back to “Requester”.
Active work refreshes automatically; use **Refresh** when idle and **Load older** for history.

## Contents

- [Trust boundary](#trust-boundary)
- [Coordinator](#coordinator)
- [Provider apps](#provider-apps)
- [Repository and Mac setup](#repository-and-mac-setup)
- [Local development and validation](#local-development-and-validation)
- [Continuous integration](#continuous-integration)
- [Source references](#source-references)

## Trust boundary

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
Keep the deployment manifest outside the checkout. Build with `build-image.sh`; deploy one API
container. The coordinator supervises the job publisher, subscriber, scheduler and provider senders.
Configuration is defined by [server.py](mobile_dev/server.py),
[runtime_config.py](mobile_dev/runtime_config.py) and [pubsub_config.py](mobile_dev/pubsub_config.py).
Set `MOBILE_DEV_PUBSUB_PROJECT`, `MOBILE_DEV_PUBSUB_REGION`, `MOBILE_DEV_PUBSUB_TOPIC` and
`MOBILE_DEV_PUBSUB_SUBSCRIPTION`. The coordinator identity needs publication access to the topic
and consume/read access to the subscription. Macs need only their enrolled HTTPS credential;
adding a Mac requires no Pub/Sub resource or route file.

PostgreSQL owns jobs, session affinity and assignments; Pub/Sub carries job notifications.
Workers fetch assignments over HTTPS and journal a fenced start before execution. An offline
Mac's sessions wait for that Mac. Ownership expiry interrupts coordinator state without imposing
a coding-duration limit or authorizing replay. See [worker.py](mobile_dev/worker.py) and
[store.py](mobile_dev/store.py).

Use a direct or session-pooled PostgreSQL connection supporting `LISTEN`; transaction pooling is
unsupported. Commit notifications wake scheduling and provider delivery; durable rows recover work
on startup or reconnect. Unexpected component failures fail API health. Monitor it externally;
known provider outages preserve pending delivery.

Provider API calls use the official Python Slack SDK and the official TypeScript Linear SDK and
Octokit. A single supervised Node companion runs inside the coordinator container, reached only
through a private Unix socket. Python owns database transactions, routing, delivery claims and
recovery; the companion performs a fixed set of SDK operations. It starts before serving requests
and is terminated with the coordinator. An unexpected exit or internal protocol fault fails health.
Workers require no companion process or provider secrets.

Slack uses its SDK's default request timeout and connection retry. Octokit's authentication hook
handles token lifecycle and its retry plugin handles transient requests. The TypeScript SDKs use
native fetch, whose request bound lives in [server.ts](provider-sdk/src/server.ts). Provider quota
hints feed the durable database retry schedule. Linear's SDK does not renew the private-app
client-credentials grant, so the coordinator retains that small OAuth and identity-verification policy.
No SDK operation searches historical comments to prevent duplicates. A lost send acknowledgement
may produce another status reply; confirmed IDs are retained for edits. Coding execution and inbound
request deduplication are unchanged by this notification policy.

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
Sign-in uses a secure persistent application cookie valid for 30 days.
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
  [cloud_reads.py](mobile_dev/cloud_reads.py); sample-media access is a separate grant.

## Provider apps

Before running GitHub or Linear setup commands from a checkout, run
`npm --prefix provider-sdk ci --ignore-scripts` and `npm --prefix provider-sdk run build`.
The coordinator image already includes the compiled companion and its production dependencies.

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
New sessions atomically save their configured repository and branch assignment. Branches use
`<bot_login without [bot]>/<session-id>`; existing assigned names stay unchanged. Publication
verifies the configured repository and bot author, then saves the PR number. GitHub mentions route
only through the saved repository + PR number → session association, never by parsing a branch.
Missing or conflicting associations fail explicitly.

Replies use the configured App identity, update one status comment per turn, and stay on GitHub (in the
review thread for inline comments). They use the same summaries and verified links as other
providers. GitHub turns do not create Slack or Linear replies.

**Linear:** configure the native agent webhook, installed organization/app/webhook identities and
protected signing/client secret paths. Outgoing activities use the private app's client-credentials
grant. With client credentials and expected organization configured, run
`uv run python -m mobile_dev.linear_client discover` for its app-user identity, then `check` to
validate the complete configuration. These commands contact Linear.

See `compose.slack.yaml` and `compose.linear.yaml` for settings. Each enabled provider drains
only its committed work in the API process. Database commit signals wake it; saved retry times
and startup/reconnect drains preserve work without history scans or a broker round trip.
Disabling a connector preserves its work until re-enabled. Unexpected faults stop the affected
connector and fail health while other connectors continue. See
[provider_work.py](mobile_dev/provider_work.py) and [replies.py](mobile_dev/replies.py).
The worker supplies the final-response contract through its Pydantic-generated CLI schema;
the coordinator supplies Stop-check instructions. The coding agent returns
the complete Markdown response, a short fallback summary and its assessment of the outcome in
one structured result. The dashboard shows the full response separately from execution logs.
Providers receive the full response first; a confirmed length rejection (or a content-validation
rejection in Linear) switches that revision to the summary with a notice and session link.
Network, authentication and rate-limit errors do not trigger shortening. Artifact publication
continues in the background without changing the answer. There is no separate summarization call.
Response-contract changes require updated worker bundles. Stop-check instructions and provider
formatting ship with the coordinator.

## Repository and Mac setup

The checked-in [repository-config.json](repository-config.json) contains example values.
Copy it to a deployment-owned file outside the checkout and configure the target repository and
publishing bot. Mount that file in the coordinator and set `MOBILE_DEV_REPOSITORY_CONFIG` to its
container path; the same image can serve different deployments without rebuilding. For local
Compose, add a read-only volume mount in a private Compose override. Build worker bundles with
`--repository-config /absolute/private/repository-config.json`; both sides must use the same values.
Without an override, the loader uses the release's `repository-config.json`.
Install the GitHub App for that repository and configure its
key and the Claude OAuth credential on the coordinator. Put app commands, test accounts and media
instructions in the target repository's `AGENTS.md`.

Grant the GitHub App repository permissions for Contents and Pull requests (read/write), and
Actions and Checks (read-only), so agents can publish changes and inspect CI results and logs.
Approve updated permissions on existing installations when GitHub requests it.

Deploy the coordinator before distributing bundles that use its setup API.

1. Build and deliver a bundle from this directory. Copy
   [bootstrap-defaults.example.json](bootstrap-defaults.example.json) to a private deployment file,
   set its coordinator URL and worker defaults, then run:

   ```bash
   uv run python -m mobile_dev.bootstrap package \
     --repository-config /absolute/private/repository-config.json \
     --defaults /absolute/private/bootstrap-defaults.json \
     --output /private/tmp/10XEng-bootstrap.tar.gz
   ```

   Transfer through your approved administration channel, verify the printed SHA-256 and extract
   it. The bundle contains the deployment's coordinator address and setup defaults.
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

Workers install under `~/10XEng` and use `dev.tenxeng.10xEng.*` native and service identifiers.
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

For a standalone release, distribute the coordinator image and a checksum-verified worker archive.
A generic worker archive can be made without `--defaults`; before installing it, operators configure
its `repository-config.json` and copy `bootstrap-defaults.example.json` to `bootstrap-defaults.json`
with their coordinator address. Include both example files in the release distribution.
The Mac installer requires native macOS, selected Xcode and interactive permission approval;
the coordinator container does not replace those prerequisites. PostgreSQL and Google Pub/Sub
are required; recording storage and agent cloud-read access are optional. Production Google
sign-in currently requires a Google Workspace domain, rather than personal Gmail accounts.

## Local development and validation

Requirements: Docker Compose, uv/Python 3.13 and a Mac with native tools for worker execution.
From this directory:

```bash
./run.sh setup
./run.sh tools
# Configure .env job-topic/subscription settings and external secret/config files.
./run.sh up
./run.sh token
```

Open `http://127.0.0.1:8765/admin`. Enroll the worker before `./run.sh worker`. For Google sign-in,
copy `.env.google.example` to ignored `.env.google`, fill its settings, register
`http://localhost:8765` as an origin and open that exact hostname. Compose overlays document local
settings; secret file paths point outside the checkout. `./run.sh down` preserves database volumes.

For synthetic intake, use [local_driver/events.py](local_driver/events.py) to configure the signed
webhook driver, with synthetic IDs/secrets and no outgoing provider credentials:

```bash
uv run --no-sync python -m local_driver.app --config /absolute/private/webhook-driver.json --port 8766
```

A lost acknowledgement needs retry/redelivery with the same request identity. HTTP 200 proves
receipt only; check job execution and results. Test real provider installs separately.

Tests create/drop isolated schemas in a disposable PostgreSQL database:

```bash
export MOBILE_DEV_TEST_DATABASE_URL='postgresql://USER:PASSWORD@127.0.0.1:PORT/TEST_DATABASE'
npm --prefix provider-sdk ci --ignore-scripts
npm --prefix provider-sdk test
uv run ruff check .
uv run ruff format --check .
uv run pyright --project pyproject.toml mobile_dev local_driver
uv run pytest
```

Missing infrastructure produces skips. See [tests/run_device_acceptance.sh](tests/run_device_acceptance.sh)
for Docker/Pub/Sub acceptance prerequisites. Local tests do not establish provider permissions,
recording bucket access, managed capture permissions or multi-Mac recovery; verify those in your
deployment before expanding access.

## Source references

- [database.py](mobile_dev/database.py), [store.py](mobile_dev/store.py): scheduling transaction
  boundaries and lease expiry; [live.py](mobile_dev/live.py): idle-stream heartbeats and bounded
  permission-check recovery.
- [bootstrap.py](mobile_dev/bootstrap.py), [bootstrap-manifest.json](bootstrap-manifest.json): packaging,
  profile validation and tool pins.
- [agent_policy.md](mobile_dev/agent_policy.md): requested agent outcomes;
  [.agents/skills](.agents/skills): bundled implementation and native-tool workflows.
- [agent_response.py](mobile_dev/agent_response.py): Pydantic final-response model; field descriptions
  guide the agent, `model_json_schema()` supplies the CLI schema and `model_validate()` validates
  the returned structured output;
  [job_results.py](mobile_dev/job_results.py): job-scoped artifact publication;
  [task_results.py](mobile_dev/task_results.py): shared provider presentation;
  [slack_replies.py](mobile_dev/slack_replies.py) and
  [linear_replies.py](mobile_dev/linear_replies.py): delivery.

## Continuous integration

The repository workflow runs the provider SDK build/tests, Python formatting, linting and type
checks, and the PostgreSQL-backed suite with the official Pub/Sub emulator. A separate matrix
job builds the coordinator image and exercises packaged startup, recovery and sustained runtime
acceptance. Native simulator/audio acceptance remains an explicit Mac-side check. The secret-scanner
configuration keeps the default rules and exempts only literal non-functional mock-token values.

Fresh worker installations keep the configured target application's checkout under the managed
installation's `repository/` directory. Native helpers use project-specific `dev.tenxeng.10xEng.*`
identifiers. Reusing an existing installation requires a separate migration of its checkout path
and native identities. Preserve its private state and session ownership until that migration is
verified; the source extraction does not move running installations.

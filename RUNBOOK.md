# 10XEng operations

## Overview

Operate the existing managed installation as its enrolled Mac user through your approved
administration channel. Setup is in [README.md](README.md).

## Contents

- [Diagnosis](#diagnosis)
- [Worker updates](#worker-updates)
- [Coordinator updates](#coordinator-updates)
- [Recovery](#recovery)
- [Credentials and cloud access](#credentials-and-cloud-access)
- [Previews and storage](#previews-and-storage)
- [Provider delivery](#provider-delivery)

## Diagnosis

New-Mac setup appears in `/admin` → **Workers**: approve a pending pairing code, then watch its
installation stage. It stays paused until the installer verifies tools, a simulator test app, native
input/video and audible capture. Failed setup reports a failed stage and must not be manually
enabled to bypass readiness. If cancelled or failed, rerun the same bundle's
`./bootstrap-mac.sh install`. Install Xcode and complete its first-launch setup before running the installer. Administrator
authorization and privacy consent are entered on the Mac.

New pairing creation is rate limited per client and globally. For HTTP 429, wait for the returned
`Retry-After` interval and rerun the same installer.

For dispatch setup errors, verify the coordinator's configured job topic, unfiltered subscription
and runtime identity permissions. There are no per-Mac subscriptions or routing files. The installer
checks coordinator health before installing tools. For setup API mismatches, deploy matching
coordinator and bundle releases. For Xcode errors, open the selected Xcode and complete its setup.

Check authenticated administrator state, API health and the Mac's managed status and
`logs/worker.log`. Idle waiting has no age cutoff. Unexpected job-dispatch or provider-consumer
failures make API health fail and preserve pending work. Confirmed provider identity/destination
conflicts retain delivery errors. Fix the reported cause before restarting. Expected external
failure recovery is described below. Logs and health failures do not themselves send an operator
notification; deployment alerting must monitor them. `/health` does not establish native-tool
readiness.
Provider failures and repair are covered in [Provider delivery](#provider-delivery).
Collect worker/session/job IDs, UTC time, release identity and sanitized errors. Keep secrets,
prompts and recordings out of shared reports. Leave unrelated host services running.

## Worker updates

Deploy the coordinator before distributing worker bundles. For incompatible schema or protocol changes,
drain and stop both installations before updating; do not overlap incompatible releases.

Managed workers have no automatic coding-task runtime limit. A directly launched worker can
opt into a budget with `--job-timeout`; zero is unlimited. Individual network calls and native
setup probes remain bounded. A missed ownership renewal pauses coordinator operations and preview
reconnects while an already running command continues. The same run/epoch can renew after
connectivity returns; an explicit release, revocation or ownership takeover still fences it.
Do not replay the job to recover a network outage.

Execution and the agent's final response are reported before optional artifact publication.
Inspect the Mac's private `state/enrichment/` queue and `enrichment_pending` logs when recordings
or PR discovery are delayed.
The queue retries independently while the worker can accept new coding work. Preserve it and
original recordings across updates; do not delete it to force another upload. Native recording
shutdown and app snapshotting finish before another task uses the simulator. The coding agent
writes the response, fallback summary and outcome together; there is no separate summarization
call. The Stop checker remains enabled.
An empty successful CLI trailer preserves the preceding structured answer. Further agent/user
messages invalidate that answer until a new result arrives; malformed responses and errors still fail.
The worker's [managed hook](mobile_dev/stop_check.py) allows idle waits for background work and
scheduled wakeups, then requests missing structured output inside the same coding conversation.
Look for `structured response required` or `response-format limit reached` in local execution logs.
Final schema validation still applies after exhausted corrections or unavailable hooks. Updating
this guard requires worker bundles; the coordinator API and checker instructions are unchanged.

1. Choose **Pause worker** beside its status in `/admin`, or use
   `POST /api/workers/WORKER/drain`, body `{"draining":true}`.
   Let work finish or cancel and wait for worker confirmation; a stale heartbeat does not prove
   native processes stopped.
2. Inspect and stop the original installation:

   ```bash
   fleet_root="$HOME/10XEng"
   test -f "$fleet_root/.10xeng-bootstrap"
   "$fleet_root/current/bootstrap-mac.sh" --root "$fleet_root" status
   "$fleet_root/current/bootstrap-mac.sh" --root "$fleet_root" stop
   ```

3. Install an unpacked, checksum-verified bundle using the saved installation identity:

   ```bash
   ./bootstrap-mac.sh --root "$fleet_root" install
   ```

   This also updates the bundled skills. Use `--repair-tools` for pinned-tool repair.
   Install and complete Xcode setup before rerunning the installer after an Xcode change.
   It reuses the saved Xcode, then tries the system selection and `/Applications/Xcode.app`.
   Updates preserve resolved Xcode/runtime/device settings; use an explicit profile to change them.
4. Confirm **Ready**, identity, heartbeat, saved session state and preview behavior. Successful
   paired installation enables tasks after readiness checks. Online/offline indicates connectivity
   separately from task admission.

For a restart without an update, use the installed wrapper's `start` and `status` commands.
At startup the worker reads PATH from the Mac user's interactive login shell, then prepends its
managed tools. Run repository tool setup as that user and restart the worker after shell PATH
changes. Other shell-exported variables are not imported. If shell startup fails or exceeds ten
seconds, the worker logs a warning and uses its default PATH.
While drained and idle, `rollback` restores the previous recorded release. It does not roll back
skills or the database. Keep the worker drained if recovery fails.

## Coordinator updates

Before rollout, run the packaged coordinator acceptance against the exact candidate image,
a disposable PostgreSQL database, and the local official Pub/Sub emulator. The sustained phase
must run for three minutes; shorter development smoke runs do not satisfy this gate. It checks
worker leases, media/input, unrelated writes, coordinator health and recovery after resource contention.

```bash
# Run from the harness checkout directory.
: "${MOBILE_DEV_TEST_DATABASE_URL:?Set a disposable PostgreSQL URL}"
: "${MOBILE_DEV_TEST_PUBSUB_EMULATOR:?Set the local Pub/Sub emulator address}"
: "${MOBILE_DEV_TEST_DOCKER_IMAGE:?Set the exact candidate image}"
MOBILE_DEV_TEST_SUSTAINED_SECONDS=180 \
MOBILE_DEV_TEST_RESOURCE_BLOCKER_SECONDS=70 \
MOBILE_DEV_TEST_RUNTIME_BLOCKER=1 \
uv run pytest -q tests/test_compose_dispatch.py
```

This exercises synthetic workers and relay transport. Verify native simulator video/input and
background-tab recovery separately, then observe worker lease continuity and instance health
after deployment. Local Compose does not reproduce Cloud Run's whole-instance restart policy.

Export the live service to a protected directory outside the checkout:

```bash
gcloud run services describe SERVICE --project PROJECT --region REGION --format export
```

Change the immutable image digest and intended settings in that export, deploy it and retain it
as the deployment manifest. Preserve provider IDs, environment and secret references. Test fixtures
are not deployment templates. The coordinator runs in one API container.

The preview relay is process-local. Drain affected work, disconnect previews and stop their
producers before switching revisions; restart the same workers and verify reconnection afterward.
Use one revision at 100% traffic. Maximum scale one still permits revision overlap. Compatible
UI/API-only updates without live previews do not require worker restarts. Incompatible schema or
protocol changes require stopping the coordinator and affected workers first.

For a local outage, run `./run.sh up` with the original configuration and database volumes.
Never delete volumes, stamp schema versions or create an empty replacement database to recover.
Use your deployment's backup/restore procedure. A new coordinator URL needs fresh enrollment/state.

The standalone release starts at a single `0001_initial.sql` baseline. Legacy migration histories
are incompatible and are deliberately rejected at startup. Existing deployments must use a separately
rehearsed conversion, including the per-job requester column and historical provider attribution.
Back up the database first, drain admission and confirm no active executions, pending artifacts or
previews before stopping the coordinator for conversion. Verify preserved jobs, session assignments
and enrollment before restoring admission. Keep backups, credentials and one-off conversion tooling
outside the public repository. Historical requests whose provider records are unavailable retain the
“Requester” fallback; do not substitute the session owner for an unknown turn author.
Subsequent schema changes append `0002`, `0003` and so on. Keep fresh-install, upgrade,
rollback-on-failure and newer-schema rejection tests. Schema version numbers do not establish
worker protocol compatibility. Verify each release's coordinator and worker requirements separately.
GitHub requests use the fixed, case-insensitive `@10xEng` trigger.

## Recovery

Keep the affected worker drained and preserve its state, clone, worktrees, simulator metadata,
agent history and pending recordings. Confirm supervised processes stopped, then restart the same
installation and identity. Heartbeat loss does not stop the agent; do not start a second copy.
Do not remove locks or identity files, force takeover, or bypass recovery process checks.

Completed executions are saved privately in `state/completion/pending.json` before publishing.
On restart, the original worker reports the saved execution result and preserves pending summary
and artifact work in its independent enrichment queue. After simulator evidence is captured and
the coordinator acknowledges execution, new coding can start. Enrichment retries separately and
never reruns the coding agent. Preserve pending completion/enrichment files and recordings until
their corresponding acknowledgment or confirmed publication.

`native_shutdown_unconfirmed` stops the worker before admission reopens. Preserve its execution
journal and any saved completion, restore native tool availability, then restart the same
installation. Recovery finalizes native state even when coding crashed before saving a completion;
it never reruns coding.

Inspect edits and external effects before an explicit follow-up: a lost response may follow a
successful push, PR, upload or provider message. Reopen the session if needed. Copying only a
worktree to another Mac is not recovery; leave assignment intact if its original state is lost.

## Credentials and cloud access

For `worker_instance_busy`, find the process renewing that name. For `worker_state_mismatch`,
use the original root and `identity.json`. To rotate a credential, drain and stop, obtain a fresh
enrollment ticket, then run from the installed release:

```bash
uv run --no-sync python -m mobile_dev.device_enrollment \
  --server https://COORDINATOR --worker WORKER \
  --enrollment-file /private/path/ticket \
  --candidate-file /private/path/new-candidate.token \
  --replace-file /private/path/configured-worker.token
```

Keep the configured token path stable and preserve the candidate for retries until restart is
confirmed. Then remove ticket and candidate. Re-enabling a revoked name does not restore its token.
Replace provider/model/GitHub secrets at their coordinator sources, not with personal Mac logins.

For Google-read failures, check `MOBILE_DEV_GOOGLE_AGENT_SERVICE_ACCOUNT`, IAM Credentials API,
coordinator impersonation permission and the target service account's IAM grants. Workers obtain
short-lived tokens each turn and automatically refresh them during longer turns. IAM grant changes
do not require a deployment or a new session; allow for IAM propagation. Test an uncached read with
the relevant identity; cached artifacts do not prove access. Never copy service-account keys.

## Previews and storage

Check the owning worker, session capacity and saved app/runtime when a preview waits. Verify
install/launch separately from streaming; a Home screen only proves transport. Reconnect after
sign-out or coordinator restart; do not erase simulators to repair transport.

Browser tabs pause their simulator connection after 30 seconds in the background and reconnect
when visible again. Closing a tab releases its viewer; the existing preview grace period still
allows a quick return without restarting the simulator.

Expired-session cleanup also removes Xcode DerivedData whose recorded workspace belongs to that
session's worktree, including Swift package build products. Other sessions' DerivedData and shared
Xcode caches are preserved.

Under disk pressure, between jobs the worker first reclaims managed dependency caches, then
reclaims its own older idle sessions' DerivedData, oldest first, until the free-space minimum is
met. Build caches and session activity must be at least `build_cache_idle_days` old (default one
day). Executions awaiting recovery and resident previews are excluded. Worktrees, conversations,
recordings and session lifetimes are preserved; the next build recreates evicted products.
Shared Xcode caches and other installations' build products are not swept.

For disk pressure, inspect the private profile limits and run from the installed release:

```bash
uv run --no-sync python -m mobile_dev.storage --state "$fleet_root/state"
```

Review candidates before using `--apply`. Protect active work and pending recordings.
Standalone `--apply` requires stopping the managed worker first; its process lock prevents
manual cache cleanup from racing builds. Prefer automatic between-job maintenance.
Export needed edits before session expiry; see [storage.py](mobile_dev/storage.py) for eligibility/limits.
Preserve recording originals until upload and PR reference are confirmed. Recording staging admits
one upload at a time to bound coordinator memory; concurrent attempts return HTTP 503 with
`Retry-After` and stay in the worker's enrichment queue. Inspect
[proof_video.py](mobile_dev/proof_video.py) and [recordings.py](mobile_dev/recordings.py) for failures.

## Provider delivery

Slack uses native agent sessions. Enable Agents and subscribe to `agent_session_stopped` in the
app settings; reinstall the Slack app after changing those settings.
If loading or Stop is missing, inspect `slack_agent_sessions.error` and confirm those settings.
Transport outages and rate limits retry. Native status configuration/response failures retain
an actionable error and retry independently, so delivery can recover after the provider or
configuration is fixed. A confirmed bot/workspace identity conflict is not an availability failure.
Message delivery and native status delivery retry independently. A Stop request keeps native
processing until the worker confirms that coding stopped; a lost heartbeat is not confirmation.
Native processing clears after the final response card is delivered. Expected provider failures
remain pending with a visible error; invariant failures stop the consumer. Verify completion
notifications in the Slack client; ordinary message edits alone do not establish notification
behavior.
Slack automatically clears `processing` after one hour. The harness refreshes that status while
work remains active, as required by [Slack's session lifecycle](https://docs.slack.dev/ai/agent-sessions/).

Use the authenticated read-only provider reply-status routes in [server.py](mobile_dev/server.py)
to inspect pending sends and sanitized errors. Repair provider permissions, credentials or availability,
then allow the saved retry to run. There are no attach, recheck, discard or forced-retry APIs.
Slack permission denials retain their sanitized API error code and retry the affected delivery;
only rate limits impose a shared provider cooldown. Malformed harness payloads and confirmed
identity or destination conflicts fail the consumer and its health check.
A restart recovers pending work. Confirmed message IDs support subsequent edits; unconfirmed
creates may be sent again. Do not replay incoming webhooks or coding jobs to fix a notification.

GitHub rate limits retain the server's retry/reset time and pause all coordinator GitHub API
calls for the same installation, including token issuance, PR routing, publishing and replies.
Restarting the coordinator does not clear that pause. Worker enrichment saves the returned retry
time locally and waits until then; restarting the worker does not clear that wait. New enrichment
wakes the consumer immediately, and an empty enrichment queue waits without periodic polling. Repair permission
or credential failures at their source; do not reset delivery rows to bypass a provider limit.

GitHub does not automatically redeliver failed incoming webhooks. If a request fails before the
harness durably accepts it, inspect the GitHub App's recent deliveries and explicitly redeliver
it after restoring ingress. Outbound recovery preserves accepted work; it cannot recover a webhook
that GitHub never delivered successfully. See GitHub's
[redelivery documentation](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks).

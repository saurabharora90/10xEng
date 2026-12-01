# Runtime architecture

Implementation details for contributors and operators. Setup is in [SETUP.md](SETUP.md);
updates and recovery are in the [runbook](../RUNBOOK.md).

## Scheduling and provider SDKs

PostgreSQL owns jobs, session affinity and assignments; Pub/Sub carries job notifications.
Workers fetch assignments over HTTPS and journal a fenced start before execution. An offline
Mac's sessions wait for that Mac. Ownership expiry interrupts coordinator state without imposing
a coding-duration limit or authorizing replay. See [worker.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/worker.py) and
[store.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/store.py).

See the [setup guide](SETUP.md#coordinator) for database connection requirements.
Commit notifications wake scheduling and provider delivery; durable rows recover work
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
native fetch, whose request bound lives in [server.ts](https://github.com/saurabharora90/10xEng/blob/main/provider-sdk/src/server.ts). Provider quota
hints feed the durable database retry schedule. Linear's SDK does not renew the private-app
client-credentials grant, so the coordinator retains that small OAuth and identity-verification policy.
No SDK operation searches historical comments to prevent duplicates. A lost send acknowledgement
may produce another status reply; confirmed IDs are retained for edits. Coding execution and inbound
request deduplication are unchanged by this notification policy.

## GitHub session routing

New sessions atomically save their configured repository and branch assignment. Branches use
`<bot_login without [bot]>/<session-id>`; existing assigned names stay unchanged. Publication
verifies the configured repository and bot author, then saves the PR number. GitHub mentions route
only through the saved repository + PR number → session association, never by parsing a branch.
Missing or conflicting associations fail explicitly.

Replies use the configured App identity, update one status comment per turn, and stay on GitHub (in the
review thread for inline comments). They use the same summaries and verified links as other
providers. GitHub turns do not create Slack or Linear replies.

## Provider delivery and final responses

See `compose.slack.yaml` and `compose.linear.yaml` for settings. Each enabled provider drains
only its committed work in the API process. Database commit signals wake it; saved retry times
and startup/reconnect drains preserve work without history scans or a broker round trip.
Disabling a connector preserves its work until re-enabled. Unexpected faults stop the affected
connector and fail health while other connectors continue. See
[provider_work.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/provider_work.py) and [replies.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/replies.py).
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

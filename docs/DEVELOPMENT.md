# Development and releases

Clone the repository when contributing or producing a custom build.

## Local development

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

For synthetic intake, use [local_driver/events.py](https://github.com/saurabharora90/10xEng/blob/main/local_driver/events.py) to configure the signed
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

Missing infrastructure produces skips. See [tests/run_device_acceptance.sh](https://github.com/saurabharora90/10xEng/blob/main/tests/run_device_acceptance.sh)
for Docker/Pub/Sub acceptance prerequisites. Local tests do not establish provider permissions,
recording bucket access, managed capture permissions or multi-Mac recovery; verify those in your
deployment before expanding access.

## Source references

- [database.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/database.py), [store.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/store.py): scheduling transaction
  boundaries and lease expiry; [live.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/live.py): idle-stream heartbeats and bounded
  permission-check recovery.
- [bootstrap.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/bootstrap.py), [bootstrap-manifest.json](https://github.com/saurabharora90/10xEng/blob/main/bootstrap-manifest.json): packaging,
  profile validation and tool pins.
- [agent_policy.md](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/agent_policy.md): requested agent outcomes;
  [.agents/skills](https://github.com/saurabharora90/10xEng/blob/main/.agents/skills): bundled implementation and native-tool workflows.
- [agent_response.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/agent_response.py): Pydantic final-response model; field descriptions
  guide the agent, `model_json_schema()` supplies the CLI schema and `model_validate()` validates
  the returned structured output;
  [job_results.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/job_results.py): job-scoped artifact publication;
  [task_results.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/task_results.py): shared provider presentation;
  [slack_replies.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/slack_replies.py) and
  [linear_replies.py](https://github.com/saurabharora90/10xEng/blob/main/mobile_dev/linear_replies.py): delivery.

## Continuous integration

The shared CI workflow runs the provider SDK build/tests, Python formatting, linting and type
checks, and the PostgreSQL-backed suite with the official Pub/Sub emulator. A separate matrix
job builds the coordinator image and exercises packaged startup, recovery and sustained runtime
acceptance. Native simulator/audio acceptance remains an explicit Mac-side check. The secret-scanner
configuration keeps the default rules and exempts only literal non-functional mock-token values.

## Packaged validation

Build the candidate and distribution archives, configure a disposable PostgreSQL database and
the official local Pub/Sub emulator, then run the same gate used by PRs and releases:

```bash
./build-image.sh tenxeng:ci
./scripts/package-release.sh /private/tmp/10xeng-dist
export MOBILE_DEV_TEST_DOCKER_IMAGE=tenxeng:ci
export MOBILE_DEV_TEST_WORKER_ARCHIVE=/private/tmp/10xeng-dist/10xeng-worker.tar.gz
export MOBILE_DEV_TEST_SETUP_ARCHIVE=/private/tmp/10xeng-dist/10xeng-setup.tar.gz
# Also set MOBILE_DEV_TEST_DATABASE_URL and MOBILE_DEV_TEST_PUBSUB_EMULATOR.
./scripts/test-packaged.sh
```

The script owns the full sustained acceptance settings. Native input, video, audio, and real
provider permissions still need deployment-side verification.

## Custom worker archives

From a source checkout, configure deployment-owned files outside Git and run:

```bash
uv run python -m mobile_dev.bootstrap package \
  --repository-config /absolute/private/repository-config.json \
  --defaults /absolute/private/bootstrap-defaults.json \
  --output /private/tmp/10XEng-bootstrap.tar.gz
```

This embeds your repository identity and coordinator defaults. Share it through your administration
channel. Public releases use generic examples and never include deployment defaults or credentials.

## Releases

In GitHub, open **Actions → Release → Run workflow**, select `main`, and choose **patch**, **minor**,
or **major**. The first release is `v0.1.0`; later releases increment the highest published stable
version. Git tags are the release version source; editing a workflow or Python package version
is unnecessary. `pyproject.toml` describes the Python environment, not distribution release identity.

Alternatively, push a tag such as `v0.1.0` or `v0.2.0-rc.1`. Prerelease tags publish prereleases.
The workflow resolves the version before building and embeds it with the full source commit in
both the coordinator image and worker archive. Development builds use `development`; generated
`mobile_dev/build-info.json` is ignored by Git. The dashboard and installed worker's `status`
command expose this identity without needing a source checkout.

The Release workflow calls the same CI workflow as pull requests. Both paths build the coordinator
and generic worker/setup archives and test the actual archive. Release publication waits for both
CI jobs, loads the tested image without rebuilding, and publishes:

- `ghcr.io/<owner>/<repository>:<tag>` and its immutable digest in `release.json`.
- `10xeng-worker-<tag>.tar.gz`: worker runtime, installer, native tools and bundled skills.
- `10xeng-setup-<tag>.tar.gz`: setup/operations guides, Compose files and configuration examples.
- `release.json`: version, source commit, coordinator digest and platform.
- `SHA256SUMS`: checksums for both archives and the metadata file.

The image targets Linux amd64; the Mac installer selects Apple Silicon or Intel tools.
Publishing uses the workflow's `GITHUB_TOKEN`, with write permissions only in the publish job.
Release creation stays a draft until all uploads complete. Published releases are never overwritten.
If publication fails, inspect the draft, image and workflow logs before deleting the failed draft/tag
and retrying; do not delete a tag or image used by an existing installation.

On first publication, make the GHCR package public in its package settings and verify an anonymous
pull. GitHub repository visibility does not automatically make a new container package public.
Future versions of that package retain its visibility. This is a one-time maintainer setup step.

Releases publish artifacts; they do not update any running installation. Operators choose when to
upgrade using the [runbook](../RUNBOOK.md#coordinator-updates).

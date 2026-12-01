#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
: "${MOBILE_DEV_TEST_DATABASE_URL:?Set a disposable PostgreSQL URL}"
: "${MOBILE_DEV_TEST_PUBSUB_EMULATOR:?Set the official local Pub/Sub emulator address}"
: "${MOBILE_DEV_TEST_DOCKER_IMAGE:?Set the exact candidate image}"
: "${MOBILE_DEV_TEST_WORKER_ARCHIVE:?Set the generic worker archive path}"
: "${MOBILE_DEV_TEST_SETUP_ARCHIVE:?Set the setup archive path}"
export MOBILE_DEV_TEST_SUSTAINED_SECONDS=180
export MOBILE_DEV_TEST_RESOURCE_BLOCKER_SECONDS=70
export MOBILE_DEV_TEST_RUNTIME_BLOCKER=1
uv run pytest -q tests/test_compose_dispatch.py tests/test_packaged_runtime.py tests/test_release_package.py

#!/bin/bash
# Isolated images; no deployed containers, real keys, env files or databases are mounted.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${MOBILE_DEV_TEST_DATABASE_URL:?Set a disposable PostgreSQL URL reachable from Docker (host.docker.internal for a host port)}"
: "${MOBILE_DEV_TEST_PUBSUB_EMULATOR:?Set an official Pub/Sub emulator address reachable from Docker}"
docker build -t mobile-dev-device-auth:local .
docker build --build-arg BASE_IMAGE=mobile-dev-device-auth:local \
  -t mobile-dev-device-auth-tests:local -f tests/Dockerfile .
# The small synthetic Git workload uses tmpfs so Docker's image disk does
# not trigger the real worker's 10 GiB admission reserve. No app build runs here.
# Repository preparation executes helpers from this mount, so it must allow exec.
mounts=(--mount "type=bind,source=$PWD/tests,target=/app/tests,readonly")
while IFS= read -r source; do
  mounts+=(--mount "type=bind,source=$PWD/$source,target=/app/$source,readonly")
done < <(uv run --no-sync python -c 'from mobile_dev.bootstrap import PACKAGE_PATHS; print("\n".join(PACKAGE_PATHS))')
docker run --rm --network bridge --env MOBILE_DEV_TEST_DATABASE_URL \
  --env MOBILE_DEV_TEST_PUBSUB_EMULATOR --tmpfs /tmp:rw,exec,size=12g,mode=1777 \
  "${mounts[@]}" \
  mobile-dev-device-auth-tests:local uv run --no-sync pytest \
  /app/tests/test_device_identity.py /app/tests/test_device_credentials.py /app/tests/test_device_enrollment.py /app/tests/test_worker_credentials.py /app/tests/test_bootstrap.py /app/tests/test_lifecycle.py \
  /app/tests/test_worker_auth.py /app/tests/test_private_files.py \
  -q -rs \
  -o cache_dir=/tmp/pytest-cache

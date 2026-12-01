#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
output="${1:?Supply an output directory}"
mkdir -p "$output"
output="$(cd "$output" && pwd)"
# Public archives must never inherit deployment-specific enrollment defaults.
test ! -e bootstrap-defaults.json || { echo 'Remove private bootstrap-defaults.json first' >&2; exit 1; }
uv run --no-project python -m scripts.build_metadata \
  --version "${TENXENG_BUILD_VERSION:-development}" --commit "$(git rev-parse HEAD)" \
  --output mobile_dev/build-info.json
uv run python -m mobile_dev.bootstrap package --output "$output/10xeng-worker.tar.gz"
# Only tracked deployment documentation/configuration is distributed.
git ls-files -z -- README.md RUNBOOK.md docs 'compose*.yaml' '.env.*.example' \
  repository-config.json bootstrap-defaults.example.json worker-profile.example.json \
  | COPYFILE_DISABLE=1 tar --null -T - -czf "$output/10xeng-setup.tar.gz"
cp mobile_dev/build-info.json "$output/build-info.json"

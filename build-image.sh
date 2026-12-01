#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 || -z "$1" || "$1" == -* ]]; then
  echo "Usage: $0 IMAGE_TAG (builds and loads linux/amd64 for Cloud Run)" >&2
  exit 2
fi

source_dir="$(cd "$(dirname "$0")" && pwd)"
cd "$source_dir"
commit="$(git rev-parse HEAD)"
version="${TENXENG_BUILD_VERSION:-development}"
uv run --no-project python -m scripts.build_metadata --version "$version" --commit "$commit" \
  --output mobile_dev/build-info.json
exec docker buildx build --platform linux/amd64 --load --tag "$1" \
  --label "org.opencontainers.image.version=$version" \
  --label "org.opencontainers.image.revision=$commit" "$source_dir"

#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ "$RELEASE_EVENT" == push && "$RELEASE_REF" == refs/tags/* ]]; then
  uv run --no-project python scripts/release_version.py --tag "${RELEASE_REF#refs/tags/}"
elif [[ "$RELEASE_EVENT" == workflow_dispatch && "$RELEASE_REF" == refs/heads/main ]]; then
  releases="$(gh release list --repo "$GITHUB_REPOSITORY" --exclude-drafts --exclude-pre-releases --limit 1000 --json tagName)"
  printf '%s' "$releases" | uv run --no-project python scripts/release_version.py --bump "$RELEASE_BUMP"
else
  echo 'Run releases from main, or push a version tag.' >&2
  exit 1
fi

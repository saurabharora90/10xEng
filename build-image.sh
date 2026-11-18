#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 || -z "$1" || "$1" == -* ]]; then
  echo "Usage: $0 IMAGE_TAG (builds and loads linux/amd64 for Cloud Run)" >&2
  exit 2
fi

source_dir="$(cd "$(dirname "$0")" && pwd)"
exec docker buildx build --platform linux/amd64 --load --tag "$1" "$source_dir"

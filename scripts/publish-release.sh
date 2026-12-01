#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
output="${1:?Supply the tested artifact directory}"
: "${GITHUB_REPOSITORY:?}" "${GITHUB_SHA:?}" "${GH_TOKEN:?}"
test "$(cat "$output/source-commit.txt")" = "$GITHUB_SHA"
if [[ "$RELEASE_EVENT" == push && "$RELEASE_REF" == refs/tags/* ]]; then
  tag="$(uv run --no-project python scripts/release_version.py --tag "${RELEASE_REF#refs/tags/}")"
  test "$(git rev-parse "$tag^{commit}")" = "$GITHUB_SHA"
  verify_tag=1
elif [[ "$RELEASE_EVENT" == workflow_dispatch && "$RELEASE_REF" == refs/heads/main ]]; then
  gh release list --repo "$GITHUB_REPOSITORY" --exclude-drafts --exclude-pre-releases \
    --limit 1000 --json tagName > "$output/releases.json"
  tag="$(uv run --no-project python scripts/release_version.py --bump "$RELEASE_BUMP" < "$output/releases.json")"
  # Do not attach a new release to an unpublished tag from a previous attempt.
  existing="$(git ls-remote --tags origin "refs/tags/$tag")"
  test -z "$existing"
  verify_tag=0
else
  echo 'Run releases from main, or push a version tag.' >&2
  exit 1
fi
repository="$(printf '%s' "$GITHUB_REPOSITORY" | tr '[:upper:]' '[:lower:]')"
image="ghcr.io/$repository:$tag"
gzip -dc "$output/coordinator-image.tar.gz" | docker image load
test "$(docker image inspect tenxeng:ci --format '{{.Id}}')" = "$(cat "$output/coordinator-image-id.txt")"
mv "$output/10xeng-worker.tar.gz" "$output/10xeng-worker-$tag.tar.gz"
mv "$output/10xeng-setup.tar.gz" "$output/10xeng-setup-$tag.tar.gz"
cat > "$output/notes.md" <<EOF
Coordinator: \`$image\` (Linux amd64).

Download the worker archive for Macs and the setup archive for configuration examples and guides.
Verify SHA256SUMS before extracting. Configure your own repository, coordinator URL and credentials.
The worker installer supports Apple Silicon and Intel Macs; Xcode and interactive permission
approval are required. See the setup guide in the setup archive.
EOF
release_options=(--repo "$GITHUB_REPOSITORY" --target "$GITHUB_SHA" --draft --title "$tag")
[[ "$verify_tag" != 1 ]] || release_options+=(--verify-tag)
[[ "$tag" != *-* ]] || release_options+=(--prerelease --latest=false)
# Remain a draft until the image and every download are available. Existing releases fail closed.
gh release create "$tag" --notes-file "$output/notes.md" "${release_options[@]}"
printf '%s' "$GH_TOKEN" | docker login ghcr.io --username "${GITHUB_REPOSITORY%%/*}" --password-stdin
docker image tag tenxeng:ci "$image"
docker image push "$image"
digest="$(docker image inspect "$image" --format '{{range .RepoDigests}}{{println .}}{{end}}' \
  | awk -v prefix="${image%:*}@sha256:" 'index($0,prefix)==1 {print; exit}')"
test -n "$digest"
jq -n --arg version "$tag" --arg commit "$GITHUB_SHA" --arg image "$digest" \
  '{version:$version,commit:$commit,coordinator_image:$image,platform:"linux/amd64"}' > "$output/release.json"
(
  cd "$output"
  shasum -a 256 "10xeng-worker-$tag.tar.gz" "10xeng-setup-$tag.tar.gz" release.json > SHA256SUMS
)
gh release upload "$tag" --repo "$GITHUB_REPOSITORY" \
  "$output/10xeng-worker-$tag.tar.gz" "$output/10xeng-setup-$tag.tar.gz" \
  "$output/release.json" "$output/SHA256SUMS"
gh release edit "$tag" --repo "$GITHUB_REPOSITORY" --draft=false

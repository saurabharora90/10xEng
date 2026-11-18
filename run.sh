#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
compose() {
  local args=(--env-file .env)
  [[ ! -f .env.github ]] || args+=(--env-file .env.github)
  [[ ! -f .env.claude ]] || args+=(--env-file .env.claude)
  [[ ! -f .env.slack ]] || args+=(--env-file .env.slack)
  [[ ! -f .env.slack-replies ]] || args+=(--env-file .env.slack-replies)
  [[ ! -f .env.linear ]] || args+=(--env-file .env.linear)
  [[ ! -f .env.linear-replies ]] || args+=(--env-file .env.linear-replies)
  [[ ! -f .env.cloud-reads ]] || args+=(--env-file .env.cloud-reads)
  [[ ! -f .env.google ]] || args+=(--env-file .env.google)
  args+=(-f compose.yaml)
  [[ ! -f .env.github ]] || args+=(-f compose.github.yaml)
  [[ ! -f .env.claude ]] || args+=(-f compose.claude.yaml)
  [[ ! -f .env.slack ]] || args+=(-f compose.slack.yaml)
  [[ ! -f .env.slack-replies ]] || args+=(-f compose.slack-replies.yaml)
  [[ ! -f .env.linear ]] || args+=(-f compose.linear.yaml)
  [[ ! -f .env.linear-replies ]] || args+=(-f compose.linear-replies.yaml)
  [[ ! -f .env.cloud-reads ]] || args+=(-f compose.cloud-reads.yaml)
  [[ ! -f .env.tunnel ]] || args+=(-f compose.tunnel.yaml)
  [[ ! -f .env.google ]] || args+=(-f compose.google.yaml)
  docker compose "${args[@]}" "$@"
}
case "${1:-help}" in
  setup)
    uv sync --frozen
    if [[ ! -f .env ]]; then
      uv run python - <<'PY'
import pathlib
import secrets
path = pathlib.Path('.env')
path.write_text('MOBILE_DEV_UI_TOKEN=' + secrets.token_urlsafe(32) + '\n')
path.chmod(0o600)
PY
    fi
    echo 'Configure the coordinator job topic/subscription and enroll each Mac before starting.'
    ;;
  up) compose up --build -d ;;
  down) compose down ;;
  github-check) compose exec -T service uv run --no-sync python -m mobile_dev.github_app ;;
  tunnel-up)
    # Explicit opt-in: exposes the token-authenticated coordinator through Cloudflare.
    touch .env.tunnel
    compose up --build -d
    ;;
  tunnel-url)
    compose logs --no-color tunnel 2>&1 | \
      sed -nE 's/.*(https:\/\/[a-z0-9-]+\.trycloudflare\.com).*/\1/p' | tail -1
    ;;
  tunnel-down)
    if [[ -f .env.tunnel ]]; then
      compose stop tunnel
      compose rm -f tunnel
      rm .env.tunnel
      compose up -d service
    fi
    ;;
  token) sed -n 's/^MOBILE_DEV_UI_TOKEN=//p' .env ;;
  tools)
    npm ci --prefix native --ignore-scripts --no-audit --no-fund
    bash native/build-audio.sh
    mkdir -p .state/tools/axe
    archive="$(mktemp -t mobile-dev-axe.XXXXXX)"
    trap 'rm -f "$archive"' EXIT
    curl --fail --location --silent --show-error \
      https://github.com/cameroncooke/AXe/releases/download/v1.8.0/AXe-macOS-v1.8.0-universal.tar.gz \
      -o "$archive"
    digest="$(shasum -a 256 "$archive" | cut -d ' ' -f 1)"
    [[ "$digest" == 7b76340b72e90d0f211bc7c4636f15009076eff07acef2f2b632b175debd8834 ]] || {
      echo 'AXe checksum mismatch' >&2; exit 1;
    }
    tar -xzf "$archive" -C .state/tools/axe
    .state/tools/axe/axe --version
    ;;
  worker)
    if [[ -f .env ]]; then
      # Load only literal worker settings; never execute coordinator configuration.
      while IFS= read -r setting || [[ -n "$setting" ]]; do
        case "$setting" in
          MOBILE_DEV_WORKER_TOKEN_FILE=*)
            [[ -n "${MOBILE_DEV_WORKER_TOKEN_FILE:-}" ]] || export "$setting" ;;
          MOBILE_DEV_WORKER_NAME=*)
            [[ -n "${MOBILE_DEV_WORKER_NAME:-}" ]] || export "$setting" ;;
          MOBILE_DEV_RENDER_ACTIVITY_FILE=*|MOBILE_DEV_RENDER_MAX_AGE_SECONDS=*|MOBILE_DEV_MIN_AVAILABLE_MEMORY_GIB=*)
            admission_setting_name="${setting%%=*}"
            [[ -n "${!admission_setting_name:-}" ]] || export "$setting" ;;
          MOBILE_DEV_REPO=*)
            [[ -n "${MOBILE_DEV_REPO:-}" ]] || export "$setting" ;;
          MOBILE_DEV_REPOSITORY_ENVIRONMENT=*)
            [[ -n "${MOBILE_DEV_REPOSITORY_ENVIRONMENT:-}" ]] || export "$setting" ;;
          MOBILE_DEV_REPOSITORY_SETUP=*)
            [[ -n "${MOBILE_DEV_REPOSITORY_SETUP:-}" ]] || export "$setting" ;;

        esac
      done < .env
    fi
    unset MOBILE_DEV_UI_TOKEN MOBILE_DEV_GITHUB_KEY_PATH MOBILE_DEV_GITHUB_KEY_FILE
    unset MOBILE_DEV_CLAUDE_TOKEN_PATH MOBILE_DEV_CLAUDE_TOKEN_FILE
    if [[ -x .state/tools/axe/axe ]]; then
      export XCODEBUILDMCP_AXE_PATH="$PWD/.state/tools/axe/axe"
    fi
    shift
    export PATH="$PWD:$PATH"
    exec uv run --frozen python -m mobile_dev.worker \
      --repo "${MOBILE_DEV_REPO:-$(git rev-parse --show-toplevel)}" "$@"
    ;;
  test) uv run --frozen pytest ;;
  *) echo 'Usage: ./run.sh {setup|tools|up|down|token|worker|test|github-check|tunnel-up|tunnel-url|tunnel-down}' ;;
esac

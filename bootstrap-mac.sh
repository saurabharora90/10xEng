#!/bin/bash
set -euo pipefail
umask 077
bootstrap_source="$(cd "$(dirname "$0")" && pwd -P)"
bootstrap_root="$HOME/10XEng"
if [[ ! -e "$bootstrap_root" && -f "$HOME/mobile-dev/.mobile-dev-bootstrap" ]]; then
  bootstrap_root="$HOME/mobile-dev"
fi
bootstrap_args=()
bootstrap_repair=0
while (( $# )); do
  case "$1" in
    --root) [[ $# -ge 2 ]] || { echo '--root requires a path' >&2; exit 2; }; bootstrap_root="$2"; shift 2 ;;
    --repair-tools) bootstrap_repair=1; bootstrap_args+=("$1"); shift ;;
    -h|--help)
      echo 'Usage: bootstrap-mac.sh [--root PATH] install [--config FILE] [--enrollment-file TICKET] [--no-start]'
      echo 'Install Xcode and complete its first-launch setup. Omit --config to pair through /admin and install worker tools and a compatible simulator.'
      echo '       bootstrap-mac.sh [--root PATH] {status|start|stop|rollback}'
      exit 0 ;;
    *) bootstrap_args+=("$1"); shift ;;
  esac
done
(( ${#bootstrap_args[@]} )) || { echo 'Supply install, status, start, stop, rollback. See --help.' >&2; exit 2; }
[[ "$(uname -s)" == Darwin ]] || { echo 'This installer requires macOS.' >&2; exit 1; }
[[ "$(id -u)" != 0 ]] || { echo 'Run as the logged-in Mac user, without sudo.' >&2; exit 1; }
[[ ! -L "$bootstrap_root" ]] || { echo 'Installation root cannot be a symlink.' >&2; exit 1; }
mkdir -p "$bootstrap_root"
bootstrap_root="$(cd "$bootstrap_root" && pwd -P)"
[[ "$bootstrap_root" != "$HOME" && "$bootstrap_root" != / ]] || { echo 'Choose a dedicated installation directory.' >&2; exit 1; }
[[ "$(stat -f %u "$bootstrap_root")" == "$(id -u)" ]] || { echo 'Installation root must be owned by you.' >&2; exit 1; }
bootstrap_parent="$bootstrap_root"
while [[ "$bootstrap_parent" != / ]]; do
  [[ ! -e "$bootstrap_parent/.git" ]] || { echo 'Install outside source checkouts.' >&2; exit 1; }
  bootstrap_parent="$(dirname "$bootstrap_parent")"
done
if [[ ! -f "$bootstrap_root/.mobile-dev-bootstrap" ]]; then
  [[ -z "$(ls -A "$bootstrap_root")" ]] || { echo 'Existing directory is not managed by this bootstrap. Choose an empty directory.' >&2; exit 1; }
  chmod 700 "$bootstrap_root"
  printf '%s\n' mobile-dev-bootstrap-v1 > "$bootstrap_root/.mobile-dev-bootstrap"
fi
[[ "$(cat "$bootstrap_root/.mobile-dev-bootstrap")" == mobile-dev-bootstrap-v1 ]] || { echo 'Unrecognized installation marker.' >&2; exit 1; }
[[ "$(stat -f %Lp "$bootstrap_root")" == 700 ]] || { echo 'Installation root must be mode 0700.' >&2; exit 1; }
bootstrap_arch="$(uname -m)"
if [[ "$(/usr/sbin/sysctl -n hw.optional.arm64 2>/dev/null || true)" == 1 ]]; then bootstrap_arch=arm64; fi
case "$bootstrap_arch" in arm64|x86_64) ;; *) echo 'Unsupported Mac architecture.' >&2; exit 1 ;; esac
bootstrap_manifest="$bootstrap_source/bootstrap-manifest.json"
bootstrap_uv_version="$(/usr/bin/plutil -extract uv.version raw -o - "$bootstrap_manifest")"
bootstrap_uv_asset="$(/usr/bin/plutil -extract "uv.targets.$bootstrap_arch.asset" raw -o - "$bootstrap_manifest")"
bootstrap_uv_sha="$(/usr/bin/plutil -extract "uv.targets.$bootstrap_arch.sha256" raw -o - "$bootstrap_manifest")"
[[ "$bootstrap_uv_sha" =~ ^[a-f0-9]{64}$ && "$bootstrap_uv_version" =~ ^[0-9.]+$ ]] || exit 1
bootstrap_uv_dir="$bootstrap_root/tools/uv-$bootstrap_uv_version-$bootstrap_arch-${bootstrap_uv_sha:0:12}"
mkdir -p "$bootstrap_uv_dir" "$bootstrap_root/caches/uv" "$bootstrap_root/tools/python"
bootstrap_uv="$bootstrap_uv_dir/uv"
if [[ "$bootstrap_repair" == 1 || ! -x "$bootstrap_uv" ]] || [[ "$("$bootstrap_uv" --version)" != "uv $bootstrap_uv_version "* ]]; then
  bootstrap_stage="$(mktemp -d "$bootstrap_root/.uv-install.XXXXXX")"
  trap 'rm -rf "$bootstrap_stage"' EXIT
  curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
    "https://github.com/astral-sh/uv/releases/download/$bootstrap_uv_version/$bootstrap_uv_asset" \
    -o "$bootstrap_stage/uv.tar.gz"
  [[ "$(shasum -a 256 "$bootstrap_stage/uv.tar.gz" | cut -d ' ' -f 1)" == "$bootstrap_uv_sha" ]] || { echo 'uv checksum mismatch.' >&2; exit 1; }
  tar -xzf "$bootstrap_stage/uv.tar.gz" -C "$bootstrap_stage" --strip-components 1
  mv -f "$bootstrap_stage/uv" "$bootstrap_uv_dir/uv"
  mv -f "$bootstrap_stage/uvx" "$bootstrap_uv_dir/uvx"
fi
export UV_CACHE_DIR="$bootstrap_root/caches/uv"
export UV_PYTHON_INSTALL_DIR="$bootstrap_root/tools/python"
export UV_PROJECT_ENVIRONMENT="$bootstrap_root/tools/bootstrap-venv"
bootstrap_python="$(/usr/bin/plutil -extract python raw -o - "$bootstrap_manifest")"
cd "$bootstrap_source"
env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin TMPDIR="${TMPDIR:-/tmp}" \
  UV_CACHE_DIR="$UV_CACHE_DIR" UV_PYTHON_INSTALL_DIR="$UV_PYTHON_INSTALL_DIR" \
  UV_PROJECT_ENVIRONMENT="$UV_PROJECT_ENVIRONMENT" \
  "$bootstrap_uv" run --frozen --no-dev --python "$bootstrap_python" python -m mobile_dev.bootstrap \
  --root "$bootstrap_root" --uv "$bootstrap_uv" "${bootstrap_args[@]}"

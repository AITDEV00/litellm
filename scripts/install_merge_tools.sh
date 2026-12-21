#!/usr/bin/env bash
set -euo pipefail

# Pinned merge-gate complements. weave (primary driver) is installed by
# scripts/install_weave.sh; these are the binary and Python checks used around
# it. Archives are downloaded to files and verified by pinned SHA-256 before
# extraction. Python tools are resolved by uv at an exact version.

INSTALL_DIR="${MERGE_TOOLS_INSTALL_DIR:-$HOME/.local/bin}"
mkdir -p "$INSTALL_DIR"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

OASDIFF_VERSION="1.46.0"
MERGIRAF_VERSION="0.20.0"

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    oasdiff_arch="linux_amd64"
    oasdiff_sha="f426537c8798109d096d2b72e63b02bfcc1de03f3b732c215032b872f76b39c9"
    mergiraf_asset="mergiraf_x86_64-unknown-linux-gnu.tar.gz"
    mergiraf_sha="4341127da8d1da29eced669fbacc1e5d6e530115098de0b82cc9dc551a1acf37"
    ;;
  Linux-aarch64|Linux-arm64)
    oasdiff_arch="linux_arm64"
    oasdiff_sha="10b4eaab5e1f43021a9963b9087710b0603c430cb14b24c5897568cffce275a9"
    echo "Mergiraf binary install is only pinned for x86_64 Linux; install it manually for arm64" >&2
    mergiraf_asset=""
    mergiraf_sha=""
    ;;
  *)
    echo "unsupported platform for pinned merge tools: $(uname -s)-$(uname -m)" >&2
    exit 1
    ;;
esac

fetch_verify() {
  local url="$1" destination="$2" expected="$3"
  curl -fsSL --retry 3 --max-time 120 "$url" -o "$destination"
  echo "$expected  $destination" | sha256sum -c -
}

oasdiff_url="https://github.com/oasdiff/oasdiff/releases/download/v${OASDIFF_VERSION}/oasdiff_${OASDIFF_VERSION}_${oasdiff_arch}.tar.gz"
fetch_verify "$oasdiff_url" "$tmp/oasdiff.tar.gz" "$oasdiff_sha"
tar -xzf "$tmp/oasdiff.tar.gz" -C "$tmp" oasdiff
install -m 0755 "$tmp/oasdiff" "$INSTALL_DIR/oasdiff"

if [[ -n "$mergiraf_asset" ]]; then
  mergiraf_url="https://codeberg.org/mergiraf/mergiraf/releases/download/v${MERGIRAF_VERSION}/${mergiraf_asset}"
  fetch_verify "$mergiraf_url" "$tmp/mergiraf.tar.gz" "$mergiraf_sha"
  tar -xzf "$tmp/mergiraf.tar.gz" -C "$tmp" mergiraf
  install -m 0755 "$tmp/mergiraf" "$INSTALL_DIR/mergiraf"
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required for deptry and schemathesis; install uv first" >&2
  exit 1
fi
uv tool install --force "deptry==0.25.1"
uv tool install --force "schemathesis==4.36.4"

echo "Installed oasdiff ${OASDIFF_VERSION}, Mergiraf ${MERGIRAF_VERSION}, deptry 0.25.1, schemathesis 4.36.4 into $INSTALL_DIR"

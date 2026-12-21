#!/usr/bin/env bash
set -euo pipefail

VERSION="v0.7.1"
INSTALL_DIR="${WEAVE_INSTALL_DIR:-${HOME}/.local/bin}"

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    TARGET="x86_64-unknown-linux-gnu"
    CLI_SHA256="5c011163c497a969a5a042af3fc64602fdb2c09198f872d86522de9ec8ad96b1"
    DRIVER_SHA256="cab92e62f673212850f5089031c59d381d5bfb3d89d7bfb491647cd3f9fbcd19"
    ;;
  Linux-aarch64)
    TARGET="aarch64-unknown-linux-gnu"
    CLI_SHA256="cb85f4afdbb2c3610eb4b7d07165ad09951e710c9d316cdff42c8b5733abda0a"
    DRIVER_SHA256="7d78017704c407941727e61870fa5adacc99c7388d2e74ddb25a4d908c4d247e"
    ;;
  Darwin-x86_64)
    TARGET="x86_64-apple-darwin"
    CLI_SHA256="9120595c017076b1b6c927ac73a1dcf41fd3e7ffcae95fbe7c828c1dea8e213a"
    DRIVER_SHA256="efaa0f3e417a95aaafc7548a40ba8d0b84c5c98802d15ef8e4a330a2878cf157"
    ;;
  Darwin-arm64)
    TARGET="aarch64-apple-darwin"
    CLI_SHA256="4f559d97ebbb0736c559e122aec7488f47fafa4052a9a7102fa5c70620f9aa6a"
    DRIVER_SHA256="7fb6ca5b733b5934decee5430524065ddcb37c027371fa48dd00454dbf8af478"
    ;;
  *)
    echo "unsupported platform: $(uname -s)-$(uname -m)" >&2
    exit 1
    ;;
esac

TMPDIR="$(mktemp -d)"
trap 'rm -rf "$TMPDIR"' EXIT

download_and_verify() {
  local url="$1"
  local destination="$2"
  local checksum="$3"
  curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --output "$destination" "$url"
  printf '%s  %s\n' "$checksum" "$destination" | sha256sum -c -
}

BASE_URL="https://github.com/Ataraxy-Labs/weave/releases/download/${VERSION}"
download_and_verify "${BASE_URL}/weave-cli-${TARGET}.tar.gz" "${TMPDIR}/weave-cli.tar.gz" "${CLI_SHA256}"
download_and_verify "${BASE_URL}/weave-driver-${TARGET}.tar.gz" "${TMPDIR}/weave-driver.tar.gz" "${DRIVER_SHA256}"

mkdir -p "${TMPDIR}/cli" "${TMPDIR}/driver"
tar -xzf "${TMPDIR}/weave-cli.tar.gz" -C "${TMPDIR}/cli"
tar -xzf "${TMPDIR}/weave-driver.tar.gz" -C "${TMPDIR}/driver"

install -d "${INSTALL_DIR}"
install -m 0755 "${TMPDIR}/cli/weave" "${INSTALL_DIR}/weave"
install -m 0755 "${TMPDIR}/driver/weave-driver" "${INSTALL_DIR}/weave-driver"

echo "Installed ${VERSION} into ${INSTALL_DIR}"
echo "Add ${INSTALL_DIR} to PATH, then run: weave setup"

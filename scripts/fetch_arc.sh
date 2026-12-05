#!/usr/bin/env bash
# Fetch the prebuilt arc-harness rc-1 Linux binary (ArcMate) into vendor/arc/ (or $1).
# Source: github.com/sabarisv15/arc-harness draft release rc-1-79274b0 (needs `gh` auth while the release is a draft),
# or build it yourself: git clone -b arc/rc-1 https://github.com/sabarisv15/arc-harness && cd harness && cargo build --release
set -euo pipefail
DEST="${1:-$(cd "$(dirname "$0")/.." && pwd)/vendor/arc}"
TAG="${ARC_RELEASE_TAG:-rc-1-79274b0}"
mkdir -p "$DEST"; tmp="$(mktemp -d)"
gh release download "$TAG" -R sabarisv15/arc-harness -p 'arc-rc1-linux-x64.tar.gz' -D "$tmp"
tar xzf "$tmp/arc-rc1-linux-x64.tar.gz" -C "$tmp"
cp -a "$tmp/arc-rc1-linux-x64/." "$DEST/"
rm -rf "$tmp"
"$DEST/arc-rc1" --version

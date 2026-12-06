#!/usr/bin/env bash
# Fetch the prebuilt arc-harness (ArcMate) Linux binary bundle into vendor/arc/ (or $1). Public release, no auth.
# Default: rc-2 (commit 4929fb1) from github.com/sabarisv15/arc-harness. Or build it yourself:
#   git clone https://github.com/sabarisv15/arc-harness && cd arc-harness/harness && cargo build --release
# Layout after fetch: $DEST/arc-harness (binary), $DEST/arc-rc1 -> arc-harness (name the image/env expect),
# $DEST/harness/{arcmate,skills}, $DEST/skills -> harness/skills (ARCNAVE_ROOT=$DEST finds the harness skills).
set -euo pipefail
DEST="${1:-$(cd "$(dirname "$0")/.." && pwd)/vendor/arc}"
URL="${ARC_RELEASE_URL:-https://github.com/sabarisv15/arc-harness/releases/download/teammates-ui-b140bb9/arc-harness-linux-x86_64.tar.gz}"
mkdir -p "$DEST"; tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
curl -fsSL --retry 3 -o "$tmp/arc.tgz" "$URL"
tar xzf "$tmp/arc.tgz" -C "$tmp"
src="$(find "$tmp" -maxdepth 2 -type f -name arc-harness -perm -u+x | head -1)"
[ -n "$src" ] || { echo "arc-harness binary not found in $URL" >&2; exit 1; }
cp -a "$(dirname "$src")/." "$DEST/"
ln -sfn arc-harness "$DEST/arc-rc1"
[ -e "$DEST/skills" ] || ln -sfn harness/skills "$DEST/skills"
"$DEST/arc-rc1" --version

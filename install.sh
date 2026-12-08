#!/bin/sh
# Installs the private runtime of the servers in this folder (cad-eye, cad-hand or both) into
# ./runtime: portable Python, Python packages, CADCraft and CJK fonts. Nothing is written outside
# this folder.
#
#   ./install.sh            install or update
#   ./install.sh --force    re-download and re-extract everything
set -eu

ROOT=$(cd "$(dirname "$0")" && pwd)
RUNTIME="$ROOT/runtime"
DOWNLOADS="$RUNTIME/downloads"
LOCK="$ROOT/runtime.lock.json"
FORCE=""
[ "${1:-}" = "--force" ] && FORCE="--force"

case "$(uname -s)" in
  Linux) os=linux ;;
  Darwin) os=macos ;;
  *) echo "Unsupported OS: $(uname -s) (use install.ps1 on Windows)" >&2; exit 1 ;;
esac
case "$(uname -m)" in
  x86_64|amd64) arch=x64 ;;
  aarch64|arm64) arch=arm64 ;;
  *) echo "Unsupported CPU: $(uname -m)" >&2; exit 1 ;;
esac
PLATFORM="$os-$arch"

# The servers this folder holds: one, cad-eye or cad-hand (cad-eye-mcp and cad-hand-mcp keep
# this installer the same).
HAS_EYE=""; HAS_HAND=""
[ -f "$ROOT/src/cad_eye_mcp/__init__.py" ] && HAS_EYE=1
[ -f "$ROOT/src/cad_hand/__init__.py" ] && HAS_HAND=1
if [ -z "$HAS_EYE$HAS_HAND" ]; then
  echo "No server in $ROOT/src: download cad-eye or cad-hand again" >&2; exit 1
fi

# Read python.assets.<platform>.<field> from the lock file without needing jq or Python.
lock_field() {
  awk -v plat="\"$PLATFORM\": {" -v field="\"$1\": \"" '
    /"python": \{/ { in_py = 1 }
    in_py && index($0, plat) { in_plat = 1 }
    in_plat && index($0, field) {
      s = substr($0, index($0, field) + length(field)); sub(/".*/, "", s); print s; exit
    }' "$LOCK"
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

PY="$RUNTIME/python/bin/python3"
PY_VERSION=$(awk -F'"' '/"python": \{/ { getline; print $4; exit }' "$LOCK")
if [ -n "$FORCE" ] || [ ! -f "$RUNTIME/python/.version-$PY_VERSION" ]; then
  echo "==> Python $PY_VERSION ($PLATFORM)"
  url=$(lock_field url)
  sha=$(lock_field sha256)
  [ -n "$url" ] && [ -n "$sha" ] || { echo "No Python build pinned for $PLATFORM" >&2; exit 1; }
  mkdir -p "$DOWNLOADS"
  archive="$DOWNLOADS/python-$PY_VERSION-$PLATFORM.tar.gz"
  if [ ! -f "$archive" ] || [ "$(sha256_of "$archive")" != "$sha" ]; then
    echo "    downloading $(basename "$archive")"
    curl -fsSL "$url" -o "$archive"
  fi
  actual=$(sha256_of "$archive")
  if [ "$actual" != "$sha" ]; then
    mv "$archive" "$archive.bad"
    echo "SHA-256 mismatch for Python: expected $sha, got $actual (kept as $archive.bad)" >&2
    exit 1
  fi
  # another version (or a forced reinstall) replaces the whole folder: packages built for the
  # old interpreter must not stay behind. The old one goes to Delete/ for a person to delete.
  if [ -d "$RUNTIME/python" ]; then
    was=""
    for m in "$RUNTIME"/python/.version-*; do [ -e "$m" ] && was=${m##*/.version-}; done
    mkdir -p "$ROOT/Delete"
    mv "$RUNTIME/python" "$ROOT/Delete/runtime-python-$was-$(date +%Y%m%d-%H%M%S)"
    echo "    the previous Python was moved to $ROOT/Delete"
  fi
  tar -xzf "$archive" -C "$RUNTIME"
  touch "$RUNTIME/python/.version-$PY_VERSION"
fi

"$PY" -I "$ROOT/scripts/install_runtime.py" $FORCE

echo
them=it
[ -n "$HAS_EYE" ] && [ -n "$HAS_HAND" ] && them=them
echo "Installed. Register $them with your MCP client, for example:"
[ -n "$HAS_EYE" ] && echo "  claude mcp add cad-eye -- \"$ROOT/cad-eye-mcp\"      # the viewer: looks at DXF, DWG and Gerber files, never changes them"
[ -n "$HAS_HAND" ] && echo "  claude mcp add cad-hand -- \"$ROOT/cad-hand-mcp\"    # the editor: creates and edits DXF drawings, keeping every version"
echo "or add to your client's JSON config:"
entries=""
[ -n "$HAS_EYE" ] && entries="\"cad-eye\": { \"command\": \"$ROOT/cad-eye-mcp\" }"
[ -n "$HAS_HAND" ] && entries="${entries:+$entries, }\"cad-hand\": { \"command\": \"$ROOT/cad-hand-mcp\" }"
echo "  { \"mcpServers\": { $entries } }"
echo
if [ -n "$HAS_EYE" ] && [ -n "$HAS_HAND" ]; then
  echo "Each works on its own; with both enabled in one client they find each other by themselves."
elif [ -n "$HAS_EYE" ]; then
  echo "cad-eye works on its own. If you also install cad-hand (to create and edit drawings: https://github.com/trajis-tech/cad-hand-mcp) and enable both in one client, they find each other by themselves."
else
  echo "cad-hand works on its own. If you also install cad-eye (to look at drawings and compare revisions: https://github.com/trajis-tech/cad-eye-mcp) and enable both in one client, they find each other by themselves."
fi

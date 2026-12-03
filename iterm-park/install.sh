#!/bin/sh
# Symlink park and unpark into a bin directory (default ~/.local/bin).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
bin=${1:-"$HOME/.local/bin"}
command -v uv >/dev/null 2>&1 || { echo "install.sh: uv is required (https://docs.astral.sh/uv/)" >&2; exit 1; }
mkdir -p "$bin"
ln -sf "$here/park.py" "$bin/park"
ln -sf "$here/park.py" "$bin/unpark"
echo "Linked park and unpark into $bin"
case ":$PATH:" in *":$bin:"*) ;; *) echo "Note: $bin is not on your PATH" ;; esac

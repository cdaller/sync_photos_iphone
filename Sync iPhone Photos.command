#!/bin/zsh
# Double-click in Finder to open the iPhone Photo Sync window.
cd "${0:A:h}"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v uv >/dev/null; then
    echo "The program 'uv' is needed. Install it from https://docs.astral.sh/uv/"
    read -k1 "?Press any key to close."
    exit 1
fi
exec uv run --script sync_photos_gui.py

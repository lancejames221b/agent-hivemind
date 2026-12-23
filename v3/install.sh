#!/bin/sh
# Install HaiveMind from this checkout. With a server address, also pair this machine with that server.
#   sh install.sh https://box.example.ts.net [--machine NAME] [--agent hermes]...
#   sh install.sh                              (on the server itself)
# It installs this folder, never a package name: "haivemind" on PyPI may not be ours.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
find_it() {
    command -v haivemind 2>/dev/null && return
    for d in "$(uv tool dir --bin 2>/dev/null || true)" "$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || true)" "$HOME/.local/bin"; do
        if [ -n "$d" ] && [ -x "$d/haivemind" ]; then echo "$d/haivemind"; return; fi
    done
    return 1
}
if ! bin=$(find_it); then
    if command -v uv >/dev/null 2>&1; then uv tool install "$here"
    elif command -v pipx >/dev/null 2>&1; then pipx install "$here"
    else echo "install uv or pipx first, then run this again" >&2; exit 1; fi
    bin=$(find_it) || { echo "installed, but the haivemind command was not found" >&2; exit 1; }
elif ! "$bin" join --help >/dev/null 2>&1; then
    echo "$bin is an older HaiveMind without 'join'. Upgrade it, then run this again." >&2; exit 1
fi
if command -v haivemind >/dev/null 2>&1; then cmd=haivemind; else
    if command -v uv >/dev/null 2>&1; then uv tool update-shell || true
    elif command -v pipx >/dev/null 2>&1; then pipx ensurepath || true; fi
    cmd=$bin
    echo "haivemind is not on PATH in this shell. Open a new terminal, or run it as $bin"
fi
if [ $# -gt 0 ]; then exec "$bin" join "$@"; fi
echo "Installed: $bin"
echo "On the server:          $cmd init"
echo "On every other machine: $cmd join https://your-server"

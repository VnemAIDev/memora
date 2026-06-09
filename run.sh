#!/usr/bin/env bash
# Launcher for the claude-memory MCP server.
# Activates the local venv and execs the server over stdio.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$HERE/.venv/bin/activate"
exec python "$HERE/server.py"

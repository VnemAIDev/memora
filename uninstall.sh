#!/usr/bin/env bash
# Memora — clean uninstall.
# Removes the MCP registration, the Memory Protocol section from CLAUDE.md,
# and the install directory. Leaves your DB intact unless you pass --purge.
#
# Usage:
#   ./uninstall.sh             # remove install dir but keep your graph.db backup
#   ./uninstall.sh --purge     # remove everything including graph.db

set -euo pipefail

INSTALL_ROOT="${HOME}/.claude-memory"
CLAUDE_MD="${HOME}/.claude/CLAUDE.md"
PROTOCOL_BEGIN="<!-- MEMORA PROTOCOL START -->"
PROTOCOL_END="<!-- MEMORA PROTOCOL END -->"

PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

say() { printf '\033[1;34m▸\033[0m %s\n' "$*"; }
ok()  { printf '\033[1;32m✓\033[0m %s\n' "$*"; }

# 1) Unregister MCP server (best-effort)
if command -v claude >/dev/null 2>&1; then
    say "Unregistering memory MCP server..."
    claude mcp remove memory --scope user 2>/dev/null || true
    ok "MCP unregistered (if it was registered)"
fi

# 2) Strip the protocol block from CLAUDE.md
if [ -f "${CLAUDE_MD}" ] && grep -qF "${PROTOCOL_BEGIN}" "${CLAUDE_MD}"; then
    say "Removing Memory Protocol block from ${CLAUDE_MD}..."
    export MEMORA_FILE="${CLAUDE_MD}"
    export MEMORA_BEGIN="${PROTOCOL_BEGIN}"
    export MEMORA_END="${PROTOCOL_END}"
    python3 <<'PYEOF'
import os, re, pathlib
path = pathlib.Path(os.environ["MEMORA_FILE"])
text = path.read_text()
pattern = re.escape(os.environ["MEMORA_BEGIN"]) + r".*?" + re.escape(os.environ["MEMORA_END"])
text = re.sub(pattern + r"\n*", "", text, count=1, flags=re.DOTALL)
path.write_text(text)
PYEOF
    unset MEMORA_FILE MEMORA_BEGIN MEMORA_END
    ok "Memory Protocol removed"
fi

# 3) Back up DB and remove install dir
if [ -d "${INSTALL_ROOT}" ]; then
    if [ "${PURGE}" -eq 0 ] && [ -f "${INSTALL_ROOT}/graph.db" ]; then
        BACKUP="${HOME}/memora-graph-backup-$(date +%Y%m%d-%H%M%S).db"
        say "Backing up graph.db to ${BACKUP}..."
        cp "${INSTALL_ROOT}/graph.db" "${BACKUP}"
        ok "backup saved"
    fi
    say "Removing ${INSTALL_ROOT}..."
    rm -rf "${INSTALL_ROOT}"
    ok "install dir removed"
fi

cat <<EOF

────────────────────────────────────────────────────────────
✓ Memora uninstalled.
EOF
if [ "${PURGE}" -eq 0 ]; then
    echo "  Your graph.db backup is in your home directory."
fi
cat <<EOF
  Verify:  claude mcp list  (should no longer show 'memory')
────────────────────────────────────────────────────────────
EOF

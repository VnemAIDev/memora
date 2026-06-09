#!/usr/bin/env bash
# Memora — local persistent memory for Claude Code (MCP server).
# Idempotent installer. Safe to re-run.
#
# Usage:
#   ./install.sh                 # install everything except the semantic model
#   ./install.sh --bootstrap     # also download the ~90 MB MiniLM ONNX model
#   ./install.sh --skip-mcp      # don't register with Claude Code (advanced)
#
# Requires: python3 >= 3.11, claude CLI (optional for --skip-mcp), bash.
# Works on macOS and Linux.

set -euo pipefail

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
INSTALL_ROOT="${HOME}/.claude-memory"
CLAUDE_DIR="${HOME}/.claude"
CLAUDE_MD="${CLAUDE_DIR}/CLAUDE.md"
PROTOCOL_BEGIN="<!-- MEMORA PROTOCOL START -->"
PROTOCOL_END="<!-- MEMORA PROTOCOL END -->"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DO_BOOTSTRAP=0
DO_MCP=1
for arg in "$@"; do
    case "$arg" in
        --bootstrap) DO_BOOTSTRAP=1 ;;
        --skip-mcp)  DO_MCP=0 ;;
        --help|-h)
            sed -n '2,12p' "$0"
            exit 0
            ;;
        *) echo "Unknown arg: $arg" >&2; exit 2 ;;
    esac
done

say() { printf '\033[1;34m▸\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!\033[0m %s\n' "$*"; }
ok()  { printf '\033[1;32m✓\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# ----------------------------------------------------------------------------
# 1) Prerequisites
# ----------------------------------------------------------------------------
say "Checking prerequisites..."
command -v python3 >/dev/null 2>&1 || die "python3 not found in PATH"

PY_VERSION=$(python3 -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
PY_MAJOR=${PY_VERSION%%.*}
PY_MINOR=${PY_VERSION##*.}
if [ "$PY_MAJOR" -lt 3 ] || { [ "$PY_MAJOR" -eq 3 ] && [ "$PY_MINOR" -lt 11 ]; }; then
    die "Python 3.11+ required (found $PY_VERSION)"
fi
ok "python3 = $PY_VERSION"

if [ "$DO_MCP" -eq 1 ] && ! command -v claude >/dev/null 2>&1; then
    warn "claude CLI not found in PATH"
    warn "Skipping MCP registration. After installing Claude Code, run:"
    warn "  claude mcp add --scope user memory -- ${INSTALL_ROOT}/run.sh"
    DO_MCP=0
fi

# ----------------------------------------------------------------------------
# 2) Layout
# ----------------------------------------------------------------------------
say "Creating ${INSTALL_ROOT}..."
mkdir -p "${INSTALL_ROOT}"
mkdir -p "${CLAUDE_DIR}"

# ----------------------------------------------------------------------------
# 3) Source files
# ----------------------------------------------------------------------------
say "Installing source files..."
for f in server.py embeddings.py bootstrap_embeddings.py compact.py run.sh README.md requirements.txt; do
    if [ ! -f "${SCRIPT_DIR}/${f}" ]; then
        die "Missing source file: ${f} (run from the unpacked memora-share/ directory)"
    fi
    cp "${SCRIPT_DIR}/${f}" "${INSTALL_ROOT}/${f}"
done
chmod +x "${INSTALL_ROOT}/run.sh" "${INSTALL_ROOT}/bootstrap_embeddings.py" "${INSTALL_ROOT}/compact.py"
ok "files copied"

# ----------------------------------------------------------------------------
# 4) Virtualenv + dependencies
# ----------------------------------------------------------------------------
VENV="${INSTALL_ROOT}/.venv"
if [ ! -x "${VENV}/bin/python" ]; then
    say "Creating venv at ${VENV}..."
    python3 -m venv "${VENV}"
else
    say "Reusing existing venv at ${VENV}"
fi

say "Installing dependencies (pip)..."
"${VENV}/bin/pip" install --quiet --upgrade pip
"${VENV}/bin/pip" install --quiet -r "${INSTALL_ROOT}/requirements.txt"
ok "dependencies installed"

# ----------------------------------------------------------------------------
# 5) Initialize the SQLite schema
# ----------------------------------------------------------------------------
say "Initializing SQLite knowledge graph..."
"${VENV}/bin/python" -c "
import sys
sys.path.insert(0, '${INSTALL_ROOT}')
from server import init_db
init_db()
print('OK')
" >/dev/null
ok "schema ready at ${INSTALL_ROOT}/graph.db"

# ----------------------------------------------------------------------------
# 6) Register the MCP server with Claude Code (user scope)
# ----------------------------------------------------------------------------
if [ "$DO_MCP" -eq 1 ]; then
    say "Registering memory MCP server with Claude Code (user scope)..."
    # Best-effort: if already registered, claude prints an error we want to ignore.
    if claude mcp list 2>/dev/null | grep -q "^memory:"; then
        ok "already registered (claude mcp list shows 'memory')"
    else
        claude mcp add --scope user memory -- "${INSTALL_ROOT}/run.sh" >/dev/null
        ok "registered"
    fi
fi

# ----------------------------------------------------------------------------
# 7) Append the Memory Protocol to ~/.claude/CLAUDE.md (idempotent)
# ----------------------------------------------------------------------------
say "Updating ${CLAUDE_MD} with the Memory Protocol..."
PROTOCOL_BLOCK="$(cat <<'PROTOEOF'
<!-- MEMORA PROTOCOL START -->
## Memory Protocol

A persistent knowledge graph is available via the "memory" MCP server. Use it
by default in every session.

### Session start ritual

1. Call `summarize_project()` first — one line per entity, ~95% cheaper than
   `recall_context`. Use this to triage what's relevant.
2. Call `flag_for_summary()` and, for entities with more than ~5 observations
   and no summary, call `set_summary(name, "<gist>")` to short-circuit raw
   observations on future recalls.
3. Then `recall_context()` for the active subset, or `get_entity(name)` for
   anything you need full detail on.

Refer to this as "my memory".

### What to write

- A decision and its rationale (entity_type="decision")
- A file's purpose or important state (entity_type="file")
- A pending task or blocker (entity_type="todo")
- A user preference or convention (entity_type="convention")
- An external service, API, or dependency (entity_type="service")
- A person or team member (entity_type="person")

Use active-voice relation_type values: uses, depends_on, blocks, replaces,
owns, reports_to, calls, extends.

### Keep token usage low

- `recall_context` defaults to a lean shape with max_chars=4000.
- For entities with >5 observations, call `set_summary()` with a one-line gist.
- Tag stale entities `archived` — auto-excluded from recall.
- Use `since_days=N` for recent-only context.
- Use `search(query, project="*")` for cross-project lookups.
- `search()` does hybrid FTS5 + semantic (cosine) ranking if the embedding
  model is bootstrapped. Check with `embedding_status()`.

### Safety

Never store secrets, API keys, passwords, or PII. Reference them by name only.
<!-- MEMORA PROTOCOL END -->
PROTOEOF
)"

if [ -f "${CLAUDE_MD}" ] && grep -qF "${PROTOCOL_BEGIN}" "${CLAUDE_MD}"; then
    # Replace the existing block in-place so updates apply
    export MEMORA_BLOCK="${PROTOCOL_BLOCK}"
    export MEMORA_FILE="${CLAUDE_MD}"
    export MEMORA_BEGIN="${PROTOCOL_BEGIN}"
    export MEMORA_END="${PROTOCOL_END}"
    python3 <<'PYEOF'
import os, re, pathlib
path = pathlib.Path(os.environ["MEMORA_FILE"])
text = path.read_text()
pattern = re.escape(os.environ["MEMORA_BEGIN"]) + r".*?" + re.escape(os.environ["MEMORA_END"])
text = re.sub(pattern, os.environ["MEMORA_BLOCK"], text, count=1, flags=re.DOTALL)
path.write_text(text)
PYEOF
    unset MEMORA_BLOCK MEMORA_FILE MEMORA_BEGIN MEMORA_END
    ok "Memory Protocol block updated in-place"
else
    if [ -f "${CLAUDE_MD}" ]; then
        printf "\n\n%s\n" "${PROTOCOL_BLOCK}" >> "${CLAUDE_MD}"
        ok "Memory Protocol block appended to existing CLAUDE.md"
    else
        printf "%s\n" "${PROTOCOL_BLOCK}" > "${CLAUDE_MD}"
        ok "Created ${CLAUDE_MD} with Memory Protocol"
    fi
fi

# ----------------------------------------------------------------------------
# 8) Optional: bootstrap the semantic embedding model
# ----------------------------------------------------------------------------
if [ "$DO_BOOTSTRAP" -eq 1 ]; then
    say "Bootstrapping semantic embedding model (downloads ~90 MB)..."
    "${VENV}/bin/python" "${INSTALL_ROOT}/bootstrap_embeddings.py"
    ok "semantic search enabled"
fi

# ----------------------------------------------------------------------------
# 9) Summary
# ----------------------------------------------------------------------------
cat <<EOF

────────────────────────────────────────────────────────────
✓ Memora installed.

  Install root:    ${INSTALL_ROOT}
  Database:        ${INSTALL_ROOT}/graph.db
  Protocol doc:    ${CLAUDE_MD}
EOF
if [ "$DO_MCP" -eq 1 ]; then
    echo "  MCP registration: claude mcp list  →  memory"
fi
cat <<EOF

  Health check:    claude mcp list
  Inspect DB:      sqlite3 ${INSTALL_ROOT}/graph.db
  Maintenance:     ${INSTALL_ROOT}/.venv/bin/python ${INSTALL_ROOT}/compact.py --aggressive --semantic 0.92

EOF
if [ "$DO_BOOTSTRAP" -eq 0 ]; then
cat <<EOF
To enable semantic search (one-time ~90 MB download), run:
  ${INSTALL_ROOT}/.venv/bin/python ${INSTALL_ROOT}/bootstrap_embeddings.py

EOF
fi
cat <<EOF
Open Claude Code in any directory; memory auto-loads.
────────────────────────────────────────────────────────────
EOF

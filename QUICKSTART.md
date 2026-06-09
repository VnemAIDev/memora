# Memora — Quickstart

Persistent, semantic memory for Claude Code. One install; auto-loads in every
project on every session. All-local; no network calls at runtime.

---

## Prerequisites

| What | Why | Install |
|---|---|---|
| **Python 3.11+** | Runs the MCP server | macOS: `brew install python@3.13` · Linux: package manager |
| **Claude Code CLI** | The MCP host | `npm install -g @anthropic-ai/claude-code` |
| **~400 MB free disk** | venv + ONNX model + DB | — |
| **Internet** | One-time, for the embedding model | — |

Windows users: install inside WSL2 (Ubuntu).

---

## Install (60 seconds)

1. **Unpack and enter the folder:**
   ```bash
   tar -xzf memora.tar.gz
   cd memora-share
   ```

2. **Run the installer:**
   ```bash
   ./install.sh --bootstrap
   ```

   The `--bootstrap` flag also downloads the ~90 MB semantic-search model. Skip it if you only want lexical search for now (you can run `./bootstrap_embeddings.py` later).

3. **Verify:**
   ```bash
   claude mcp list
   ```
   You should see `memory: /Users/<you>/.claude-memory/run.sh  ✓ Connected`.

That's it. Open Claude Code in any directory; memory auto-loads.

---

## First-session sanity check

Inside any Claude Code session, ask:
> Call `embedding_status()` and `summarize_project()` and show me the output.

You should see `available: true, coverage_pct: 100.0` and an empty project list (your graph is empty until you start storing things).

---

## What just happened

| Path | Contents |
|---|---|
| `~/.claude-memory/` | The whole install (server, venv, DB, model cache) |
| `~/.claude-memory/graph.db` | Your SQLite knowledge graph (private to you) |
| `~/.claude-memory/models/` | Cached ONNX embedding model (~90 MB) |
| `~/.claude/CLAUDE.md` | A Memory Protocol section telling Claude how to use it |
| `~/.claude.json` | MCP server registered at user scope |

The MCP server runs on-demand (Claude Code spawns it when needed) and exits when the session ends. No daemon.

---

## Day-to-day usage

You don't have to do anything explicit. The Memory Protocol in `CLAUDE.md` tells Claude to:

1. Call `summarize_project()` at session start (~100 tokens).
2. Write decisions, conventions, services, and todos as you work.
3. Use `search(query, project="*")` to find cross-project knowledge.

Inspect the graph directly anytime:
```bash
sqlite3 ~/.claude-memory/graph.db "SELECT project, COUNT(*) FROM entities GROUP BY project;"
```

---

## Maintenance

Run weekly or monthly:
```bash
~/.claude-memory/.venv/bin/python ~/.claude-memory/compact.py --aggressive --semantic 0.92
```

Dedupes redundant and near-duplicate observations and runs `VACUUM`.

---

## Updating

When a new version arrives, replace the source files (`server.py`, `embeddings.py`, etc.) and re-run `./install.sh`. The installer is idempotent: it reuses the existing venv, runs the schema migration in-place, and updates the protocol block.

---

## Uninstall

```bash
./uninstall.sh                 # keeps a backup of your graph.db
./uninstall.sh --purge         # removes everything including graph.db
```

---

## Troubleshooting

**`claude mcp list` shows `memory: ... ✗ Failed to connect`**
Run the server manually and check for errors:
```bash
~/.claude-memory/run.sh </dev/null
tail -20 ~/.claude-memory/server.log
```

**Bootstrap hangs on model download**
The bootstrap script pre-fetches the model via the `hf` CLI (visible progress, more reliable than fastembed's downloader). If that step fails on your network, your firewall is blocking `huggingface.co`'s Xet CDN. Workarounds: try a different network, disable VPN/DNS filtering temporarily, or contact your network admin.

**Embedding status says `available: false`** after a successful bootstrap
Check that the model is actually cached:
```bash
ls -la ~/.claude-memory/models/models--qdrant--all-MiniLM-L6-v2-onnx/snapshots/
```
You should see at least one directory containing `model.onnx`. If missing, re-run `./bootstrap_embeddings.py`.

**`Python 3.11+ required`**
Install a newer Python (`brew install python@3.13` on macOS) and re-run `./install.sh`.

---

## What you can build on top

The graph is plain SQLite — no lock-in.

```bash
# Browse with any sqlite client
sqlite3 ~/.claude-memory/graph.db .schema
```

The MCP tools are documented in `README.md`. Everything is callable from any other MCP-compatible client (Claude Desktop, Cursor's MCP support, custom agents).

---

See `README.md` for the full architecture and benefits writeup.

# Changelog

All notable changes to Memora will be documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); the project
adheres to [Semantic Versioning](https://semver.org/).

## [0.1.0] — 2026-06-09

Initial public release.

### Added
- SQLite knowledge graph (`entities`, `observations`, `relations`, `tags`)
  with WAL mode, FTS5 full-text search, foreign keys, and 7 indexes.
- FastMCP server exposing 12 tools:
  `recall_context`, `create_entity`, `add_observation`, `create_relation`,
  `search`, `get_entity`, `list_projects`, `forget`, `set_summary`,
  `summarize_project`, `embedding_status`, `flag_for_summary`.
- Lean default JSON response shape (no IDs/timestamps, compact relation
  triples), with a `max_chars` budget enforcing hard size caps and an
  `omitted_names` map naming dropped entities.
- Type-tier ordering: decisions/conventions/services kept first when budget
  forces truncation.
- Cross-entity observation dedup via `@dup:<name>` sentinel.
- `archived` tag auto-exclusion and `since_days` recency filtering.
- Cross-project search via `project="*"`.
- Hybrid lexical + semantic search: FTS5 BM25 + cosine similarity (MiniLM
  L6 v2 ONNX, 384 dim, L2-normalized) fused via Reciprocal Rank Fusion.
- Semantic dedup on `add_observation(dedup_threshold=0.92)`.
- `compact.py` dedupe maintenance script with `--aggressive` and
  `--semantic THRESHOLD` modes.
- `bootstrap_embeddings.py` one-shot setup: pre-fetches the ONNX model
  via the `hf` CLI (visible progress bar, robust on networks where the
  fastembed downloader stalls) and backfills embeddings.
- `install.sh` idempotent installer that creates the venv, initializes
  the schema, registers the MCP server at user scope, and appends the
  Memory Protocol to `~/.claude/CLAUDE.md` (wrapped in markers for safe
  updates).
- `uninstall.sh` with automatic `graph.db` backup unless `--purge`.

### Known limitations
- Bootstrap requires reaching HuggingFace's CDN once; networks that
  block `xethub.hf.co` may need a manual `hf download` step.
- No automated tests yet; smoke tests live in CONTRIBUTING.md.

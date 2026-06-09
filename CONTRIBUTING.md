# Contributing to Memora

Thanks for your interest. Memora is small on purpose — a single Python MCP
server plus a few helper scripts. Contributions are welcome; here's how to
keep them landing smoothly.

## Ground rules

- **Local-first stays local-first.** No new dependency that requires a network
  call at runtime. Bootstrap-time downloads (model files) are fine; runtime
  phone-home is not.
- **Schema changes need migrations.** `init_db()` runs on every server start;
  if your change adds a column or table, add a guarded `ALTER TABLE` / `CREATE
  TABLE IF NOT EXISTS` block so existing users upgrade automatically.
- **Lean JSON shapes.** New tools and new fields should default to compact
  output. Verbose payloads are opt-in (`verbose=True`).
- **No secrets in the graph.** The Memory Protocol explicitly forbids storing
  secrets/PII; don't add tools that encourage it.

## Dev setup

```bash
git clone https://github.com/VnemAIDev/memora.git
cd memora
./install.sh --bootstrap
```

Run the server manually for debugging:

```bash
~/.claude-memory/run.sh </dev/null
tail -f ~/.claude-memory/server.log
```

Iterate on code in this checkout, then copy into `~/.claude-memory/` to test:

```bash
cp server.py embeddings.py ~/.claude-memory/
```

## Testing your changes

A minimal smoke test before opening a PR:

```bash
~/.claude-memory/.venv/bin/python <<'PY'
import sys; sys.path.insert(0, "<path-to-your-checkout>")
import server
def call(t, **kw): fn = getattr(server, t); return getattr(fn, "fn", fn)(**kw)
print(call("create_entity", name="probe", entity_type="note",
           observations=["smoke test"], project="contrib"))
print(call("recall_context", project="contrib"))
print(call("summarize_project", project="contrib"))
print(call("forget", entity_name="probe", project="contrib", confirm=True))
PY
```

## Pull requests

- One topic per PR.
- Update `README.md` if you change the tool surface, schema, or installer.
- Update `requirements.txt` if you add a dependency. Justify it in the PR.
- If you change the SQLite schema, include the migration code AND test that
  it runs cleanly against an existing DB.

## Ideas in the queue (good first PRs)

- Auto-summarization helper: agent-side tool that surfaces summary candidates.
- Time-decay weighting in retrieval ranking (recency × relevance).
- Lightweight cross-encoder reranker (ms-marco-MiniLM via ONNX).
- Bootstrap UX: visible progress bars; `hf` CLI fallback already lives in
  `bootstrap_embeddings.py`.
- Cross-platform installer (Windows / WSL detection).

## Code style

- Python 3.11+ — modern type hints (`str | None`, not `Optional[str]`).
- No external linters required, but `ruff format` is welcome.
- Keep `server.py` readable in one screen per tool. Helpers go in
  module-level functions, not classes.

## License

By contributing you agree your contributions are MIT-licensed.

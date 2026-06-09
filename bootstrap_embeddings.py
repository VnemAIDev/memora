#!/usr/bin/env python3
"""One-shot setup for semantic search.

Downloads the MiniLM-L6-v2 ONNX model (~90MB) into ~/.claude-memory/models/
and backfills embeddings for every existing observation in graph.db.

Requires network ONLY for this one run. After it completes, the server is
fully offline — model is cached, embeddings are stored in SQLite.

Usage:
    ~/.claude-memory/.venv/bin/python ~/.claude-memory/bootstrap_embeddings.py
    ~/.claude-memory/.venv/bin/python ~/.claude-memory/bootstrap_embeddings.py --rebuild
        # rebuild: re-embed everything (use after changing the model)
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

# Allow `import embeddings` from this script's directory
sys.path.insert(0, str(Path(__file__).resolve().parent))

DB_PATH = Path.home() / ".claude-memory" / "graph.db"


def _prefetch_via_hf_cli(batch_size: int) -> None:
    """Use the `hf` CLI (new) or `huggingface-cli` (legacy) to pre-cache the
    model with a visible progress bar. Skips silently if the tool isn't
    installed; in that case fastembed will try its own downloader.
    """
    import shutil
    import subprocess

    venv_bin = Path(sys.executable).parent
    candidate = venv_bin / "hf"
    if not candidate.exists():
        candidate = venv_bin / "huggingface-cli"
    if not candidate.exists():
        candidate = Path(shutil.which("hf") or shutil.which("huggingface-cli") or "")
    if not candidate.exists():
        print("(hf CLI not found — skipping pre-fetch; fastembed will try its own downloader)")
        return

    cache_dir = Path.home() / ".claude-memory" / "models"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Idempotent: if the model is already on disk, the CLI is a fast no-op.
    print(f"Pre-fetching model via {candidate.name} (visible progress) ...")
    try:
        subprocess.run(
            [
                str(candidate), "download",
                "qdrant/all-MiniLM-L6-v2-onnx",
                "--cache-dir", str(cache_dir),
            ],
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        print(f"(hf download failed: {exc}; continuing — fastembed will retry)")


def ensure_column(conn: sqlite3.Connection) -> None:
    cols = [r[1] for r in conn.execute("PRAGMA table_info(observations)").fetchall()]
    if "embedding" not in cols:
        conn.execute("ALTER TABLE observations ADD COLUMN embedding BLOB")
        conn.commit()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--rebuild",
        action="store_true",
        help="Re-embed every observation, even those that already have one",
    )
    ap.add_argument(
        "--batch-size",
        type=int,
        default=32,
        help="How many observations to embed per batch (default 32)",
    )
    args = ap.parse_args()

    if not DB_PATH.exists():
        print(f"No DB at {DB_PATH} — run the server once to create it.", file=sys.stderr)
        return 1

    # We need to hit HF on first run. Tell the embeddings module to allow
    # network access (the runtime server enforces offline mode otherwise).
    os.environ["CLAUDE_MEMORY_ALLOW_NETWORK"] = "1"
    os.environ.pop("HF_HUB_OFFLINE", None)
    os.environ.pop("TRANSFORMERS_OFFLINE", None)

    # Pre-pull via the `hf` CLI first — its progress bars are visible and it
    # handles HF's Xet/LFS CDN reliably. fastembed's built-in downloader has
    # been observed to stall silently on certain networks. Once `hf download`
    # caches the files, fastembed picks them up without a download.
    _prefetch_via_hf_cli(args.batch_size)

    # Trigger model load BEFORE touching the DB so failures are loud and fast.
    print("Loading embedding model (downloads ~90 MB on first run)...")
    t0 = time.time()
    try:
        import embeddings as emb  # noqa: E402
    except Exception as exc:  # noqa: BLE001
        print(f"FATAL: import embeddings failed: {exc}", file=sys.stderr)
        return 2

    if not emb.available():
        print(
            "FATAL: model could not be loaded. Status:\n"
            f"{emb.status()}",
            file=sys.stderr,
        )
        return 3
    print(f"Model loaded in {time.time() - t0:.1f}s.")

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        ensure_column(conn)

        if args.rebuild:
            target = "SELECT id, content FROM observations ORDER BY id"
            print("Mode: REBUILD — re-embedding every observation.")
        else:
            target = (
                "SELECT id, content FROM observations "
                "WHERE embedding IS NULL ORDER BY id"
            )
            print("Mode: backfill — embedding only observations without one.")

        rows = conn.execute(target).fetchall()
        total = len(rows)
        if total == 0:
            print("Nothing to embed. Already up to date.")
            return 0
        print(f"Embedding {total} observations in batches of {args.batch_size}...")

        t0 = time.time()
        done = 0
        for start in range(0, total, args.batch_size):
            chunk = rows[start : start + args.batch_size]
            texts = [r["content"] for r in chunk]
            vecs = emb.embed_many(texts)
            for r, vec in zip(chunk, vecs):
                if vec is None:
                    continue
                conn.execute(
                    "UPDATE observations SET embedding=? WHERE id=?",
                    (vec, r["id"]),
                )
            conn.commit()
            done += len(chunk)
            elapsed = time.time() - t0
            rate = done / elapsed if elapsed > 0 else 0.0
            print(f"  {done}/{total}  ({rate:.1f} obs/s)")

        # Coverage report
        embedded = conn.execute(
            "SELECT COUNT(*) FROM observations WHERE embedding IS NOT NULL"
        ).fetchone()[0]
        total_obs = conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        print(
            f"\nDone in {time.time()-t0:.1f}s. "
            f"Coverage: {embedded}/{total_obs} "
            f"({100.0 * embedded / max(total_obs,1):.1f}%)"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())

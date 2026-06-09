#!/usr/bin/env python3
"""Compact ~/.claude-memory/graph.db by deduplicating observations.

For each entity, observations with identical content are collapsed to the
earliest copy. Optionally also collapses near-duplicates by normalized form
(trim + lowercase) when --aggressive is set.

Usage:
    ~/.claude-memory/.venv/bin/python ~/.claude-memory/compact.py [--dry-run] [--aggressive]

Safe to run repeatedly. Idempotent on a clean DB.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

DB_PATH = Path.home() / ".claude-memory" / "graph.db"


def normalize(text: str) -> str:
    return " ".join(text.strip().lower().split())


def find_semantic_dupes(
    conn: sqlite3.Connection, threshold: float
) -> list[tuple[int, list[int], str]]:
    """Find near-duplicate observations within the same entity by cosine similarity."""
    # Lazy import so the script still runs without embeddings installed
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import embeddings as emb  # noqa: E402
    except Exception as exc:  # noqa: BLE001
        print(f"semantic mode: failed to import embeddings ({exc}) — skipping",
              file=sys.stderr)
        return []
    if not emb.available():
        print("semantic mode: model not bootstrapped — skipping (run "
              "bootstrap_embeddings.py first)", file=sys.stderr)
        return []
    import numpy as np  # type: ignore

    rows = conn.execute(
        "SELECT id, entity_id, content, embedding FROM observations "
        "WHERE embedding IS NOT NULL ORDER BY entity_id, id"
    ).fetchall()
    by_entity: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        by_entity.setdefault(r["entity_id"], []).append(r)

    dupes: list[tuple[int, list[int], str]] = []
    for eid, group in by_entity.items():
        if len(group) < 2:
            continue
        # Pairwise compare. Cheap for small entities; OK for ~100s per entity.
        kept_ids: list[int] = []
        kept_vecs: list[np.ndarray] = []
        drop_for_entity: list[int] = []
        preview = ""
        for r in group:
            vec = np.frombuffer(r["embedding"], dtype=np.float32)
            duplicate = False
            for kid, kv in zip(kept_ids, kept_vecs):
                if float(vec @ kv) >= threshold:
                    drop_for_entity.append(r["id"])
                    preview = preview or r["content"][:60]
                    duplicate = True
                    break
            if not duplicate:
                kept_ids.append(r["id"])
                kept_vecs.append(vec)
        if drop_for_entity:
            dupes.append((eid, drop_for_entity, f"~sem:{preview}"))
    return dupes


def find_dupes(conn: sqlite3.Connection, aggressive: bool) -> list[tuple[int, list[int], str]]:
    """Return list of (entity_id, ids_to_delete, preview)."""
    rows = conn.execute(
        "SELECT id, entity_id, content FROM observations ORDER BY entity_id, id"
    ).fetchall()
    by_entity: dict[int, dict[str, list[int]]] = {}
    for r in rows:
        eid, oid, content = r["entity_id"], r["id"], r["content"]
        key = normalize(content) if aggressive else content
        by_entity.setdefault(eid, {}).setdefault(key, []).append(oid)

    dupes: list[tuple[int, list[int], str]] = []
    for eid, buckets in by_entity.items():
        for key, ids in buckets.items():
            if len(ids) > 1:
                # Keep earliest (lowest id), delete the rest
                ids_sorted = sorted(ids)
                dupes.append((eid, ids_sorted[1:], key[:60]))
    return dupes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--dry-run", action="store_true", help="Show what would be deleted; no writes"
    )
    ap.add_argument(
        "--aggressive",
        action="store_true",
        help="Also collapse case/whitespace-different duplicates",
    )
    ap.add_argument(
        "--semantic",
        type=float,
        default=0.0,
        metavar="THRESHOLD",
        help="Also collapse semantic near-duplicates within an entity at this "
        "cosine threshold (e.g., 0.92). Requires bootstrap_embeddings.py to "
        "have run. Default 0.0 = disabled.",
    )
    args = ap.parse_args()

    if not DB_PATH.exists():
        print(f"DB not found at {DB_PATH}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")

    try:
        total_obs_before = conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        dupes = find_dupes(conn, args.aggressive)
        if args.semantic > 0:
            dupes.extend(find_semantic_dupes(conn, args.semantic))
        to_delete = sum(len(ids) for _, ids, _ in dupes)

        print(f"DB: {DB_PATH}")
        print(f"Observations before: {total_obs_before}")
        print(f"Duplicate groups: {len(dupes)}")
        print(f"Observations that would be deleted: {to_delete}")

        if to_delete == 0:
            print("Nothing to compact.")
            return 0

        # Show a few examples
        for eid, ids, preview in dupes[:5]:
            print(f"  entity_id={eid}  delete ids={ids}  '{preview}'")
        if len(dupes) > 5:
            print(f"  ... and {len(dupes) - 5} more groups")

        if args.dry_run:
            print("\nDry run — no changes made.")
            return 0

        # Delete
        all_ids = [oid for _, ids, _ in dupes for oid in ids]
        qmarks = ",".join("?" * len(all_ids))
        conn.execute(f"DELETE FROM observations WHERE id IN ({qmarks})", all_ids)
        conn.commit()

        total_obs_after = conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        print(f"\nObservations after: {total_obs_after}")
        print(f"Removed: {total_obs_before - total_obs_after}")

        # Compact the DB file (reclaim space)
        conn.execute("VACUUM")
        print("VACUUM complete.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())

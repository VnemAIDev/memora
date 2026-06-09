#!/usr/bin/env python3
"""Local SQLite-backed knowledge graph MCP server for Claude Code.

Token-optimized:
- recall_context() returns a lean shape by default (verbose=True restores legacy)
- max_chars budget with truncation indicator
- archived tag is excluded by default; since_days filters by recency
- per-entity `summary` short-circuits raw observations
- FTS5 search ranks by relevance
- summarize_project() gives a one-line digest per entity
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

# Embeddings are optional — if the model isn't bootstrapped yet,
# embeddings.available() returns False and search falls back to FTS5-only.
import embeddings as emb  # noqa: E402

INSTALL_DIR = Path.home() / ".claude-memory"
DB_PATH = INSTALL_DIR / "graph.db"
LOG_PATH = INSTALL_DIR / "server.log"

INSTALL_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    filename=str(LOG_PATH),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("claude-memory")

# Type tier — drives ordering when budget forces truncation in recall_context
# and grouping in summarize_project. Higher tier = more stable / higher value.
TYPE_TIER: dict[str, int] = {
    "decision": 100,
    "convention": 95,
    "service": 90,
    "person": 85,
    "project": 80,
    "initiative": 70,
    "file": 60,
    "todo": 50,
    "note": 10,
}
DEFAULT_TIER = 30


def tier_of(entity_type: str | None) -> int:
    return TYPE_TIER.get(entity_type or "", DEFAULT_TIER)

BASE_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    project TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(name, project)
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS relations (
    id INTEGER PRIMARY KEY,
    from_entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    to_entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(from_entity_id, to_entity_id, relation_type)
);

CREATE TABLE IF NOT EXISTS tags (
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (entity_id, tag)
);

CREATE INDEX IF NOT EXISTS idx_entities_project    ON entities(project);
CREATE INDEX IF NOT EXISTS idx_entities_type       ON entities(entity_type);
CREATE INDEX IF NOT EXISTS idx_entities_name       ON entities(name);
CREATE INDEX IF NOT EXISTS idx_entities_updated_at ON entities(updated_at);
CREATE INDEX IF NOT EXISTS idx_relations_from      ON relations(from_entity_id);
CREATE INDEX IF NOT EXISTS idx_relations_to        ON relations(to_entity_id);
CREATE INDEX IF NOT EXISTS idx_tags_tag            ON tags(tag);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS observations_fts USING fts5(
    content,
    content='observations',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS observations_ai AFTER INSERT ON observations BEGIN
    INSERT INTO observations_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS observations_ad AFTER DELETE ON observations BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, content)
        VALUES('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS observations_au AFTER UPDATE ON observations BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, content)
        VALUES('delete', old.id, old.content);
    INSERT INTO observations_fts(rowid, content) VALUES (new.id, new.content);
END;
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    """Create base schema, migrate (summary column, FTS5, embedding), backfill FTS."""
    conn = connect()
    try:
        conn.executescript(BASE_SCHEMA)
        # Migration: add summary column if missing
        cols = [r[1] for r in conn.execute("PRAGMA table_info(entities)").fetchall()]
        if "summary" not in cols:
            conn.execute("ALTER TABLE entities ADD COLUMN summary TEXT")
            log.info("migration: added entities.summary column")
        # Migration: add embedding column to observations if missing
        obs_cols = [
            r[1] for r in conn.execute("PRAGMA table_info(observations)").fetchall()
        ]
        if "embedding" not in obs_cols:
            conn.execute("ALTER TABLE observations ADD COLUMN embedding BLOB")
            log.info("migration: added observations.embedding column")
        # Migration: FTS5 table + triggers
        conn.executescript(FTS_SCHEMA)
        # Backfill FTS if counts don't match
        obs_count = conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        fts_count = conn.execute("SELECT COUNT(*) FROM observations_fts").fetchone()[0]
        if fts_count != obs_count:
            conn.execute("INSERT INTO observations_fts(observations_fts) VALUES('rebuild')")
            log.info("migration: rebuilt FTS5 index (obs=%d, fts=%d)", obs_count, fts_count)
        conn.commit()
    finally:
        conn.close()


def resolve_project(project: str | None) -> str:
    if project:
        return project
    cwd = Path(os.getcwd()).resolve()
    home = Path.home().resolve()
    if cwd == home or str(cwd) == "/":
        return "global"
    return cwd.name


def upsert_entity(
    conn: sqlite3.Connection, name: str, entity_type: str, project: str
) -> tuple[int, bool]:
    row = conn.execute(
        "SELECT id FROM entities WHERE name=? AND project=?", (name, project)
    ).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO entities(name, entity_type, project) VALUES(?,?,?)",
            (name, entity_type, project),
        )
        return int(cur.lastrowid), True
    conn.execute(
        "UPDATE entities SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],)
    )
    return int(row["id"]), False


def entity_payload_full(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any]:
    """Verbose payload — full row, all observations with metadata, in/out relations."""
    ent = conn.execute(
        "SELECT id, name, entity_type, project, summary, created_at, updated_at "
        "FROM entities WHERE id=?",
        (entity_id,),
    ).fetchone()
    if ent is None:
        return {}
    obs = [
        {"id": r["id"], "content": r["content"], "created_at": r["created_at"]}
        for r in conn.execute(
            "SELECT id, content, created_at FROM observations "
            "WHERE entity_id=? ORDER BY id",
            (entity_id,),
        )
    ]
    tags = [
        r["tag"]
        for r in conn.execute(
            "SELECT tag FROM tags WHERE entity_id=? ORDER BY tag", (entity_id,)
        )
    ]
    out_rel = [
        {
            "id": r["id"],
            "to": r["to_name"],
            "to_id": r["to_id"],
            "relation_type": r["relation_type"],
        }
        for r in conn.execute(
            "SELECT r.id, r.relation_type, e.id AS to_id, e.name AS to_name "
            "FROM relations r JOIN entities e ON e.id=r.to_entity_id "
            "WHERE r.from_entity_id=? ORDER BY r.id",
            (entity_id,),
        )
    ]
    in_rel = [
        {
            "id": r["id"],
            "from": r["from_name"],
            "from_id": r["from_id"],
            "relation_type": r["relation_type"],
        }
        for r in conn.execute(
            "SELECT r.id, r.relation_type, e.id AS from_id, e.name AS from_name "
            "FROM relations r JOIN entities e ON e.id=r.from_entity_id "
            "WHERE r.to_entity_id=? ORDER BY r.id",
            (entity_id,),
        )
    ]
    return {
        "id": ent["id"],
        "name": ent["name"],
        "entity_type": ent["entity_type"],
        "project": ent["project"],
        "summary": ent["summary"],
        "created_at": ent["created_at"],
        "updated_at": ent["updated_at"],
        "tags": tags,
        "observations": obs,
        "out_relations": out_rel,
        "in_relations": in_rel,
    }


def entity_payload_lean(
    conn: sqlite3.Connection, entity_id: int, recent_observations: int
) -> dict[str, Any]:
    """Compact payload — name, type, summary OR last N observations, tags."""
    ent = conn.execute(
        "SELECT name, entity_type, summary FROM entities WHERE id=?", (entity_id,)
    ).fetchone()
    if ent is None:
        return {}
    item: dict[str, Any] = {"name": ent["name"], "type": ent["entity_type"]}
    if ent["summary"]:
        item["summary"] = ent["summary"]
    else:
        obs_rows = conn.execute(
            "SELECT content FROM observations WHERE entity_id=? "
            "ORDER BY id DESC LIMIT ?",
            (entity_id, recent_observations),
        ).fetchall()
        obs = [r["content"] for r in reversed(obs_rows)]
        if obs:
            item["obs"] = obs
    tags = [
        r["tag"]
        for r in conn.execute(
            "SELECT tag FROM tags WHERE entity_id=? ORDER BY tag", (entity_id,)
        )
    ]
    if tags:
        item["tags"] = tags
    return item


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("memory")


@mcp.tool()
def recall_context(
    project: str | None = None,
    query: str | None = None,
    limit: int = 50,
    verbose: bool = False,
    max_chars: int = 4000,
    recent_observations: int = 5,
    include_archived: bool = False,
    since_days: int | None = None,
) -> str:
    """Load context for the current project.

    Defaults are lean: drops IDs/timestamps, keeps only the last
    `recent_observations` per entity, returns relations as [from, type, to]
    triples, and enforces `max_chars` budget (oldest entities trimmed first).
    Use `verbose=True` for the full legacy payload.
    """
    try:
        proj = resolve_project(project)
        conn = connect()
        try:
            clauses = ["e.project=?"]
            params: list[Any] = [proj]
            if query:
                like = f"%{query}%"
                clauses.append(
                    "(e.name LIKE ? "
                    " OR e.id IN (SELECT entity_id FROM observations WHERE content LIKE ?))"
                )
                params.extend([like, like])
            if not include_archived:
                clauses.append(
                    "e.id NOT IN (SELECT entity_id FROM tags WHERE tag='archived')"
                )
            if since_days is not None:
                clauses.append("e.updated_at >= datetime('now', ?)")
                params.append(f"-{int(since_days)} days")
            sql = (
                "SELECT id FROM entities e "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?"
            )
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()

            if verbose:
                entities = [entity_payload_full(conn, r["id"]) for r in rows]
                ids = [e["id"] for e in entities]
                relations: list[dict[str, Any]] = []
                if ids:
                    qmarks = ",".join("?" * len(ids))
                    relations = [
                        {
                            "id": r["id"],
                            "from": r["from_name"],
                            "to": r["to_name"],
                            "relation_type": r["relation_type"],
                        }
                        for r in conn.execute(
                            f"SELECT r.id, r.relation_type, "
                            f"fe.name AS from_name, te.name AS to_name "
                            f"FROM relations r "
                            f"JOIN entities fe ON fe.id=r.from_entity_id "
                            f"JOIN entities te ON te.id=r.to_entity_id "
                            f"WHERE r.from_entity_id IN ({qmarks}) "
                            f"   OR r.to_entity_id IN ({qmarks}) "
                            f"ORDER BY r.id",
                            ids + ids,
                        )
                    ]
                return json.dumps(
                    {
                        "project": proj,
                        "query": query,
                        "entity_count": len(entities),
                        "entities": entities,
                        "relations": relations,
                    },
                    indent=2,
                )

            # Lean path
            items_with_ids = [
                (r["id"], entity_payload_lean(conn, r["id"], recent_observations))
                for r in rows
            ]

            # Re-sort by type tier (stable: preserves updated_at DESC within tier).
            # Forces low-value entities to the back of the budget queue.
            items_with_ids.sort(key=lambda p: -tier_of(p[1].get("type")))

            # Cross-entity dedup: same observation content appearing on multiple
            # entities is replaced with "@dup:<first_seen_name>" sentinel in later
            # entities. Saves tokens when generic notes recur.
            content_first_seen: dict[str, str] = {}
            for _eid, item in items_with_ids:
                obs = item.get("obs")
                if not obs:
                    continue
                new_obs: list[str] = []
                for o in obs:
                    if o in content_first_seen and content_first_seen[o] != item["name"]:
                        new_obs.append(f"@dup:{content_first_seen[o]}")
                    else:
                        new_obs.append(o)
                        content_first_seen.setdefault(o, item["name"])
                item["obs"] = new_obs

            def fetch_relations(ids: list[int]) -> list[list[str]]:
                if not ids:
                    return []
                qmarks = ",".join("?" * len(ids))
                return [
                    [r["from_name"], r["relation_type"], r["to_name"]]
                    for r in conn.execute(
                        f"SELECT r.relation_type, "
                        f"fe.name AS from_name, te.name AS to_name "
                        f"FROM relations r "
                        f"JOIN entities fe ON fe.id=r.from_entity_id "
                        f"JOIN entities te ON te.id=r.to_entity_id "
                        f"WHERE r.from_entity_id IN ({qmarks}) "
                        f"   OR r.to_entity_id IN ({qmarks}) "
                        f"ORDER BY r.id",
                        ids + ids,
                    )
                ]

            def build(kept_items: list[tuple[int, dict[str, Any]]]) -> str:
                ids_local = [eid for eid, _ in kept_items]
                kept_ids = {eid for eid, _ in kept_items}
                omitted_names = [
                    item["name"] for eid, item in items_with_ids if eid not in kept_ids
                ]
                payload: dict[str, Any] = {
                    "project": proj,
                    "count": len(kept_items),
                    "truncated": len(kept_items) < len(items_with_ids),
                    "omitted": len(items_with_ids) - len(kept_items),
                    "entities": [item for _, item in kept_items],
                    "relations": fetch_relations(ids_local),
                }
                if omitted_names:
                    # Explicit escape hatch — Claude knows exactly what to fetch.
                    payload["omitted_names"] = omitted_names
                    payload["expand_with"] = "get_entity(name)"
                return json.dumps(payload, separators=(",", ":"))

            # Greedy fit by per-entity size, then post-hoc shrink to honor budget
            # (relations cost depends on which entities are kept, so re-check)
            kept: list[tuple[int, dict[str, Any]]] = []
            if max_chars and max_chars > 0:
                skeleton_size = len(build([]))
                used = skeleton_size
                for eid, item in items_with_ids:
                    sz = len(json.dumps(item, separators=(",", ":"))) + 1
                    if used + sz <= max_chars:
                        kept.append((eid, item))
                        used += sz
                    else:
                        break
                # Exact post-hoc check: shrink until under budget
                while kept and len(build(kept)) > max_chars:
                    kept.pop()
            else:
                kept = items_with_ids

            return build(kept)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("recall_context failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def create_entity(
    name: str,
    entity_type: str,
    observations: list[str] | None = None,
    tags: list[str] | None = None,
    project: str | None = None,
) -> str:
    """Upsert an entity. Appends new observations/tags rather than replacing."""
    try:
        proj = resolve_project(project)
        observations = observations or []
        tags = tags or []
        conn = connect()
        try:
            entity_id, created = upsert_entity(conn, name, entity_type, proj)
            non_empty = [c for c in observations if c]
            vecs = (
                emb.embed_many(non_empty) if emb.available() and non_empty else [None] * len(non_empty)
            )
            added_obs = 0
            for content, vec in zip(non_empty, vecs):
                conn.execute(
                    "INSERT INTO observations(entity_id, content, embedding) VALUES(?,?,?)",
                    (entity_id, content, vec),
                )
                added_obs += 1
            added_tags = 0
            for tag in tags:
                if not tag:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO tags(entity_id, tag) VALUES(?,?)",
                    (entity_id, tag),
                )
                if cur.rowcount > 0:
                    added_tags += 1
            conn.commit()
            return json.dumps(
                {
                    "id": entity_id,
                    "name": name,
                    "entity_type": entity_type,
                    "project": proj,
                    "created": created,
                    "observations_added": added_obs,
                    "tags_added": added_tags,
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("create_entity failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def add_observation(
    entity_name: str,
    content: str,
    project: str | None = None,
    dedup_threshold: float = 0.0,
) -> str:
    """Append an observation. Creates the entity (entity_type='note') if absent.

    If `dedup_threshold` > 0 and embeddings are available, the observation is
    skipped when an existing observation on the SAME entity has cosine
    similarity >= threshold. Typical value: 0.92 (catches paraphrases).
    """
    try:
        proj = resolve_project(project)
        conn = connect()
        try:
            entity_id, created = upsert_entity(conn, entity_name, "note", proj)
            embedding = emb.embed_one(content) if emb.available() else None

            # Semantic dedup against existing observations on this entity
            if (
                dedup_threshold > 0
                and embedding is not None
                and not created
            ):
                existing = conn.execute(
                    "SELECT id, content, embedding FROM observations "
                    "WHERE entity_id=? AND embedding IS NOT NULL",
                    (entity_id,),
                ).fetchall()
                for row in existing:
                    score = emb.cosine(embedding, row["embedding"])
                    if score >= dedup_threshold:
                        return json.dumps(
                            {
                                "entity_id": entity_id,
                                "entity_name": entity_name,
                                "project": proj,
                                "entity_created": created,
                                "observation_added": False,
                                "deduped": True,
                                "duplicate_of_id": row["id"],
                                "similarity": round(score, 3),
                            },
                            separators=(",", ":"),
                        )

            conn.execute(
                "INSERT INTO observations(entity_id, content, embedding) VALUES(?,?,?)",
                (entity_id, content, embedding),
            )
            conn.commit()
            return json.dumps(
                {
                    "entity_id": entity_id,
                    "entity_name": entity_name,
                    "project": proj,
                    "entity_created": created,
                    "observation_added": True,
                    "embedded": embedding is not None,
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("add_observation failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def create_relation(
    from_name: str,
    to_name: str,
    relation_type: str,
    project: str | None = None,
) -> str:
    """Create a directed relation. Active voice only (uses, depends_on, ...)."""
    try:
        proj = resolve_project(project)
        conn = connect()
        try:
            from_id, from_created = upsert_entity(conn, from_name, "note", proj)
            to_id, to_created = upsert_entity(conn, to_name, "note", proj)
            cur = conn.execute(
                "INSERT OR IGNORE INTO relations(from_entity_id, to_entity_id, relation_type) "
                "VALUES(?,?,?)",
                (from_id, to_id, relation_type),
            )
            inserted = cur.rowcount > 0
            conn.commit()
            return json.dumps(
                {
                    "from": from_name,
                    "to": to_name,
                    "relation_type": relation_type,
                    "project": proj,
                    "inserted": inserted,
                    "from_created": from_created,
                    "to_created": to_created,
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("create_relation failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def search(
    query: str,
    project: str | None = None,
    entity_type: str | None = None,
    tag: str | None = None,
    limit: int = 20,
    verbose: bool = False,
) -> str:
    """Text search across names, observations (FTS5), and tags.

    FTS5 ranks by relevance; falls back to LIKE if the query has FTS-incompatible
    syntax. Returns lean entities by default; `verbose=True` for full detail.
    Pass `project="*"` to search across every project (useful for finding a
    convention or service mentioned in another project's memory).
    """
    try:
        cross_project = project == "*"
        proj = "" if cross_project else resolve_project(project)
        like = f"%{query}%"
        conn = connect()
        try:
            # --- FTS5 ranking ---
            project_filter_sql = "" if cross_project else " AND e.project=?"
            project_filter_params: list[Any] = [] if cross_project else [proj]
            try:
                fts_rows = list(
                    conn.execute(
                        "SELECT o.entity_id AS eid, MIN(bm25(observations_fts)) AS rank "
                        "FROM observations o "
                        "JOIN observations_fts fts ON fts.rowid=o.id "
                        "JOIN entities e ON e.id=o.entity_id "
                        "WHERE observations_fts MATCH ?" + project_filter_sql + " "
                        "GROUP BY o.entity_id "
                        "ORDER BY rank LIMIT 100",
                        (query, *project_filter_params),
                    )
                )
                fts_ranked = [(r["eid"], i) for i, r in enumerate(fts_rows)]
            except sqlite3.OperationalError:
                like_rows = list(
                    conn.execute(
                        "SELECT DISTINCT entity_id AS eid FROM observations o "
                        "JOIN entities e ON e.id=o.entity_id "
                        "WHERE content LIKE ?" + project_filter_sql + " LIMIT 100",
                        (like, *project_filter_params),
                    )
                )
                fts_ranked = [(r["eid"], i) for i, r in enumerate(like_rows)]
            fts_ids = [eid for eid, _ in fts_ranked]

            # --- Semantic ranking (cosine top-K) ---
            vec_ranked: list[tuple[int, int]] = []
            if emb.available():
                cand_rows = list(
                    conn.execute(
                        "SELECT o.id AS oid, o.entity_id AS eid, o.embedding "
                        "FROM observations o "
                        "JOIN entities e ON e.id=o.entity_id "
                        "WHERE o.embedding IS NOT NULL" + project_filter_sql,
                        project_filter_params,
                    )
                )
                if cand_rows:
                    pairs = [(r["eid"], r["embedding"]) for r in cand_rows]
                    # group best per entity (max sim across that entity's obs)
                    topk = emb.cosine_topk(query, pairs, k=100)
                    best_per_entity: dict[int, float] = {}
                    for eid, score in topk:
                        if eid not in best_per_entity or score > best_per_entity[eid]:
                            best_per_entity[eid] = score
                    vec_ranked = [
                        (eid, i)
                        for i, (eid, _) in enumerate(
                            sorted(best_per_entity.items(), key=lambda p: -p[1])
                        )
                    ]
            vec_ids = [eid for eid, _ in vec_ranked]

            # --- Reciprocal Rank Fusion ---
            # score = sum over lists of 1/(k + rank). k=60 is a standard choice.
            RRF_K = 60
            fused: dict[int, float] = {}
            for eid, rank in fts_ranked:
                fused[eid] = fused.get(eid, 0.0) + 1.0 / (RRF_K + rank)
            for eid, rank in vec_ranked:
                fused[eid] = fused.get(eid, 0.0) + 1.0 / (RRF_K + rank)
            obs_match_ids = [
                eid for eid, _ in sorted(fused.items(), key=lambda p: -p[1])
            ]

            clauses: list[str] = []
            params: list[Any] = []
            if not cross_project:
                clauses.append("e.project=?")
                params.append(proj)
            match_clauses = [
                "e.name LIKE ?",
                "e.id IN (SELECT entity_id FROM tags WHERE tag LIKE ?)",
            ]
            match_params: list[Any] = [like, like]
            if obs_match_ids:
                qmarks = ",".join("?" * len(obs_match_ids))
                match_clauses.append(f"e.id IN ({qmarks})")
                match_params.extend(obs_match_ids)
            clauses.append("(" + " OR ".join(match_clauses) + ")")
            params.extend(match_params)

            if entity_type:
                clauses.append("e.entity_type=?")
                params.append(entity_type)
            if tag:
                clauses.append("e.id IN (SELECT entity_id FROM tags WHERE tag=?)")
                params.append(tag)

            sql = (
                "SELECT DISTINCT e.id FROM entities e "
                f"WHERE {' AND '.join(clauses)} LIMIT ?"
            )
            params.append(limit)
            candidate_rows = conn.execute(sql, params).fetchall()

            # Reorder candidates by RRF score (semantic+lexical match quality)
            # so the top result is the most relevant, not just the most recently
            # updated. Entities matched only by name/tag fall to the back.
            score_by_id = {eid: s for eid, s in fused.items()}
            candidate_ids = [r["id"] for r in candidate_rows]
            candidate_ids.sort(
                key=lambda i: (-score_by_id.get(i, 0.0), i)
            )
            rows = [{"id": i} for i in candidate_ids]

            project_label = "*" if cross_project else proj

            if verbose:
                entities = [entity_payload_full(conn, r["id"]) for r in rows]
                return json.dumps(
                    {
                        "project": project_label,
                        "query": query,
                        "entity_type": entity_type,
                        "tag": tag,
                        "match_count": len(entities),
                        "entities": entities,
                    },
                    indent=2,
                )

            # In cross-project mode include the source project per entity so
            # Claude knows where to look next.
            entities_lean = []
            for r in rows:
                item = entity_payload_lean(conn, r["id"], 5)
                if cross_project:
                    src = conn.execute(
                        "SELECT project FROM entities WHERE id=?", (r["id"],)
                    ).fetchone()
                    if src:
                        item["project"] = src["project"]
                entities_lean.append(item)
            return json.dumps(
                {
                    "project": project_label,
                    "query": query,
                    "match_count": len(entities_lean),
                    "entities": entities_lean,
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("search failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def get_entity(name: str, project: str | None = None) -> str:
    """Full detail for one entity: row, observations, in-relations, out-relations."""
    try:
        proj = resolve_project(project)
        conn = connect()
        try:
            row = conn.execute(
                "SELECT id FROM entities WHERE name=? AND project=?", (name, proj)
            ).fetchone()
            if row is None:
                return json.dumps(
                    {"found": False, "name": name, "project": proj}, indent=2
                )
            payload = entity_payload_full(conn, row["id"])
            payload["found"] = True
            return json.dumps(payload, indent=2)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("get_entity failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def list_projects() -> str:
    """Distinct project values present in the graph."""
    try:
        conn = connect()
        try:
            rows = conn.execute(
                "SELECT project, COUNT(*) AS n FROM entities "
                "GROUP BY project ORDER BY project"
            ).fetchall()
            return json.dumps(
                {
                    "projects": [
                        {"project": r["project"], "entity_count": r["n"]} for r in rows
                    ]
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("list_projects failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def forget(
    entity_name: str,
    project: str | None = None,
    confirm: bool = False,
) -> str:
    """Delete an entity, its observations, and its relations. Requires confirm=True."""
    try:
        proj = resolve_project(project)
        if not confirm:
            return json.dumps(
                {
                    "deleted": False,
                    "reason": "confirm=False; refusing destructive action",
                    "entity_name": entity_name,
                    "project": proj,
                },
                separators=(",", ":"),
            )
        conn = connect()
        try:
            row = conn.execute(
                "SELECT id FROM entities WHERE name=? AND project=?",
                (entity_name, proj),
            ).fetchone()
            if row is None:
                return json.dumps(
                    {
                        "deleted": False,
                        "reason": "entity not found",
                        "entity_name": entity_name,
                        "project": proj,
                    },
                    separators=(",", ":"),
                )
            conn.execute("DELETE FROM entities WHERE id=?", (row["id"],))
            conn.commit()
            return json.dumps(
                {
                    "deleted": True,
                    "entity_name": entity_name,
                    "project": proj,
                    "id": row["id"],
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("forget failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def set_summary(
    entity_name: str,
    summary: str,
    project: str | None = None,
) -> str:
    """Set a short summary on an entity. Pass summary='' to clear.

    When `recall_context` runs in lean mode, entities with a summary return
    that summary instead of raw observations — useful for entities with many
    observations to keep token usage low.
    """
    try:
        proj = resolve_project(project)
        conn = connect()
        try:
            row = conn.execute(
                "SELECT id FROM entities WHERE name=? AND project=?",
                (entity_name, proj),
            ).fetchone()
            if row is None:
                return json.dumps(
                    {
                        "updated": False,
                        "reason": "entity not found",
                        "entity_name": entity_name,
                        "project": proj,
                    },
                    separators=(",", ":"),
                )
            conn.execute(
                "UPDATE entities SET summary=?, updated_at=CURRENT_TIMESTAMP "
                "WHERE id=?",
                (summary if summary else None, row["id"]),
            )
            conn.commit()
            return json.dumps(
                {
                    "updated": True,
                    "entity_name": entity_name,
                    "project": proj,
                    "summary": summary or None,
                    "cleared": not summary,
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("set_summary failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def summarize_project(
    project: str | None = None,
    include_archived: bool = False,
) -> str:
    """One-line digest of every entity in the project.

    Cheapest way to triage what's in memory. Each line is either:
      [type] name: <summary>  #tag1 #tag2
    or, if no summary set:
      [type] name (N obs, X->, Y<-)  #tag1 #tag2
    Follow up with get_entity(name) for full detail on items of interest.
    """
    try:
        proj = resolve_project(project)
        conn = connect()
        try:
            clauses = ["e.project=?"]
            params: list[Any] = [proj]
            if not include_archived:
                clauses.append(
                    "e.id NOT IN (SELECT entity_id FROM tags WHERE tag='archived')"
                )
            sql = (
                "SELECT e.id, e.name, e.entity_type, e.summary, "
                "(SELECT COUNT(*) FROM observations WHERE entity_id=e.id) AS n_obs, "
                "(SELECT COUNT(*) FROM relations WHERE from_entity_id=e.id) AS n_out, "
                "(SELECT COUNT(*) FROM relations WHERE to_entity_id=e.id) AS n_in "
                "FROM entities e "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY e.updated_at DESC"
            )
            rows = conn.execute(sql, params).fetchall()
            # Type-tier sort: stable concepts (decisions/conventions/services)
            # surface above ephemeral work (todos/notes). Within tier, keep the
            # SQL's updated_at DESC ordering (Python sort is stable).
            row_list = sorted(rows, key=lambda r: -tier_of(r["entity_type"]))
            lines: list[str] = []
            for r in row_list:
                tags = [
                    t["tag"]
                    for t in conn.execute(
                        "SELECT tag FROM tags WHERE entity_id=? ORDER BY tag",
                        (r["id"],),
                    )
                ]
                tag_str = (" " + " ".join(f"#{t}" for t in tags)) if tags else ""
                if r["summary"]:
                    lines.append(
                        f"[{r['entity_type']}] {r['name']}: {r['summary']}{tag_str}"
                    )
                else:
                    lines.append(
                        f"[{r['entity_type']}] {r['name']} "
                        f"({r['n_obs']} obs, {r['n_out']}->, {r['n_in']}<-){tag_str}"
                    )
            return json.dumps(
                {"project": proj, "count": len(lines), "lines": lines},
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("summarize_project failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def embedding_status() -> str:
    """Report whether semantic search is bootstrapped on this machine.

    If `available` is False, run:
      ~/.claude-memory/.venv/bin/python ~/.claude-memory/bootstrap_embeddings.py
    once (requires network — downloads the MiniLM-L6-v2 ONNX model).
    Subsequent server runs are fully offline.
    """
    try:
        conn = connect()
        try:
            total = conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            embedded = conn.execute(
                "SELECT COUNT(*) FROM observations WHERE embedding IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        s = emb.status()
        s["observations_total"] = total
        s["observations_embedded"] = embedded
        s["coverage_pct"] = (
            round(100.0 * embedded / total, 1) if total else 0.0
        )
        return json.dumps(s, separators=(",", ":"))
    except Exception as exc:  # noqa: BLE001
        log.exception("embedding_status failed")
        return json.dumps({"error": str(exc)})


@mcp.tool()
def flag_for_summary(
    project: str | None = None,
    threshold: int = 5,
    include_archived: bool = False,
) -> str:
    """List entities that should have a summary but don't.

    Returns entities with more than `threshold` observations and no summary.
    Call `set_summary()` on each to short-circuit their raw observations in
    future `recall_context` calls — big token win for chatty entities.
    Useful to call once per session after orienting yourself.
    """
    try:
        proj = resolve_project(project)
        conn = connect()
        try:
            clauses = ["e.project=?", "e.summary IS NULL"]
            params: list[Any] = [proj]
            if not include_archived:
                clauses.append(
                    "e.id NOT IN (SELECT entity_id FROM tags WHERE tag='archived')"
                )
            sql = (
                "SELECT e.id, e.name, e.entity_type, "
                "(SELECT COUNT(*) FROM observations WHERE entity_id=e.id) AS n_obs "
                "FROM entities e "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY n_obs DESC"
            )
            rows = conn.execute(sql, params).fetchall()
            candidates = [
                {
                    "name": r["name"],
                    "type": r["entity_type"],
                    "obs_count": r["n_obs"],
                }
                for r in rows
                if r["n_obs"] > threshold
            ]
            return json.dumps(
                {
                    "project": proj,
                    "threshold": threshold,
                    "count": len(candidates),
                    "candidates": candidates,
                    "next_step": "set_summary(entity_name, '<one-line gist>')",
                },
                separators=(",", ":"),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.exception("flag_for_summary failed")
        return json.dumps({"error": str(exc)})


if __name__ == "__main__":
    init_db()
    log.info("memory server starting; db=%s cwd=%s", DB_PATH, os.getcwd())
    mcp.run()

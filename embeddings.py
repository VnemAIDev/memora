"""Local ONNX embeddings for the Claude memory MCP server.

Loads `sentence-transformers/all-MiniLM-L6-v2` via fastembed (ONNX runtime).
Model file is cached at ~/.claude-memory/models/ after first download.

If the model isn't bootstrapped yet (no network, or user hasn't run
bootstrap_embeddings.py), `available()` returns False and the server falls
back to FTS5-only search. Importing this module never fails.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

log = logging.getLogger("claude-memory.embeddings")

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
EMBED_DIM = 384  # MiniLM-L6-v2 output dim
CACHE_DIR = Path.home() / ".claude-memory" / "models"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

_embedder = None
_load_attempted = False
_load_error: str | None = None
_lock = threading.Lock()


def _try_load() -> object | None:
    """Load fastembed lazily. Cache the (success or failure) result."""
    global _embedder, _load_attempted, _load_error
    if _load_attempted:
        return _embedder
    with _lock:
        if _load_attempted:
            return _embedder
        _load_attempted = True
        try:
            os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
            # Force offline mode at runtime — never phone home for ETag checks
            # etc. The bootstrap script explicitly sets CLAUDE_MEMORY_ALLOW_NETWORK=1
            # to override this for its one-time download.
            if os.environ.get("CLAUDE_MEMORY_ALLOW_NETWORK") != "1":
                os.environ.setdefault("HF_HUB_OFFLINE", "1")
            from fastembed import TextEmbedding

            _embedder = TextEmbedding(
                model_name=MODEL_NAME, cache_dir=str(CACHE_DIR)
            )
            log.info("embeddings: model loaded from %s", CACHE_DIR)
            return _embedder
        except Exception as exc:  # noqa: BLE001
            _load_error = f"{type(exc).__name__}: {exc}"
            log.warning("embeddings: load failed (%s) — FTS5-only mode", _load_error)
            _embedder = None
            return None


def available() -> bool:
    """True if the embedding model can be loaded."""
    return _try_load() is not None


def status() -> dict[str, object]:
    """Diagnostic info for the user."""
    _try_load()
    return {
        "available": _embedder is not None,
        "model_name": MODEL_NAME,
        "cache_dir": str(CACHE_DIR),
        "load_error": _load_error,
    }


def embed_one(text: str) -> bytes | None:
    """Embed one string. Returns float32-packed bytes (4 * 384 = 1536 bytes), or None."""
    e = _try_load()
    if e is None:
        return None
    import numpy as np

    vec = next(iter(e.embed([text])))
    arr = np.asarray(vec, dtype=np.float32)
    # L2-normalize so dot product == cosine similarity
    norm = float(np.linalg.norm(arr))
    if norm > 0:
        arr = arr / norm
    return arr.tobytes()


def embed_many(texts: list[str]) -> list[bytes | None]:
    """Batch embed. Faster than calling embed_one in a loop."""
    e = _try_load()
    if e is None:
        return [None] * len(texts)
    import numpy as np

    out: list[bytes | None] = []
    for vec in e.embed(texts):
        arr = np.asarray(vec, dtype=np.float32)
        norm = float(np.linalg.norm(arr))
        if norm > 0:
            arr = arr / norm
        out.append(arr.tobytes())
    return out


def cosine_topk(query_text: str, candidates: list[tuple[int, bytes]], k: int = 20) -> list[tuple[int, float]]:
    """Rank candidate (id, embedding_bytes) pairs by cosine similarity to query.

    Returns top-k (id, score) sorted desc. Embeddings are assumed L2-normalized,
    so dot product == cosine similarity.
    """
    if not candidates:
        return []
    q = embed_one(query_text)
    if q is None:
        return []
    import numpy as np

    q_arr = np.frombuffer(q, dtype=np.float32)
    ids = [c[0] for c in candidates]
    mat = np.stack(
        [np.frombuffer(c[1], dtype=np.float32) for c in candidates], axis=0
    )
    scores = mat @ q_arr  # (N,)
    order = np.argsort(-scores)[:k]
    return [(int(ids[i]), float(scores[i])) for i in order]


def cosine(a: bytes, b: bytes) -> float:
    """Cosine similarity of two L2-normalized embedding blobs."""
    import numpy as np

    av = np.frombuffer(a, dtype=np.float32)
    bv = np.frombuffer(b, dtype=np.float32)
    return float(av @ bv)

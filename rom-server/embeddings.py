"""ROM title embeddings + cosine-similarity search.

Uses the Ollama `nomic-embed-text` model (768-dim float32). Embeddings are
stored as BLOBs in `rom_embeddings` so they ship with `/api/catalog.db`.
Re-running `embed_all_missing` after a scan picks up only new titles.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Optional

import httpx
import numpy as np

log = logging.getLogger("slothos.embeddings")

DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_MODEL = "nomic-embed-text"
EMBED_DIM = 768  # nomic-embed-text


def embed(
    text: str,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    model: str = DEFAULT_MODEL,
    *,
    client: Optional[httpx.Client] = None,
    timeout: float = 60.0,
) -> np.ndarray:
    """Embed a single string. Returns float32 numpy array of shape (D,)."""
    payload = {"model": model, "prompt": text}
    own_client = client is None
    if own_client:
        client = httpx.Client(timeout=timeout)
    try:
        r = client.post(f"{ollama_url.rstrip('/')}/api/embeddings", json=payload)
        r.raise_for_status()
        vec = np.asarray(r.json()["embedding"], dtype=np.float32)
    finally:
        if own_client:
            client.close()
    if vec.shape != (EMBED_DIM,):
        raise ValueError(
            f"unexpected embedding dim {vec.shape[0]} (expected {EMBED_DIM})"
        )
    return vec


def embed_all_missing(
    db_path: Path,
    *,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    model: str = DEFAULT_MODEL,
    batch_size: int = 32,
) -> tuple[int, int]:
    """Embed every rom title without a rom_embeddings row.

    Returns (embedded_count, skipped_count). Skips on per-row Ollama error
    so one bad title doesn't abort a 30-minute job.
    """
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT r.id, r.title FROM roms r "
        "LEFT JOIN rom_embeddings e ON e.rom_id = r.id "
        "WHERE e.rom_id IS NULL ORDER BY r.id"
    ).fetchall()
    conn.close()
    log.info("embed_all_missing: %d roms to embed", len(rows))

    embedded = 0
    skipped = 0
    t0 = time.time()
    with httpx.Client(timeout=60.0) as client:
        for i, (rom_id, title) in enumerate(rows):
            try:
                vec = embed(title, ollama_url, model, client=client)
            except Exception as exc:  # noqa: BLE001 — log and continue
                log.warning("  rom_id=%s title=%r embed failed: %s", rom_id, title, exc)
                skipped += 1
                continue
            blob = vec.tobytes()  # float32 LE
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO rom_embeddings(rom_id, embedding, model) "
                    "VALUES (?, ?, ?)",
                    (rom_id, blob, model),
                )
                conn.commit()
            finally:
                conn.close()
            embedded += 1
            if (i + 1) % 100 == 0:
                rate = (i + 1) / max(time.time() - t0, 1e-3)
                log.info("  progress %d/%d (%.1f/s)", i + 1, len(rows), rate)
    log.info(
        "embed_all_missing done: embedded=%d skipped=%d in %.1fs",
        embedded,
        skipped,
        time.time() - t0,
    )
    return embedded, skipped


def cosine_search(
    db_path: Path,
    query_vec: np.ndarray,
    *,
    system: Optional[str] = None,
    limit: int = 20,
) -> list[dict]:
    """Cosine-similarity nearest-neighbour search over rom_embeddings.

    Loads all matching embeddings into one numpy matrix (~6 MB for 1918
    titles), computes cosine sim in one shot, returns top-N joined with roms.
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    if system is None:
        rows = conn.execute(
            "SELECT e.rom_id, e.embedding, r.title, r.system, r.filename, "
            "r.file_ext, r.file_size, r.boxart_status "
            "FROM rom_embeddings e JOIN roms r ON r.id = e.rom_id"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT e.rom_id, e.embedding, r.title, r.system, r.filename, "
            "r.file_ext, r.file_size, r.boxart_status "
            "FROM rom_embeddings e JOIN roms r ON r.id = e.rom_id "
            "WHERE r.system = ?",
            (system,),
        ).fetchall()
    conn.close()
    if not rows:
        return []

    ids = np.asarray([r["rom_id"] for r in rows], dtype=np.int64)
    mat = np.frombuffer(b"".join(r["embedding"] for r in rows), dtype=np.float32)
    mat = mat.reshape(len(rows), -1)  # (N, D)

    q = np.asarray(query_vec, dtype=np.float32).reshape(1, -1)
    q_norm = np.linalg.norm(q) + 1e-12
    mat_norm = np.linalg.norm(mat, axis=1) + 1e-12
    sims = (mat @ q.T).ravel() / (mat_norm * q_norm)

    k = min(limit, len(rows))
    # argpartition for top-k, then sort just those
    part = np.argpartition(-sims, k - 1)[:k]
    order = part[np.argsort(-sims[part])]

    out = []
    for idx in order:
        r = rows[int(idx)]
        out.append(
            {
                "id": int(r["rom_id"]),
                "title": r["title"],
                "system": r["system"],
                "filename": r["filename"],
                "file_ext": r["file_ext"],
                "file_size": r["file_size"],
                "boxart_status": r["boxart_status"],
                "boxart_url": f"/boxart/{r['system']}/{r['title']}",
                "similarity": float(sims[idx]),
            }
        )
    return out

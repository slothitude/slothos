"""Phase 3.4 BM25 search over ROMs via SQLite FTS5.

Replaces the Phase 3.3 dense-vector path (embeddings.py). No external runtime
dependencies; uses FTS5's built-in bm25() ranking with porter+unicode61
tokenization so "Bond" matches "Bonds", "stealth" matches "stealthy", and
accented titles (Métroid, Hôpital) index correctly.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Optional

# FTS5 special chars/operators that would parse as syntax, not literals.
# We strip these from user input so the slot-wheel UI can't accidentally
# construct an invalid MATCH expression.
_NON_TOKEN = re.compile(r"[^a-z0-9\s]+", re.IGNORECASE)


def sanitize_query(raw: str) -> str:
    """Reduce user input to space-separated alphanumeric tokens.

    Each surviving token is wrapped in double quotes so FTS5 treats it as a
    phrase; tokens are joined with explicit `OR` (FTS5's implicit operator is
    AND, which is wrong for game-title search where users type loose substrings
    that should match any token). Returns "" when input yields no usable
    tokens; caller should 400/empty.
    """
    cleaned = _NON_TOKEN.sub(" ", raw.lower())
    tokens = [t for t in cleaned.split() if t]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens)


def bm25_search(
    db_path: Path,
    query: str,
    *,
    system: Optional[str] = None,
    limit: int = 20,
) -> list[dict]:
    """BM25-ranked search over roms_fts.

    Returns list of dicts with the same key shape Phase 3.3's cosine_search
    produced, so library.gd needs no changes. `score` replaces `similarity`
    (BM25 scores are unbounded positive — higher is better; -bm25() because
    FTS5's bm25() returns negative values where more-negative is better).
    """
    fts_query = sanitize_query(query)
    if not fts_query:
        return []

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if system:
            sql = (
                "SELECT r.id, r.title, r.system, r.filename, r.file_ext, "
                "       r.file_size, r.boxart_status, -bm25(roms_fts) AS score "
                "FROM roms_fts JOIN roms r ON r.id = roms_fts.rowid "
                "WHERE roms_fts MATCH ? AND r.system = ? "
                "ORDER BY score DESC LIMIT ?"
            )
            rows = conn.execute(sql, (fts_query, system, limit)).fetchall()
        else:
            sql = (
                "SELECT r.id, r.title, r.system, r.filename, r.file_ext, "
                "       r.file_size, r.boxart_status, -bm25(roms_fts) AS score "
                "FROM roms_fts JOIN roms r ON r.id = roms_fts.rowid "
                "WHERE roms_fts MATCH ? "
                "ORDER BY score DESC LIMIT ?"
            )
            rows = conn.execute(sql, (fts_query, limit)).fetchall()
    finally:
        conn.close()

    out = []
    for r in rows:
        out.append(
            {
                "id": int(r["id"]),
                "title": r["title"],
                "system": r["system"],
                "filename": r["filename"],
                "file_ext": r["file_ext"],
                "file_size": int(r["file_size"]),
                "boxart_status": r["boxart_status"],
                "boxart_url": f"/boxart/{r['system']}/{r['title']}",
                "score": float(r["score"]),
            }
        )
    return out

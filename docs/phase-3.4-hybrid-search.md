# Phase 3.4 — BM25 Search (drop Ollama dependency)

**Status**: in progress (2026-06-17).
**Predecessor**: Phase 3.3 (catalog DB sharing + title-only semantic search via Ollama nomic-embed-text) — deployed to Lappy.

## Pivot rationale

Phase 3.3 was scoped around dense-vector semantic search using Ollama. After
shipping it and walking the failure modes, two problems became clear:

1. **Ollama is a runtime single point of failure** for `/api/search` — every
   other endpoint (catalog, boxart, ROM download, saves) runs without it, but
   search returns HTTP 503 the moment Ollama is unavailable. That breaks the
   offline-first promise the device UI relies on.
2. **Title-only embeddings miss obvious lexical matches** — query `"007"`
   returns semantic neighbours (spy games) instead of literal James Bond
   titles. Adding descriptions was the proposed fix, but that just doubles
   down on the same fragile Ollama path.

BM25 over title (+ description, once backfilled) catches the literal cases the
dense model blurs, runs entirely inside SQLite (FTS5 — already in the stack),
and has zero external runtime dependencies. The semantic-clustering benefits
of dense vectors (Spy Hunter / WinBack for "spy stealth agent") are nice but
not worth a fragile service dep for a 1911-ROM personal library.

**Decision**: Phase 3.4 = BM25-only. Drop Ollama from the search path entirely.
Description backfill stays in scope because it improves BM25 recall too (more
text to match against), not because embeddings need it.

## Design

### Data model changes

```sql
-- roms table gains one nullable text column for richer BM25 corpus
ALTER TABLE roms ADD COLUMN description TEXT;

-- FTS5 virtual table for BM25 — content tied to roms rowid
CREATE VIRTUAL TABLE roms_fts USING fts5(
    title, description, system UNINDEXED,
    content='roms', content_rowid='id', tokenize='porter unicode61'
);

-- Sync triggers (scan mutates roms via INSERT ... ON CONFLICT)
CREATE TRIGGER roms_ai AFTER INSERT ON roms BEGIN
    INSERT INTO roms_fts(rowid, title, description, system)
    VALUES (new.id, new.title, new.description, new.system);
END;
CREATE TRIGGER roms_ad AFTER DELETE ON roms BEGIN
    INSERT INTO roms_fts(roms_fts, rowid, title, description, system)
    VALUES ('delete', old.id, old.title, old.description, old.system);
END;
CREATE TRIGGER roms_au AFTER UPDATE ON roms BEGIN
    INSERT INTO roms_fts(roms_fts, rowid, title, description, system)
    VALUES ('delete', old.id, old.title, old.description, old.system);
    INSERT INTO roms_fts(rowid, title, description, system)
    VALUES (new.id, new.title, new.description, new.system);
END;
```

`tokenize='porter unicode61'` — Porter stemming so "stealth" matches "stealthy",
unicode61 for accented titles (Métroid, Hôpital, etc.). FTS5's `bm25()` function
returns negative scores; lower (more negative) = better match.

### Removed surface area

- **Drop** `POST /api/embed` route.
- **Drop** `GET /api/embed/status` route.
- **Drop** `embeddings.py` module (or keep dormant — single-file dependency).
- **Drop** `rom_embeddings` table (or leave dormant with no writers).
- **Drop** `ollama_url`, `embed_model` from `config.yaml`.
- **Drop** the HTTP 503 path on `/api/search` — no more external dependency to fail.

The `/api/search` response shape stays **identical** (`{items, took_ms}` with
each item carrying `id/title/system/filename/file_ext/file_size/boxart_status`).
The `similarity` field becomes a `score` field (BM25 score, negated to be
positive-higher-better). `library.gd` needs no changes.

### Search pipeline

```python
def bm25_search(query: str, system: str | None, limit: int = 20) -> list[dict]:
    conn = db_conn()
    sql = (
        "SELECT r.id, r.title, r.system, r.filename, r.file_ext, "
        "       r.file_size, r.boxart_status, "
        "       -bm25(roms_fts) AS score "
        "FROM roms_fts JOIN roms r ON r.id = roms_fts.rowid "
        "WHERE roms_fts MATCH ? "
        + ("AND r.system = ? " if system else "")
        + "ORDER BY score DESC LIMIT ?"
    )
    params = [query] + ([system] if system else []) + [limit]
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]
```

FTS5 query syntax supports `OR` implicitly between terms, plus `"phrase"`,
prefix `term*`, columns `title:spy`, and boolean `spy AND stealth`. Default
behavior on plain multi-word input matches any term — appropriate for game
title search where users type loose substrings.

### System filter

The Phase 3.3 contract: `{"query":"mario","system":"nes"}` returns NES-only.
BM25 preserves this via the `WHERE r.system = ?` clause joining back to the
roms table. Verified by test A11 (regression).

## Implementation steps (TaskList order)

| # | Task | Blocks | Est |
|---|---|---|---|
| 5 | Add `description` column + schema migration | #7, #8 | 30 min |
| 7 | Create FTS5 virtual table + sync triggers | #9 | 30 min |
| 8 | Backfill descriptions from thegamesdb | #2 (quality) | 1 session |
| 9 | Replace `/api/search` with BM25-only | #10 | 30 min |
| 10 | Remove dead embedding endpoints + table | #2 | 30 min |
| 2 | Re-run search test matrix | — | 10 min |

Task 8 is not strictly on the critical path — BM25-only works on title alone
once FTS5 exists (step 7) and the new endpoint ships (step 9). Backfill just
improves recall. Steps 5 → 7 → 9 → 10 → 2 is the deployable spine; 8 can ship
independently afterward.

## Test plan

After step 9 (BM25 live) and step 10 (cleanup):

| ID | Query | Expected |
|---|---|---|
| A8 | `"spy stealth agent"` | Spy Hunter, Spy vs Spy, WinBack in top-5 (title-level match) |
| A11 | `"mario"`, system=nes | NES Mario titles only |
| **A14** | `"007"` | James Bond 007 titles in top-5 — **fixes the dense-model miss** |
| **A15** | `"Bond"` | Same — stemmed match |
| A9 | `"zzzNoSuchGame"` | `{"items":[],"took_ms":<small>}` — empty result (regression check vs Phase 3.3 behavior) |
| A10 | `{}` body | HTTP 400 `"query is required"` (regression) |
| **C1-retry** | Stop Ollama, POST /api/search | **HTTP 200 with results** — no more 503 (the whole point of this phase) |
| **A2-removed** | `GET /api/embed/status` | HTTP 404 (route removed) |
| **A12-removed** | `POST /api/embed` | HTTP 404 (route removed) |

Description backfill (task 8) adds:
| **A16** | `"stealth"` | Stealth-genre titles (after backfill populates descriptions) |

## Data source: thegamesdb

- **Endpoint**: `https://api.thegamesdb.net/v1/Games/ByGameName`
- **Auth**: free API key, register at thegamesdb.net — store in `config.yaml` as `tgdb_api_key`
- **Rate limit**: 3 req/s public; 1 req/s is polite
- **Cache**: raw JSON responses to `/var/cache/slothos-roms/tgdb/{system}/{title}.json` so re-runs are free
- **Platform map**: hard-code TGDB platform IDs for arcade/gba/n64/nes/psx/snes
- **Field mapping**: `overview` → `description`
- **Hit rate**: expect ~85% on 1911 ROMs (cleaned titles like "Spy Hunter (USA)" need parenthetical stripping before API query)

MAME arcade set names (`pzlbowl`, `zigzagb`, `dbz`) won't hit TGDB — investigate
MAME `history.dat` as a secondary source during task 8. Accept gap if it's
painful.

## Out of scope

- **Dense embeddings** (this whole phase removes them).
- **Vector DB migration** (sqlite-vec, chromadb) — moot.
- **Hybrid scoring** (RRF) — moot, single retrieval path now.
- **User-typed query embedding cache** — moot.
- **Description editing UI** — admin-only operation, do via SQL.
- **Description in catalog.json payload** — keep that file lean for device cache. Description stays server-side; only fetched via search results if a future device UI wants it.
- **Cross-encoder reranking** — overkill at 1911-ROM scale.

## Risks / unknowns

- **FTS5 trigger overhead on scan** — 1911 INSERTs through triggers adds maybe 1 s to scan time. Acceptable.
- **Arcade ROMs without descriptions** — title-only BM25 still works for these, just less recall. Documented.
- **Query syntax pitfalls** — FTS5 treats certain characters specially (`"`, `*`, `:`). Need to sanitize user input in `bm25_search()` — wrap each token in quotes or strip special chars.

## Files touched (planned)

| File | Change |
|---|---|
| `rom-server/scanner.py` | `ALTER TABLE` migration; FTS5 table + triggers |
| `rom-server/embeddings.py` | **delete** (or comment-out module body) |
| `rom-server/server.py` | `/api/search` rewritten to call `bm25_search`; `/api/embed` + `/api/embed/status` removed |
| `rom-server/scripts/fetch_metadata.py` | new — TGDB backfill script |
| `rom-server/config.yaml` | drop `ollama_url`, `embed_model`; add `tgdb_api_key`, `tgdb_cache_dir` |

No device-side changes (`library.gd` already consumes whatever `/api/search` returns).

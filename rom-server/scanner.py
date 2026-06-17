"""ROM directory scanner — walks /mnt/seagate/ROMs/{sys}/ and populates SQLite."""
from __future__ import annotations

import sqlite3
import zlib
from pathlib import Path
from typing import Dict, List

import yaml


def load_cores(cores_path: Path) -> Dict[str, dict]:
    with cores_path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def crc32_of(path: Path) -> str:
    h = 0
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h = zlib.crc32(chunk, h)
    return f"{h & 0xFFFFFFFF:08x}"


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS roms (
          id INTEGER PRIMARY KEY,
          title TEXT NOT NULL,
          system TEXT NOT NULL,
          filename TEXT NOT NULL,
          file_ext TEXT NOT NULL,
          file_size INTEGER NOT NULL,
          crc32 TEXT,
          boxart_status TEXT DEFAULT 'unknown',
          description TEXT,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(system, filename)
        );
        CREATE INDEX IF NOT EXISTS idx_roms_system ON roms(system);
        CREATE INDEX IF NOT EXISTS idx_roms_title ON roms(title);

        CREATE TABLE IF NOT EXISTS saves (
          device_id TEXT NOT NULL,
          rom_id INTEGER NOT NULL,
          state BLOB,
          updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY(device_id, rom_id),
          FOREIGN KEY (rom_id) REFERENCES roms(id)
        );

        -- Phase 3.3: semantic search sidecar. Float32 LE, 768 dims (nomic-embed-text).
        -- Phase 3.4: dormant — kept for one release to avoid breaking older /api/catalog.db
        -- consumers; /api/embed routes are removed and nothing writes here now.
        CREATE TABLE IF NOT EXISTS rom_embeddings (
          rom_id      INTEGER PRIMARY KEY,
          embedding   BLOB NOT NULL,
          model       TEXT NOT NULL,
          embedded_at TEXT DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY (rom_id) REFERENCES roms(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_rom_embeddings_model ON rom_embeddings(model);
        """
    )
    _migrate(conn)
    conn.commit()
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Idempotent schema migrations: description column + FTS5 search index.

    Phase 3.4 additions applied to existing Lappy DB without losing data.
    Uses a schema_meta table to track which migrations have run — counting
    `roms_fts` rows doesn't work because external-content mode returns the
    roms row count regardless of whether the inverted index is populated.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )

    # 1. Add `description` column to pre-3.4 databases.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(roms)").fetchall()}
    if "description" not in cols:
        conn.execute("ALTER TABLE roms ADD COLUMN description TEXT")

    # 2. FTS5 virtual table over title + description; system stored UNINDEXED
    #    so we can filter via JOIN back to roms without polluting the token stream.
    conn.executescript(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS roms_fts USING fts5(
            title, description, system UNINDEXED,
            content='roms', content_rowid='id',
            tokenize='porter unicode61'
        );

        CREATE TRIGGER IF NOT EXISTS roms_ai AFTER INSERT ON roms BEGIN
            INSERT INTO roms_fts(rowid, title, description, system)
            VALUES (new.id, new.title, new.description, new.system);
        END;
        CREATE TRIGGER IF NOT EXISTS roms_ad AFTER DELETE ON roms BEGIN
            INSERT INTO roms_fts(roms_fts, rowid, title, description, system)
            VALUES ('delete', old.id, old.title, old.description, old.system);
        END;
        CREATE TRIGGER IF NOT EXISTS roms_au AFTER UPDATE ON roms BEGIN
            INSERT INTO roms_fts(roms_fts, rowid, title, description, system)
            VALUES ('delete', old.id, old.title, old.description, old.system);
            INSERT INTO roms_fts(rowid, title, description, system)
            VALUES (new.id, new.title, new.description, new.system);
        END;
        """
    )

    # 3. Backfill FTS5 from roms exactly once. `rebuild` is idempotent but
    #    non-trivial (~1-2 s for 1911 rows), so gate it on a meta flag instead
    #    of running on every scan.
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key='fts5_rebuilt'"
    ).fetchone()
    if row is None or row[0] != "1":
        conn.execute("INSERT INTO roms_fts(roms_fts) VALUES('rebuild')")
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('fts5_rebuilt', '1')"
        )


def title_from_filename(name: str) -> str:
    stem = Path(name).stem
    # strip common tags like (USA), [!], (Rev A)
    for sep in ("(", "["):
        if sep in stem:
            stem = stem.split(sep, 1)[0]
    return stem.replace("_", " ").replace("  ", " ").strip()


def scan(roms_root: Path, db_path: Path, cores_path: Path) -> dict:
    cores = load_cores(cores_path)
    conn = init_db(db_path)
    roms_root.mkdir(parents=True, exist_ok=True)

    inserted = 0
    updated = 0
    seen: set[tuple[str, str]] = set()

    for system, cfg in cores.items():
        exts = {e.lower() for e in cfg.get("exts", [])}
        sys_dir = roms_root / system
        if not sys_dir.exists():
            sys_dir.mkdir(parents=True, exist_ok=True)
            continue
        for path in sorted(sys_dir.iterdir()):
            if not path.is_file():
                continue
            if path.suffix.lower() not in exts:
                continue
            key = (system, path.name)
            seen.add(key)

            title = title_from_filename(path.name)
            size = path.stat().st_size
            try:
                crc = crc32_of(path)
            except OSError:
                crc = None

            cur = conn.execute(
                "SELECT id FROM roms WHERE system=? AND filename=?",
                (system, path.name),
            )
            row = cur.fetchone()
            if row:
                conn.execute(
                    "UPDATE roms SET title=?, file_ext=?, file_size=?, crc32=? WHERE id=?",
                    (title, path.suffix.lower().lstrip("."), size, crc, row[0]),
                )
                updated += 1
            else:
                conn.execute(
                    """INSERT INTO roms(title, system, filename, file_ext, file_size, crc32, boxart_status)
                       VALUES (?, ?, ?, ?, ?, ?, 'unknown')""",
                    (title, system, path.name, path.suffix.lower().lstrip("."), size, crc),
                )
                inserted += 1

    # prune missing files
    cur = conn.execute("SELECT id, system, filename FROM roms")
    for rom_id, system, filename in cur.fetchall():
        if (system, filename) not in seen:
            conn.execute("DELETE FROM roms WHERE id=?", (rom_id,))

    conn.commit()
    conn.close()
    return {"inserted": inserted, "updated": updated, "total": inserted + updated}

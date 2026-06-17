#!/usr/bin/env python3
"""Load {rom_id: description} JSON into roms.description (only empty rows)."""
import json
import sqlite3
import sys
from pathlib import Path

DB = sys.argv[1] if len(sys.argv) > 1 else "/var/lib/slothos-roms/catalog.db"
JSON_PATH = sys.argv[2] if len(sys.argv) > 2 else "/tmp/dbpedia-matches.json"

d = json.load(open(JSON_PATH))
print(f"loaded {len(d)} matches from {JSON_PATH}")

conn = sqlite3.connect(DB)
before = conn.execute(
    "SELECT COUNT(*) FROM roms WHERE description IS NOT NULL AND description <> ''"
).fetchone()[0]
print(f"descriptions before: {before}")

inserted = skipped = 0
for rom_id_str, desc in d.items():
    rom_id = int(rom_id_str)
    cur = conn.execute(
        "UPDATE roms SET description=? "
        "WHERE id=? AND (description IS NULL OR description = '')",
        (desc[:2000], rom_id),
    )
    if cur.rowcount > 0:
        inserted += 1
    else:
        skipped += 1
conn.commit()

after = conn.execute(
    "SELECT COUNT(*) FROM roms WHERE description IS NOT NULL AND description <> ''"
).fetchone()[0]
print(f"inserted: {inserted}  skipped (already had desc): {skipped}")
print(f"descriptions after: {after}")
print(f"net gain: {after - before}")
print()
print("=== per system ===")
for r in conn.execute(
    "SELECT system, COUNT(*) FROM roms WHERE description IS NOT NULL AND description <> '' GROUP BY system ORDER BY 1"
):
    print(f"  {r[0]}: {r[1]}")
conn.close()

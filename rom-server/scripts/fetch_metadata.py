#!/usr/bin/env python3
"""Phase 3.4 task #8 — backfill roms.description from thegamesdb.net.

Queries TGDB v1 API by (title, platform), caches raw responses, writes the
overview field to roms.description. Idempotent: skips rows that already have
a description unless --force. FTS5 stays in sync automatically via the
roms_au trigger installed by scanner._migrate.

Usage:
  TGDB_API_KEY=... python3 scripts/fetch_metadata.py
  python3 scripts/fetch_metadata.py --system nes --limit 10 --dry-run
  python3 scripts/fetch_metadata.py --force        # re-fetch even when described

API key resolution order: --api-key flag > $TGDB_API_KEY > config.yaml:tgdb_api_key.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import httpx
import yaml

# SlothOS system -> TGDB platform name substrings to match against /Platforms.
# Listed in priority order; first match wins.
PLATFORM_QUERIES: dict[str, list[str]] = {
    "nes":    ["Nintendo Entertainment System", "(NES)"],
    "snes":   ["Super Nintendo Entertainment System", "(SNES)"],
    "n64":    ["Nintendo 64"],
    "gba":    ["Game Boy Advance"],
    "psx":    ["Sony Playstation", "PlayStation", "Sony PlayStation"],
    "arcade": ["Arcade"],
}

CACHE_DIR_DEFAULT = Path("/var/cache/slothos-roms/tgdb")
DB_DEFAULT = Path("/var/lib/slothos-roms/catalog.db")
CONFIG_DEFAULT = Path("/home/aaron/slothos-roms/config.yaml")

# ~3 req/s polite (public tier is 3/s; we stay just under).
RATE_LIMIT_SEC = 0.34
DESCRIPTION_CAP = 2000


def load_api_key(args: argparse.Namespace) -> str:
    if args.api_key:
        return args.api_key
    env_key = os.environ.get("TGDB_API_KEY")
    if env_key:
        return env_key
    cfg_path = Path(args.config)
    if cfg_path.is_file():
        with cfg_path.open("r", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
        if cfg.get("tgdb_api_key"):
            return cfg["tgdb_api_key"]
    raise SystemExit(
        "error: no TGDB API key found. Pass --api-key, set TGDB_API_KEY, "
        "or add tgdb_api_key to config.yaml"
    )


def slugify(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:80] or "unknown"


def resolve_platforms(
    client: httpx.Client, api_key: str, cache_dir: Path
) -> dict[str, int]:
    """Fetch /Platforms once, cache for 7 days, return {slothos_system: platform_id}."""
    cache = cache_dir / "platforms.json"
    if cache.is_file() and (time.time() - cache.stat().st_mtime) < 7 * 86400:
        with cache.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        r = client.get(
            "https://api.thegamesdb.net/v1/Platforms",
            params={"apikey": api_key},
        )
        r.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise SystemExit(
            f"error: TGDB /Platforms returned HTTP {exc.response.status_code}. "
            f"Likely a bad API key. Body: {exc.response.text[:200]}"
        ) from exc
    except httpx.HTTPError as exc:
        raise SystemExit(f"error: TGDB /Platforms unreachable: {exc}") from exc
    payload = r.json()
    # TGDB returns 200 with status: "Failure" on bad key sometimes; check.
    if payload.get("status") and str(payload.get("status")).lower() not in ("success", "200"):
        raise SystemExit(
            f"error: TGDB API status={payload.get('status')!r} "
            f"(bad key?). Response: {str(payload)[:300]}"
        )
    platforms = payload.get("data", {}).get("platforms", [])
    # TGDB returns either a list or a dict keyed by id; normalize.
    if isinstance(platforms, dict):
        platforms = list(platforms.values())
    out: dict[str, int] = {}
    for sys_name, queries in PLATFORM_QUERIES.items():
        for p in platforms:
            pname = (p.get("name") or "").lower()
            if any(q.lower() in pname for q in queries):
                out[sys_name] = int(p["id"])
                break
    with cache.open("w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)
    return out


def query_game(
    client: httpx.Client, api_key: str, title: str, platform_id: int
) -> tuple[str | None, dict]:
    """Returns (overview or None, raw_response_dict)."""
    r = client.get(
        "https://api.thegamesdb.net/v1/Games/ByGameName",
        params={
            "apikey": api_key,
            "name": title,
            "filter[platform]": platform_id,
            "fields": "overview",
        },
    )
    if r.status_code == 429:
        time.sleep(2.0)
        return None, {"error": "rate_limited", "status": 429}
    if r.status_code != 200:
        return None, {"error": f"http_{r.status_code}", "body": r.text[:200]}
    return _extract_overview(r.json())


def _extract_overview(data: dict) -> tuple[str | None, dict]:
    games = data.get("data", {}).get("games", [])
    if not games:
        return None, data
    overview = games[0].get("overview") or None
    return overview, data


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(CONFIG_DEFAULT))
    ap.add_argument("--db", default=str(DB_DEFAULT))
    ap.add_argument("--cache-dir", default=str(CACHE_DIR_DEFAULT))
    ap.add_argument("--api-key", help="TGDB API key (else env TGDB_API_KEY or config)")
    ap.add_argument("--system", help="Only backfill this system")
    ap.add_argument("--limit", type=int, help="Max ROMs to process this run")
    ap.add_argument(
        "--force", action="store_true",
        help="Re-fetch even when description already populated",
    )
    ap.add_argument(
        "--dry-run", action="store_true",
        help="Query + cache, but don't write to DB",
    )
    ap.add_argument(
        "--include-arcade", action="store_true",
        help="Attempt arcade (MAME set names — expect low hit rate)",
    )
    args = ap.parse_args()

    api_key = load_api_key(args)
    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    client = httpx.Client(timeout=30.0)
    sys_to_pid = resolve_platforms(client, api_key, cache_dir)
    print(f"platform map: {sys_to_pid}", file=sys.stderr)

    if args.system:
        if args.system not in sys_to_pid:
            raise SystemExit(f"unknown/unmapped system: {args.system}")
        systems = [args.system]
    else:
        systems = list(sys_to_pid.keys())
    if not args.include_arcade:
        systems = [s for s in systems if s != "arcade"]

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    # Skip already-described rows unless --force.
    placeholders = ",".join("?" * len(systems))
    rows = conn.execute(
        f"SELECT id, title, system FROM roms "
        f"WHERE system IN ({placeholders}) "
        f"  AND (description IS NULL OR description = '' OR ? = 1) "
        f"ORDER BY system, title",
        [*systems, 1 if args.force else 0],
    ).fetchall()
    if args.limit:
        rows = rows[: args.limit]
    print(
        f"work queue: {len(rows)} ROMs across {len(systems)} systems "
        f"(force={args.force}, dry_run={args.dry_run})",
        file=sys.stderr,
    )

    hits = misses = errors = cached = api_calls = 0
    t0 = time.time()
    for i, row in enumerate(rows):
        sys_name = row["system"]
        title = row["title"]
        pid = sys_to_pid.get(sys_name)
        if not pid:
            misses += 1
            continue

        cache_file = cache_dir / sys_name / f"{slugify(title)}.json"
        cache_file.parent.mkdir(parents=True, exist_ok=True)

        if cache_file.is_file():
            try:
                with cache_file.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                cached += 1
                overview, _ = _extract_overview(data) if "error" not in data else (None, data)
            except (json.JSONDecodeError, OSError):
                data = None
        else:
            data = None

        if data is None:
            try:
                overview, data = query_game(client, api_key, title, pid)
                api_calls += 1
            except Exception as exc:  # noqa: BLE001
                errors += 1
                print(f"  ERR  {sys_name}/{title!r}: {exc}", file=sys.stderr)
                data = {"error": str(exc)}
                overview = None
            with cache_file.open("w", encoding="utf-8") as fh:
                json.dump(data, fh)
            time.sleep(RATE_LIMIT_SEC)

        if overview:
            hits += 1
            if not args.dry_run:
                conn.execute(
                    "UPDATE roms SET description=? WHERE id=?",
                    (overview[:DESCRIPTION_CAP], row["id"]),
                )
                conn.commit()
        else:
            misses += 1

        if (i + 1) % 25 == 0 or (i + 1) == len(rows):
            rate = (i + 1) / max(time.time() - t0, 1e-3)
            print(
                f"  progress {i+1}/{len(rows)} | "
                f"hits={hits} misses={misses} errors={errors} "
                f"cached={cached} api={api_calls} ({rate:.1f}/s)",
                file=sys.stderr,
            )

    client.close()
    conn.close()
    elapsed = time.time() - t0
    print(
        f"DONE in {elapsed:.1f}s — hits={hits} misses={misses} "
        f"errors={errors} cached={cached} api_calls={api_calls}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()

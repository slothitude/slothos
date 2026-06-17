#!/usr/bin/env python3
"""Phase 3.4 task #8 — backfill roms.description from Wikipedia.

Free alternative to TGDB (no monthly quota, just requires a descriptive
User-Agent). Uses the MediaWiki action API with generator=search + extracts
so each ROM is one API call (search + extract fused). FTS5 stays in sync
via the roms_au trigger installed by scanner._migrate.

Usage:
  python3 scripts/fetch_wiki.py
  python3 scripts/fetch_wiki.py --system nes --limit 10 --dry-run
  python3 scripts/fetch_wiki.py --force          # re-fetch even when described
  python3 scripts/fetch_wiki.py --include-arcade # attempt arcade (low hit rate)

Cache layout: /var/cache/slothos-roms/wiki/{system}/{slug}.json
Distinct from TGDB cache so both sources can coexist.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

import httpx

WIKI_API = "https://en.wikipedia.org/w/api.php"
# Wikipedia policy requires a descriptive User-Agent with contact info.
USER_AGENT = "SlothOS-ROM-catalog/0.1 (personal project; contact via repo)"

CACHE_DIR_DEFAULT = Path("/var/cache/slothos-roms/wiki")
DB_DEFAULT = Path("/var/lib/slothos-roms/catalog.db")

# Conservative base rate — Wikipedia's 200 req/s ceiling is a hard cap, but
# sustained traffic from one IP triggers softer throttling around ~5-10 req/s.
# 2 req/s is well under and avoids 429s.
RATE_LIMIT_SEC = 0.5
MAX_RETRIES = 5
DESCRIPTION_CAP = 2000


def slugify(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:80] or "unknown"


def wiki_query(client: httpx.Client, title: str) -> tuple[str | None, dict]:
    """One call: generator=search + prop=extracts. Returns (extract, raw_json).

    Retries on HTTP 429 with exponential backoff (1s, 2s, 4s, 8s, 16s).
    Search is biased toward games via the literal "video game" suffix; cuts
    down on movie/song disambiguation hits for titles like "Spy Hunter".
    """
    search_term = f"{title} video game"
    params = {
        "action": "query",
        "format": "json",
        "prop": "extracts",
        "exintro": 1,
        "explaintext": 1,
        "generator": "search",
        "gsrsearch": search_term,
        "gsrlimit": 1,
        "gsrnamespace": 0,  # main namespace only
    }
    headers = {"User-Agent": USER_AGENT}

    backoff = 1.0
    last_error = None
    for attempt in range(MAX_RETRIES):
        try:
            r = client.get(WIKI_API, params=params, headers=headers)
        except httpx.HTTPError as exc:
            # Network blip — short retry, not a hard failure.
            last_error = {"error": f"http_error: {exc}"}
            time.sleep(backoff)
            backoff *= 2
            continue
        if r.status_code == 429:
            # Honor Retry-After if present, else exponential backoff.
            wait = float(r.headers.get("Retry-After", backoff))
            last_error = {"error": "http_429", "body": r.text[:200]}
            time.sleep(wait)
            backoff *= 2
            continue
        if r.status_code != 200:
            return None, {"error": f"http_{r.status_code}", "body": r.text[:200]}
        data = r.json()
        pages = data.get("query", {}).get("pages", {})
        if not pages:
            return None, data
        # generator=search returns pages keyed by pageid; first value is our match
        page = next(iter(pages.values()))
        extract = page.get("extract")
        if not extract:
            return None, data
        return extract.strip(), data
    # Exhausted retries.
    return None, last_error or {"error": "retries_exhausted"}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(DB_DEFAULT))
    ap.add_argument("--cache-dir", default=str(CACHE_DIR_DEFAULT))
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
        help="Attempt arcade (MAME set names — expect very low hit rate)",
    )
    args = ap.parse_args()

    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    client = httpx.Client(timeout=30.0)

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    # Filter to systems we can reasonably query (skip 'all' pseudo-system).
    if args.system:
        systems = [args.system]
    else:
        systems = ["nes", "snes", "n64", "gba", "psx"]
        if args.include_arcade:
            systems.append("arcade")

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

        cache_file = cache_dir / sys_name / f"{slugify(title)}.json"
        cache_file.parent.mkdir(parents=True, exist_ok=True)

        data = None
        if cache_file.is_file():
            try:
                with cache_file.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                cached += 1
            except (json.JSONDecodeError, OSError):
                data = None

        if data is None or "error" in data:
            # Re-query if cache is missing OR previous attempt errored
            # (rate-limit, network blip — those shouldn't be sticky).
            try:
                extract, data = wiki_query(client, title)
                api_calls += 1
            except Exception as exc:  # noqa: BLE001
                errors += 1
                print(f"  ERR  {sys_name}/{title!r}: {exc}", file=sys.stderr)
                data = {"error": str(exc)}
                extract = None
            # Only persist cache entries that aren't transient errors — we want
            # 429s / network blips to retry next run, while real misses stay
            # cached to avoid re-querying forever.
            err = data.get("error") if isinstance(data, dict) else None
            is_transient = err in ("http_429", "retries_exhausted") or (
                isinstance(err, str) and err.startswith("http_error")
            )
            if not is_transient:
                with cache_file.open("w", encoding="utf-8") as fh:
                    json.dump(data, fh)
            time.sleep(RATE_LIMIT_SEC)
        else:
            # Use cached result.
            pages = data.get("query", {}).get("pages", {}) if "error" not in data else {}
            page = next(iter(pages.values()), {}) if pages else {}
            extract = (page.get("extract") or "").strip() or None

        if extract:
            hits += 1
            if not args.dry_run:
                conn.execute(
                    "UPDATE roms SET description=? WHERE id=?",
                    (extract[:DESCRIPTION_CAP], row["id"]),
                )
                conn.commit()
        else:
            misses += 1

        if (i + 1) % 50 == 0 or (i + 1) == len(rows):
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

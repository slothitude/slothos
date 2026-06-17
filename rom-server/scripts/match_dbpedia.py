#!/usr/bin/env python3
"""Match ROM titles against the local DBpedia desc.ttl.gz dump.

Streams Z:/dbpedia/desc.ttl.gz once, filtering to English dbo:description
triples whose subject resource name matches a normalized ROM title. Writes
{id: description} JSON to stdout (or --out file).

Match strategy:
  - Normalize both sides: lowercase, strip parentheticals/brackets, replace
    punctuation with spaces, collapse whitespace. So "Mega Man (video game)"
    and ROM title "Mega Man" both normalize to "mega man".
  - First match wins (DBpedia dump is sorted, abstracts come before
    disambiguation-specific descriptions).

Usage:
  python3 scripts/match_dbpedia.py --roms rom-titles.tsv --dump Z:/dbpedia/desc.ttl.gz --out matches.json
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

# Regex: <subject> <predicate> "text with \"escapes\""@lang .
LINE_RE = re.compile(
    r'^<([^>]+)>\s+<([^>]+)>\s+"((?:[^"\\]|\\.)*)"(?:@(\w+))?\s*\.\s*$'
)

# Strip parens, brackets, and punctuation; collapse whitespace; lowercase.
def norm(s: str) -> str:
    s = s.lower()
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = re.sub(r"[_,.!:'\"\\]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def resource_name_from_uri(uri: str) -> str:
    """`http://dbpedia.org/resource/Mega_Man` -> `Mega Man` (raw, pre-norm)."""
    seg = uri.rsplit("/", 1)[-1]
    # DBpedia uses underscore-as-space in resource names; URL-decode any %-escapes.
    try:
        from urllib.parse import unquote
        seg = unquote(seg)
    except Exception:
        pass
    return seg.replace("_", " ")


def load_roms(path: Path) -> dict[str, list[tuple[int, str, str]]]:
    """Returns {normalized_title: [(rom_id, title, system), ...]}."""
    out: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("|")
            if len(parts) < 3:
                continue
            try:
                rom_id = int(parts[0])
            except ValueError:
                continue
            title = parts[1]
            system = parts[2] if len(parts) > 2 else ""
            out[norm(title)].append((rom_id, title, system))
    return out


def stream_matches(dump_path: Path, rom_map: dict, predicate_filter: str = "description") -> dict[int, str]:
    """One pass over the dump. Returns {rom_id: description}.

    Filters to descriptions that contain "video game" (case-insensitive) to
    avoid false matches like ROM "Oscar" -> Oscar fish, "Volleyball" -> sport,
    "Rainbow" -> meteorological phenomenon. Wikipedia game articles almost
    universally say "X is a YYYY video game..." in the first sentence.
    """
    matches: dict[int, str] = {}
    seen_resources: set[str] = set()  # avoid overwriting on duplicate @en
    scanned = matched = skipped_not_game = 0
    t0 = __import__("time").perf_counter()

    with gzip.open(dump_path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            scanned += 1
            # Quick filter before regex — most lines aren't English descriptions.
            if "@en" not in line:
                continue
            if not line.startswith("<http://dbpedia.org/resource/"):
                continue
            if predicate_filter not in line:
                continue
            m = LINE_RE.match(line)
            if not m:
                continue
            uri, pred, text, lang = m.groups()
            if lang != "en":
                continue
            if predicate_filter not in pred:
                continue
            # GAME-FILTER: only accept descriptions that mention "video game"
            # (case-insensitive). This eliminates non-game Wikipedia articles
            # for ambiguous ROM titles (Rainbow, Oscar, Volleyball, etc.).
            if "video game" not in text.lower():
                skipped_not_game += 1
                continue
            # Unescape Turtle string escapes (\" \\ \n etc.)
            text = text.replace('\\"', '"').replace("\\\\", "\\").replace("\\n", " ")
            resource_name = resource_name_from_uri(uri)
            key = norm(resource_name)
            entries = rom_map.get(key)
            if not entries:
                continue
            if key in seen_resources:
                continue
            seen_resources.add(key)
            for rom_id, _title, _sys in entries:
                if rom_id not in matches:
                    matches[rom_id] = text
                    matched += 1
            if scanned % 2_000_000 == 0:
                rate = scanned / max(__import__("time").perf_counter() - t0, 1e-3)
                print(
                    f"  scanned {scanned:,} lines | matched {matched:,} ROMs "
                    f"| skipped-non-game {skipped_not_game:,} ({rate:.0f}/s)",
                    file=sys.stderr,
                )
    return matches


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--roms", required=True, help="ROM titles TSV (id|title|system)")
    ap.add_argument("--dump", required=True, help="Path to desc.ttl.gz")
    ap.add_argument("--out", required=True, help="Output JSON path")
    ap.add_argument(
        "--predicate", default="description",
        help="Substring the predicate must contain (default: description)",
    )
    args = ap.parse_args()

    rom_map = load_roms(Path(args.roms))
    print(f"loaded {len(rom_map):,} unique normalized ROM titles", file=sys.stderr)

    matches = stream_matches(Path(args.dump), rom_map, args.predicate)
    print(
        f"matched {len(matches):,} of {sum(len(v) for v in rom_map.values()):,} ROMs",
        file=sys.stderr,
    )

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(matches, fh, ensure_ascii=False)
    print(f"wrote {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()

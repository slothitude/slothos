"""CLI one-shot: embed all missing ROM titles via Ollama.

Usage (on Lappy):
    cd ~/slothos-roms && .venv/bin/python3 -m scripts.embed-all

Reads DB path + Ollama URL + model from rom-server/config.yaml via SLOTHOS_CONFIG
(same env var as the server). Falls back to defaults otherwise.
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import yaml

# Allow `python -m scripts.embed-all` from rom-server/ or slothos-roms/
HERE = Path(__file__).resolve().parent
ROM_SERVER_DIR = HERE.parent
if str(ROM_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(ROM_SERVER_DIR))

import embeddings as embeddings_mod  # noqa: E402


def _load_config() -> dict:
    cfg_path = Path(os.environ.get("SLOTHOS_CONFIG", ROM_SERVER_DIR / "config.yaml"))
    if not cfg_path.is_file():
        return {}
    with cfg_path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = _load_config()
    db_path = Path(cfg.get("catalog_db", "/var/lib/slothos-roms/catalog.db"))
    ollama_url = cfg.get("ollama_url", embeddings_mod.DEFAULT_OLLAMA_URL)
    model = cfg.get("embed_model", embeddings_mod.DEFAULT_MODEL)
    if not db_path.is_file():
        print(f"catalog DB not found at {db_path} — run /api/scan first", file=sys.stderr)
        return 2
    print(
        f"embedding missing titles → {db_path}\n"
        f"ollama={ollama_url} model={model}",
        file=sys.stderr,
    )
    embedded, skipped = embeddings_mod.embed_all_missing(
        db_path, ollama_url=ollama_url, model=model
    )
    print(f"done: embedded={embedded} skipped={skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
